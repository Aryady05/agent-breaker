"""
gateway.models — Canonical Pydantic v2 schemas.

Shared across backend, simulator, and frontend layers.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Agent registration
# ---------------------------------------------------------------------------

class AgentRegisterRequest(BaseModel):
    agent_id: str
    role: Literal["read_only", "read_write"]
    budget_usd: float
    baseline_cost_per_milestone: float


class AgentRegisterResponse(BaseModel):
    agent_id: str
    session_token: str
    state: str


# ---------------------------------------------------------------------------
# Proxy requests
# ---------------------------------------------------------------------------

class LLMProxyRequest(BaseModel):
    prompt: str
    model: str = "mock-gpt-4o"
    milestone_completed: bool = False


class ToolProxyRequest(BaseModel):
    tool_name: str
    arguments: dict[str, Any]
    milestone_completed: bool = False


# ---------------------------------------------------------------------------
# Proxy response (unified for LLM & tool calls)
# ---------------------------------------------------------------------------

class ProxyResponse(BaseModel):
    status: str
    result: Any
    env_state_hash: str
    cost_usd: float
    cumulative_spend_usd: float
    breaker_state: str


# ---------------------------------------------------------------------------
# Agent status snapshot
# ---------------------------------------------------------------------------

class AgentStatus(BaseModel):
    agent_id: str
    role: str
    state: Literal["CLOSED", "OPEN", "HALF-OPEN", "KILLED"] = "CLOSED"
    budget_usd: float = 0.0
    cumulative_spend_usd: float = 0.0
    completed_milestones: int = 0
    last_reason: str | None = None


# ---------------------------------------------------------------------------
# Ledger event (hash-chained audit record)
# ---------------------------------------------------------------------------

class LedgerEvent(BaseModel):
    id: int
    timestamp: str
    agent_id: str
    event_type: str
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str


# ---------------------------------------------------------------------------
# SSE message envelope
# ---------------------------------------------------------------------------

class SSEMessage(BaseModel):
    type: Literal["agent_update", "ledger_event"]
    data: dict[str, Any]
