"""
gateway.vault — Ephemeral token broker, RBAC enforcement, and secret injection.

Security invariants:
  • Worker agents receive ONLY ephemeral session_tokens.
  • Real upstream secrets (MOCK_CRM_SECRET_KEY, UPSTREAM_API_KEY) are injected
    strictly at outbound execution time and are NEVER returned to callers.
  • Missing policies, invalid tokens, or unexpected errors → 403 (fail-closed).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from gateway import config
from gateway.models import AgentStatus


# ---------------------------------------------------------------------------
# Internal agent record (not exposed to callers)
# ---------------------------------------------------------------------------

@dataclass
class _AgentRecord:
    """Server-side-only record augmenting the public AgentStatus."""
    status: AgentStatus
    session_token: str
    baseline_cost_per_milestone: float
    revoked: bool = False


class PolicyViolation(Exception):
    """Raised when an RBAC or policy check fails."""


# ---------------------------------------------------------------------------
# Vault (in-memory, single-process)
# ---------------------------------------------------------------------------

class Vault:
    """
    In-memory ephemeral token broker.

    Maps ``session_token → _AgentRecord`` and ``agent_id → session_token``.
    """

    def __init__(self) -> None:
        self._by_token: dict[str, _AgentRecord] = {}
        self._token_by_agent: dict[str, str] = {}

    # -- Registration -------------------------------------------------------

    def register_agent(
        self,
        agent_id: str,
        role: str,
        budget_usd: float,
        baseline_cost_per_milestone: float,
    ) -> tuple[AgentStatus, str]:
        """
        Register a new agent, returning ``(AgentStatus, session_token)``.

        Raises ``PolicyViolation`` if the role is not defined in policy.yaml.
        """
        if role not in config.RBAC_ROLES:
            raise PolicyViolation(
                f"Role '{role}' is not defined in policy.yaml — registration denied."
            )
        if agent_id in self._token_by_agent:
            raise PolicyViolation(
                f"Agent '{agent_id}' is already registered."
            )

        token = uuid.uuid4().hex
        status = AgentStatus(
            agent_id=agent_id,
            role=role,
            state="CLOSED",
            budget_usd=budget_usd,
            cumulative_spend_usd=0.0,
            completed_milestones=0,
            last_reason=None,
        )
        record = _AgentRecord(
            status=status,
            session_token=token,
            baseline_cost_per_milestone=baseline_cost_per_milestone,
        )
        self._by_token[token] = record
        self._token_by_agent[agent_id] = token
        return status, token

    # -- Token resolution ---------------------------------------------------

    def resolve_token(self, token: str) -> _AgentRecord:
        """
        Resolve a session token to its ``_AgentRecord``.

        Raises ``PolicyViolation`` if the token is unknown or revoked (fail-closed).
        """
        rec = self._by_token.get(token)
        if rec is None or rec.revoked:
            raise PolicyViolation("Invalid or revoked session token — access denied.")
        return rec

    def get_agent_status(self, agent_id: str) -> AgentStatus | None:
        """Return the public AgentStatus for *agent_id*, or ``None``."""
        token = self._token_by_agent.get(agent_id)
        if token is None:
            return None
        rec = self._by_token.get(token)
        return rec.status if rec else None

    def get_agent_record_by_id(self, agent_id: str) -> _AgentRecord | None:
        """Return full internal record by agent_id (gateway-internal only)."""
        token = self._token_by_agent.get(agent_id)
        if token is None:
            return None
        return self._by_token.get(token)

    def list_agents(self) -> list[AgentStatus]:
        """Return a snapshot list of all registered agents' public status."""
        return [rec.status for rec in self._by_token.values()]

    # -- RBAC enforcement ---------------------------------------------------

    def check_tool_rbac(self, record: _AgentRecord, tool_name: str) -> None:
        """
        Enforce RBAC and email-domain policy.

        Raises ``PolicyViolation`` on any denied access.
        """
        role_cfg = config.RBAC_ROLES.get(record.status.role)
        if role_cfg is None:
            raise PolicyViolation(
                f"Role '{record.status.role}' has no RBAC definition — fail-closed."
            )
        allowed: list[str] = role_cfg.get("allowed_tools", [])
        if tool_name not in allowed:
            raise PolicyViolation(
                f"Tool '{tool_name}' is not allowed for role '{record.status.role}'."
            )

    def check_email_domain(self, arguments: dict[str, Any]) -> None:
        """
        For ``send_email`` calls, ensure the recipient domain is in the
        ``allowed_email_domains`` whitelist from policy.yaml.
        """
        to_addr: str = arguments.get("to", "")
        if not to_addr:
            raise PolicyViolation("send_email requires a 'to' address.")
        # Extract domain portion after @
        match = re.search(r"@([^\s>]+)", to_addr)
        if match is None:
            raise PolicyViolation(
                f"Cannot parse domain from email address '{to_addr}'."
            )
        domain = match.group(1).lower()
        allowed = [d.lower() for d in config.ALLOWED_EMAIL_DOMAINS]
        if domain not in allowed:
            raise PolicyViolation(
                f"Email domain '{domain}' is not in allowed_email_domains."
            )

    # -- Secret injection (outbound only) -----------------------------------

    def inject_secrets(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Return a *copy* of ``arguments`` with upstream secrets injected.

        These enriched arguments are used ONLY for the outbound backend call;
        the original arguments (without secrets) are what gets logged & returned.
        """
        enriched = dict(arguments)
        if tool_name in ("crm_read", "crm_write"):
            enriched["_crm_secret_key"] = config.MOCK_CRM_SECRET_KEY
        if tool_name == "llm_complete":
            enriched["_upstream_api_key"] = config.UPSTREAM_API_KEY
        return enriched

    # -- Revocation ---------------------------------------------------------

    def revoke_agent(self, agent_id: str) -> AgentStatus:
        """
        Permanently mark an agent ``KILLED`` and invalidate its token.

        Returns the updated ``AgentStatus``.
        Raises ``PolicyViolation`` if the agent is unknown.
        """
        token = self._token_by_agent.get(agent_id)
        if token is None:
            raise PolicyViolation(f"Unknown agent '{agent_id}' — cannot revoke.")
        rec = self._by_token.get(token)
        if rec is None:
            raise PolicyViolation(f"Unknown agent '{agent_id}' — cannot revoke.")
        rec.status.state = "KILLED"
        rec.status.last_reason = "Agent revoked (KILLED)."
        rec.revoked = True
        return rec.status

    # -- State mutation helpers (used by breaker) ---------------------------

    def set_state(
        self, agent_id: str, state: str, reason: str | None = None
    ) -> AgentStatus:
        """Update breaker state and optional reason. Returns updated status."""
        rec = self.get_agent_record_by_id(agent_id)
        if rec is None:
            raise PolicyViolation(f"Unknown agent '{agent_id}'.")
        rec.status.state = state  # type: ignore[assignment]
        if reason is not None:
            rec.status.last_reason = reason
        return rec.status

    def add_spend(self, agent_id: str, cost: float) -> None:
        """Increment cumulative spend for an agent."""
        rec = self.get_agent_record_by_id(agent_id)
        if rec is None:
            raise PolicyViolation(f"Unknown agent '{agent_id}'.")
        rec.status.cumulative_spend_usd += cost

    def increment_milestones(self, agent_id: str) -> None:
        """Increment completed milestones counter."""
        rec = self.get_agent_record_by_id(agent_id)
        if rec is None:
            raise PolicyViolation(f"Unknown agent '{agent_id}'.")
        rec.status.completed_milestones += 1

    def apply_budget_haircut(self, agent_id: str, haircut_fraction: float) -> None:
        """Reduce remaining budget by *haircut_fraction* of what's left."""
        rec = self.get_agent_record_by_id(agent_id)
        if rec is None:
            raise PolicyViolation(f"Unknown agent '{agent_id}'.")
        remaining = rec.status.budget_usd - rec.status.cumulative_spend_usd
        reduction = remaining * haircut_fraction
        rec.status.budget_usd -= reduction
