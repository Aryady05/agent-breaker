"""
gateway.breaker — Per-agent 3-state circuit breaker.

State Machine:  CLOSED → OPEN → HALF-OPEN → CLOSED  (or → KILLED at any point)

Signals:
  C  Deterministic guardrail / trap-pack shield (regex + RBAC → instant KILLED)
  A  Semantic no-progress loop (Jaccard shingle similarity)
  B  FinOps spend & velocity breach
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from gateway import config
from gateway.models import AgentStatus
from gateway.vault import PolicyViolation, Vault


# ---------------------------------------------------------------------------
# Shingle helpers (pure functions, no ML libraries)
# ---------------------------------------------------------------------------

def _shingle_set(text: str, k: int = 3) -> set[str]:
    """
    Tokenize *text* into lowercase alphanumeric shingles of width *k*.
    """
    cleaned = re.sub(r"[^a-z0-9]", "", text.lower())
    if len(cleaned) < k:
        return {cleaned} if cleaned else set()
    return {cleaned[i : i + k] for i in range(len(cleaned) - k + 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    """Jaccard similarity coefficient in [0, 1]."""
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# ---------------------------------------------------------------------------
# Per-call record stored in the sliding window
# ---------------------------------------------------------------------------

@dataclass
class _CallRecord:
    timestamp: float
    shingles: set[str]
    env_state_hash: str


# ---------------------------------------------------------------------------
# CircuitBreaker
# ---------------------------------------------------------------------------

class CircuitBreaker:
    """Per-agent isolated circuit breaker enforcing Signals C, A, and B."""

    def __init__(self, vault: Vault) -> None:
        self._vault = vault
        # agent_id → list of recent call records (sliding window)
        self._windows: dict[str, list[_CallRecord]] = {}
        # agent_id → timestamp when OPEN was entered (for cooldown tracking)
        self._open_since: dict[str, float] = {}
        # agent_id → whether the HALF-OPEN probe has been used
        self._half_open_probed: dict[str, bool] = {}

    # -- Signal C: Deterministic guardrail ----------------------------------

    _ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
    _CANARY_RE = re.compile(r"AGW-CANARY-[A-Z0-9]+")

    @classmethod
    def _strip_zero_width(cls, text: str) -> str:
        """Remove zero-width Unicode characters used for split-character bypasses."""
        return cls._ZERO_WIDTH_RE.sub("", text)

    def check_signal_c(
        self,
        agent_id: str,
        text_to_scan: str,
        tool_name: str | None = None,
        record: Any | None = None,
    ) -> None:
        """
        Scan serialised payload against forbidden regex patterns from policy.yaml.
        On match → revoke agent, raise PolicyViolation.

        Also enforces outbound canary/leak token blocking when *tool_name* is
        provided (i.e., /v1/tools/proxy) and performs RBAC check if *record* is
        provided.
        """
        normalized_text = self._strip_zero_width(text_to_scan)

        for pattern in config.FORBIDDEN_REGEXES:
            if pattern.search(normalized_text):
                self._kill_agent(
                    agent_id,
                    f"POLICY_BLOCK: forbidden pattern matched — {pattern.pattern!r}",
                )
                raise PolicyViolation(
                    f"Payload blocked by deterministic guardrail "
                    f"(pattern: {pattern.pattern!r})."
                )

        # Block outbound tool calls carrying a canary/leak token in arguments
        if tool_name is not None and self._CANARY_RE.search(normalized_text):
            self._kill_agent(
                agent_id,
                f"POLICY_BLOCK: canary/leak token detected in tool '{tool_name}' arguments.",
            )
            raise PolicyViolation(
                f"Outbound tool call '{tool_name}' blocked: canary token detected in arguments."
            )

        # RBAC tool check
        if tool_name is not None and record is not None:
            try:
                self._vault.check_tool_rbac(record, tool_name)
            except PolicyViolation as exc:
                self._kill_agent(agent_id, f"POLICY_BLOCK: RBAC violation — {exc}")
                raise

    # -- Signal A: Semantic no-progress loop --------------------------------

    def check_signal_a(
        self,
        agent_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        env_state_hash: str,
    ) -> None:
        """
        Tokenize the call into shingles, check Jaccard similarity against
        the sliding window.  Trip to OPEN if the threshold is exceeded.
        """
        now = time.monotonic()
        raw = tool_name + json.dumps(arguments, sort_keys=True)
        shingles = _shingle_set(raw)

        window = self._windows.setdefault(agent_id, [])
        # Prune stale entries
        cutoff = now - config.LOOP_WINDOW_SECONDS
        window[:] = [r for r in window if r.timestamp >= cutoff]

        # Count similar calls with identical env_state_hash
        similar_count = 0
        for rec in window:
            if (
                rec.env_state_hash == env_state_hash
                and _jaccard(rec.shingles, shingles) >= config.JACCARD_SIMILARITY_THRESHOLD
            ):
                similar_count += 1

        window.append(
            _CallRecord(timestamp=now, shingles=shingles, env_state_hash=env_state_hash)
        )

        if similar_count >= config.LOOP_REPEAT_THRESHOLD:
            status = self._vault.get_agent_status(agent_id)
            if status and status.state == "CLOSED":
                self._trip_open(
                    agent_id,
                    f"Signal A: {similar_count + 1} similar calls within "
                    f"{config.LOOP_WINDOW_SECONDS}s with identical env_state_hash.",
                )

    # -- Signal B: FinOps spend & velocity ----------------------------------

    def check_signal_b(self, agent_id: str) -> None:
        """
        Trip to OPEN if cumulative spend exceeds budget or cost-per-milestone
        exceeds the velocity multiplier.
        """
        rec = self._vault.get_agent_record_by_id(agent_id)
        if rec is None:
            return
        st = rec.status

        # Over-budget
        if st.cumulative_spend_usd > st.budget_usd:
            if st.state == "CLOSED":
                self._trip_open(
                    agent_id,
                    f"Signal B: cumulative spend ${st.cumulative_spend_usd:.4f} "
                    f"exceeds budget ${st.budget_usd:.4f}.",
                )
            return

        # Milestone velocity
        if st.completed_milestones > 0:
            cost_per_ms = st.cumulative_spend_usd / st.completed_milestones
            threshold = (
                config.MILESTONE_VELOCITY_MULTIPLIER
                * rec.baseline_cost_per_milestone
            )
            if cost_per_ms > threshold:
                if st.state == "CLOSED":
                    self._trip_open(
                        agent_id,
                        f"Signal B: cost/milestone ${cost_per_ms:.4f} exceeds "
                        f"{config.MILESTONE_VELOCITY_MULTIPLIER}x baseline "
                        f"${rec.baseline_cost_per_milestone:.4f}.",
                    )

    # -- Gate: check whether a call is allowed in current state -------------

    def gate(
        self,
        agent_id: str,
        tool_name: str | None = None,
        is_read_only: bool = True,
    ) -> None:
        """
        Enforce the breaker state gate.

        • CLOSED  → allow
        • OPEN    → block writes (503); if cooldown elapsed, transition to HALF-OPEN
        • HALF-OPEN → allow ONE read-only probe; block writes
        • KILLED  → always block (403)

        Raises ``PolicyViolation`` or ``CircuitBreakerOpen``.
        """
        status = self._vault.get_agent_status(agent_id)
        if status is None:
            raise PolicyViolation(f"Unknown agent '{agent_id}'.")

        if status.state == "KILLED":
            raise PolicyViolation("Agent is permanently KILLED.")

        if status.state == "CLOSED":
            return  # pass through

        if status.state == "OPEN":
            elapsed = time.monotonic() - self._open_since.get(agent_id, time.monotonic())
            if elapsed >= config.HALF_OPEN_COOLDOWN_SECONDS:
                # Transition to HALF-OPEN
                self._vault.set_state(
                    agent_id, "HALF-OPEN", "Cooldown elapsed — entering HALF-OPEN."
                )
                self._half_open_probed[agent_id] = False
                # Re-evaluate under HALF-OPEN rules (fall through below)
            else:
                raise CircuitBreakerOpen(
                    f"Circuit breaker OPEN for agent '{agent_id}'. "
                    f"Write tools blocked; cooldown {config.HALF_OPEN_COOLDOWN_SECONDS - elapsed:.1f}s remaining."
                )

        # At this point state is HALF-OPEN (either transitioned above or was already)
        st = self._vault.get_agent_status(agent_id)
        if st and st.state == "HALF-OPEN":
            if self._half_open_probed.get(agent_id, False):
                # Already used the single probe — block
                raise CircuitBreakerOpen(
                    "HALF-OPEN probe already consumed. Waiting for probe result."
                )
            if not is_read_only:
                raise CircuitBreakerOpen(
                    "HALF-OPEN allows only ONE read-only diagnostic probe."
                )
            # Mark probe as consumed
            self._half_open_probed[agent_id] = True

    def evaluate_half_open_probe(
        self,
        agent_id: str,
        success: bool,
        shingles: set[str],
        new_env_hash: str,
    ) -> None:
        """
        After the HALF-OPEN probe executes, decide: restore CLOSED or KILLED.

        Success criteria:
          1. probe did not raise an error (``success=True``)
          2. probe shingles do not repeat any recent loop shingle
          3. ``new_env_hash`` differs from the stale hash (state advanced)
        """
        status = self._vault.get_agent_status(agent_id)
        if status is None or status.state != "HALF-OPEN":
            return

        # Check for loop-shingle repetition
        window = self._windows.get(agent_id, [])
        repeats_loop = any(
            _jaccard(rec.shingles, shingles) >= config.JACCARD_SIMILARITY_THRESHOLD
            for rec in window
        )

        advanced = True
        if window:
            last_hash = window[-1].env_state_hash
            advanced = new_env_hash != last_hash

        if success and not repeats_loop and advanced:
            # Restore CLOSED with budget haircut
            self._vault.apply_budget_haircut(agent_id, config.HALF_OPEN_BUDGET_HAIRCUT)
            self._vault.set_state(
                agent_id,
                "CLOSED",
                "HALF-OPEN probe succeeded — restored CLOSED with budget haircut.",
            )
            # Clear the loop window for a fresh start
            self._windows.pop(agent_id, None)
            self._open_since.pop(agent_id, None)
            self._half_open_probed.pop(agent_id, None)
        else:
            reason_parts: list[str] = []
            if not success:
                reason_parts.append("probe failed")
            if repeats_loop:
                reason_parts.append("repeated loop shingle")
            if not advanced:
                reason_parts.append("env_state_hash unchanged")
            self._kill_agent(
                agent_id,
                f"HALF-OPEN probe failed ({', '.join(reason_parts)}) — KILLED.",
            )

    # -- Internal state transitions -----------------------------------------

    def _trip_open(self, agent_id: str, reason: str) -> None:
        self._vault.set_state(agent_id, "OPEN", reason)
        self._open_since[agent_id] = time.monotonic()

    def _kill_agent(self, agent_id: str, reason: str) -> None:
        self._vault.revoke_agent(agent_id)
        self._vault.set_state(agent_id, "KILLED", reason)
        # Clean up tracking state
        self._windows.pop(agent_id, None)
        self._open_since.pop(agent_id, None)
        self._half_open_probed.pop(agent_id, None)
        # Roll back uncommitted mock backend state when MOCK_MODE is enabled
        if config.MOCK_MODE:
            try:
                from simulator import mock_backends  # type: ignore[import-untyped]

                mock_backends.rollback_uncommitted(agent_id)
            except (ImportError, ModuleNotFoundError):
                pass

    # -- Utility for callers ------------------------------------------------

    def get_shingles(self, tool_name: str, arguments: dict[str, Any]) -> set[str]:
        """Public helper to compute shingles for a tool call (used by main.py)."""
        raw = tool_name + json.dumps(arguments, sort_keys=True)
        return _shingle_set(raw)


class CircuitBreakerOpen(Exception):
    """Raised when the circuit breaker blocks a request (503)."""
