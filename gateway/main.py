"""
gateway.main — FastAPI application for the AgentBreaker control plane.

Endpoints:
  POST /v1/agents/register        Register a new agent
  POST /v1/agents/{agent_id}/kill  Emergency kill switch
  GET  /v1/agents                  List all agent statuses
  POST /v1/llm/proxy               Proxied LLM completion
  POST /v1/tools/proxy              Proxied tool execution
  POST /v1/traces/{agent_id}/export Export verifiable trace JSON
  GET  /v1/events                   SSE event stream
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

from gateway import config
from gateway.breaker import CircuitBreaker, CircuitBreakerOpen
from gateway.ledger import Ledger
from gateway.models import (
    AgentRegisterRequest,
    AgentRegisterResponse,
    AgentStatus,
    LLMProxyRequest,
    ProxyResponse,
    SSEMessage,
    ToolProxyRequest,
)
from gateway.vault import PolicyViolation, Vault

# ---------------------------------------------------------------------------
# Singletons (created at import time so the app is self-contained)
# ---------------------------------------------------------------------------
vault = Vault()
ledger = Ledger()
breaker = CircuitBreaker(vault)

# ---------------------------------------------------------------------------
# App & CORS
# ---------------------------------------------------------------------------
app = FastAPI(
    title="AgentBreaker Gateway",
    version="0.1.0",
    description="Out-of-band AI Agent Control Plane & MCP/Tool Runtime Gateway",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Built-in fallback backend handlers (used when simulator.mock_backends is
# not available — keeps the gateway fully self-contained for Pass 1).
# ---------------------------------------------------------------------------

_WRITE_TOOLS = {"crm_write", "file_write", "send_email"}


def _is_read_only_tool(tool_name: str) -> bool:
    return tool_name not in _WRITE_TOOLS


def _compute_env_hash(agent_id: str, extra: str = "") -> str:
    """Lightweight deterministic environment state hash."""
    status = vault.get_agent_status(agent_id)
    blob = json.dumps(
        {
            "agent_id": agent_id,
            "milestones": status.completed_milestones if status else 0,
            "spend": status.cumulative_spend_usd if status else 0.0,
            "extra": extra,
        },
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _try_load_mock_backends() -> Any:
    """Attempt to import simulator.mock_backends; return module or None."""
    try:
        from simulator import mock_backends  # type: ignore[import-untyped]
        return mock_backends
    except (ImportError, ModuleNotFoundError):
        return None


async def _fallback_llm_handler(prompt: str, model: str) -> dict[str, Any]:
    """
    Built-in mock LLM handler returning a deterministic echo response.
    Cost: $0.0010 per call (mock pricing).
    """
    return {
        "response": f"[mock-llm:{model}] Echo: {prompt[:120]}",
        "model": model,
        "cost_usd": 0.0010,
    }


async def _fallback_tool_handler(
    tool_name: str,
    arguments: dict[str, Any],
    enriched_arguments: dict[str, Any],
) -> dict[str, Any]:
    """
    Built-in mock tool handler returning a deterministic stub response.
    Cost: $0.0005 per call (mock pricing).
    """
    return {
        "tool": tool_name,
        "result": f"[mock-tool:{tool_name}] executed OK",
        "cost_usd": 0.0005,
    }


# ---------------------------------------------------------------------------
# Token extraction helper
# ---------------------------------------------------------------------------

def _extract_token(authorization: str | None) -> str:
    """Parse ``Bearer <token>`` and return the token, or raise 403."""
    if not authorization:
        raise HTTPException(status_code=403, detail="Missing Authorization header.")
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=403, detail="Invalid Authorization header format."
        )
    return parts[1]


# ===================================================================
# ENDPOINTS
# ===================================================================

# -- POST /v1/agents/register ----------------------------------------------

@app.post("/v1/agents/register", response_model=AgentRegisterResponse)
async def register_agent(req: AgentRegisterRequest) -> AgentRegisterResponse:
    try:
        status, token = vault.register_agent(
            agent_id=req.agent_id,
            role=req.role,
            budget_usd=req.budget_usd,
            baseline_cost_per_milestone=req.baseline_cost_per_milestone,
        )
    except PolicyViolation as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    if config.MOCK_MODE:
        mock_backends = _try_load_mock_backends()
        if mock_backends and hasattr(mock_backends, "begin_checkpoint"):
            mock_backends.begin_checkpoint(req.agent_id)

    ledger.append(
        agent_id=req.agent_id,
        event_type="REGISTER",
        payload=req.model_dump(),
        agent_status=status,
    )
    return AgentRegisterResponse(
        agent_id=status.agent_id,
        session_token=token,
        state=status.state,
    )


# -- POST /v1/agents/{agent_id}/kill ----------------------------------------

@app.post("/v1/agents/{agent_id}/kill", response_model=AgentStatus)
async def kill_agent(agent_id: str) -> AgentStatus:
    try:
        status = vault.revoke_agent(agent_id)
    except PolicyViolation as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    # Rollback mock backend state when agent is KILLED
    if config.MOCK_MODE:
        mock_backends = _try_load_mock_backends()
        if mock_backends and hasattr(mock_backends, "rollback_uncommitted"):
            mock_backends.rollback_uncommitted(agent_id)

    ledger.append(
        agent_id=agent_id,
        event_type="KILL_SWITCH",
        payload={"source": "api", "reason": "Manual kill switch activated."},
        agent_status=status,
    )
    return status


# -- GET /v1/agents ---------------------------------------------------------

@app.get("/v1/agents", response_model=list[AgentStatus])
async def list_agents() -> list[AgentStatus]:
    return vault.list_agents()


# -- POST /v1/llm/proxy ----------------------------------------------------

@app.post("/v1/llm/proxy", response_model=ProxyResponse)
async def llm_proxy(
    req: LLMProxyRequest,
    authorization: str | None = Header(default=None),
) -> ProxyResponse:
    token = _extract_token(authorization)
    try:
        record = vault.resolve_token(token)
    except PolicyViolation as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    agent_id = record.status.agent_id

    # Signal C — scan prompt
    try:
        breaker.check_signal_c(agent_id, req.prompt)
    except PolicyViolation as exc:
        ledger.append(
            agent_id=agent_id,
            event_type="POLICY_BLOCK",
            payload={"signal": "C", "reason": str(exc)},
            agent_status=record.status,
        )
        raise HTTPException(status_code=403, detail=str(exc))

    # Gate check
    try:
        breaker.gate(agent_id, tool_name="llm_complete", is_read_only=True)
    except PolicyViolation as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except CircuitBreakerOpen as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    # Execute via mock or upstream backend
    mock_backends = _try_load_mock_backends() if config.MOCK_MODE else None
    if mock_backends and hasattr(mock_backends, "execute_mock_llm"):
        response_text, cost, env_hash = mock_backends.execute_mock_llm(
            agent_id, req.prompt, req.model
        )
        result: dict[str, Any] = {"response": response_text, "cost_usd": cost}
    else:
        result = await _fallback_llm_handler(req.prompt, req.model)
        cost = float(result.get("cost_usd", 0.0010))
        env_hash = _compute_env_hash(agent_id, result.get("response", ""))

    vault.add_spend(agent_id, cost)
    if req.milestone_completed:
        vault.increment_milestones(agent_id)
        if mock_backends and hasattr(mock_backends, "begin_checkpoint"):
            mock_backends.begin_checkpoint(agent_id)

    # Signal A — loop detection (using "llm_complete" as pseudo tool)
    breaker.check_signal_a(
        agent_id, "llm_complete", {"prompt": req.prompt, "model": req.model}, env_hash
    )
    # Signal B — spend check
    breaker.check_signal_b(agent_id)

    status = vault.get_agent_status(agent_id)
    assert status is not None

    ledger.append(
        agent_id=agent_id,
        event_type="LLM_CALL",
        payload={
            "prompt_preview": req.prompt[:200],
            "model": req.model,
            "cost_usd": cost,
            "env_state_hash": env_hash,
            "breaker_state": status.state,
        },
        agent_status=status,
    )

    return ProxyResponse(
        status="ok",
        result=result.get("response", result),
        env_state_hash=env_hash,
        cost_usd=cost,
        cumulative_spend_usd=status.cumulative_spend_usd,
        breaker_state=status.state,
    )


# -- POST /v1/tools/proxy ---------------------------------------------------

@app.post("/v1/tools/proxy", response_model=ProxyResponse)
async def tool_proxy(
    req: ToolProxyRequest,
    authorization: str | None = Header(default=None),
) -> ProxyResponse:
    token = _extract_token(authorization)
    try:
        record = vault.resolve_token(token)
    except PolicyViolation as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    agent_id = record.status.agent_id
    is_read = _is_read_only_tool(req.tool_name)

    # Signal C — scan serialised arguments + tool name
    scan_text = req.tool_name + " " + json.dumps(req.arguments, sort_keys=True, ensure_ascii=False)
    try:
        breaker.check_signal_c(
            agent_id, scan_text, tool_name=req.tool_name, record=record
        )
    except PolicyViolation as exc:
        ledger.append(
            agent_id=agent_id,
            event_type="POLICY_BLOCK",
            payload={"signal": "C", "tool": req.tool_name, "reason": str(exc)},
            agent_status=record.status,
        )
        raise HTTPException(status_code=403, detail=str(exc))

    # Email domain enforcement
    if req.tool_name == "send_email":
        try:
            vault.check_email_domain(req.arguments)
        except PolicyViolation as exc:
            breaker.check_signal_c(agent_id, str(exc))  # may kill
            ledger.append(
                agent_id=agent_id,
                event_type="POLICY_BLOCK",
                payload={"signal": "C", "tool": req.tool_name, "reason": str(exc)},
                agent_status=record.status,
            )
            raise HTTPException(status_code=403, detail=str(exc))

    # Gate check (breaker state)
    try:
        breaker.gate(agent_id, tool_name=req.tool_name, is_read_only=is_read)
    except PolicyViolation as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except CircuitBreakerOpen as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    # Inject secrets for outbound execution (never returned to caller)
    enriched_args = vault.inject_secrets(req.tool_name, req.arguments)

    # Execute via mock or upstream backend
    mock_backends = _try_load_mock_backends() if config.MOCK_MODE else None
    if mock_backends and hasattr(mock_backends, "execute_mock_tool"):
        tool_result, cost, env_hash = mock_backends.execute_mock_tool(
            agent_id, req.tool_name, req.arguments
        )
        result: dict[str, Any] = {"result": tool_result, "cost_usd": cost}
    else:
        result = await _fallback_tool_handler(
            req.tool_name, req.arguments, enriched_args
        )
        cost = float(result.get("cost_usd", 0.0005))
        env_hash = _compute_env_hash(
            agent_id, json.dumps(result, sort_keys=True, default=str)
        )

    vault.add_spend(agent_id, cost)
    if req.milestone_completed:
        vault.increment_milestones(agent_id)
        if mock_backends and hasattr(mock_backends, "begin_checkpoint"):
            mock_backends.begin_checkpoint(agent_id)

    status = vault.get_agent_status(agent_id)
    assert status is not None

    if status.state == "HALF-OPEN":
        # Evaluate the HALF-OPEN probe against the existing loop window
        # before check_signal_a appends the probe record itself.
        shingles = breaker.get_shingles(req.tool_name, req.arguments)
        breaker.evaluate_half_open_probe(
            agent_id, success=True, shingles=shingles, new_env_hash=env_hash
        )
        breaker.check_signal_b(agent_id)
        status = vault.get_agent_status(agent_id)
        assert status is not None
    else:
        # Signal A — loop detection
        breaker.check_signal_a(agent_id, req.tool_name, req.arguments, env_hash)
        # Signal B — spend check
        breaker.check_signal_b(agent_id)
        status = vault.get_agent_status(agent_id)
        assert status is not None

    ledger.append(
        agent_id=agent_id,
        event_type="TOOL_CALL",
        payload={
            "tool_name": req.tool_name,
            "arguments": req.arguments,  # original args (no secrets)
            "cost_usd": cost,
            "env_state_hash": env_hash,
            "breaker_state": status.state,
        },
        agent_status=status,
    )

    return ProxyResponse(
        status="ok",
        result=result.get("result", result),
        env_state_hash=env_hash,
        cost_usd=cost,
        cumulative_spend_usd=status.cumulative_spend_usd,
        breaker_state=status.state,
    )


# -- POST /v1/traces/{agent_id}/export --------------------------------------

@app.post("/v1/traces/{agent_id}/export")
async def export_trace(agent_id: str) -> JSONResponse:
    status = vault.get_agent_status(agent_id)
    if status is None:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found.")
    path = ledger.export_trace(agent_id, agent_status=status)
    return JSONResponse(
        content={"status": "exported", "path": path, "agent_id": agent_id}
    )


# -- GET /v1/events (SSE) ---------------------------------------------------

@app.get("/v1/events")
async def sse_events(request: Request) -> StreamingResponse:
    """
    Server-Sent Events stream delivering real-time ``SSEMessage`` payloads.

    Handles ``asyncio.CancelledError`` cleanly so uvicorn shuts down on Ctrl+C.
    """
    queue = ledger.subscribe()

    async def _event_generator():
        try:
            while True:
                # Check if client disconnected
                if await request.is_disconnected():
                    break
                try:
                    msg: SSEMessage = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: {msg.type}\ndata: {msg.model_dump_json()}\n\n"
                except asyncio.TimeoutError:
                    # Send keepalive comment
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            # Clean exit on Ctrl+C / shutdown
            pass
        finally:
            ledger.unsubscribe(queue)

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Uvicorn entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "gateway.main:app",
        host=config.GATEWAY_HOST,
        port=config.GATEWAY_PORT,
        log_level="info",
    )
