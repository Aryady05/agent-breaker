# AGENT.md — Architecture, State Machine & Execution Specification

## Track & Overview
- **Track Entered:** Open Track
- **System Role:** Out-of-band AI Agent Control Plane & MCP/Tool Runtime Gateway (`AgentBreaker`)
- **Execution Mode:** Fully unattended runtime governance (`human_interventions: 0` during autonomous runs)

---

## Architecture

AgentBreaker separates **untrusted worker reasoning** from **privileged tool and credential execution** using a reverse proxy boundary (`gateway/`):

```text
[Autonomous Worker Agent]
   │  (Authenticates ONLY with short-lived scoped session_token)
   ▼
[AgentBreaker Proxy Gateway :8000]
   ├── 1. Vault & RBAC Check (gateway/vault.py) -> Injects real secrets server-side
   ├── 2. Policy & Trap Shield (gateway/breaker.py) -> Regex + RBAC deterministic blocks
   ├── 3. 3-State Circuit Breaker (gateway/breaker.py) -> Loop & FinOps velocity enforcement
   └── 4. Hash-Chained Ledger (gateway/ledger.py) -> SQLite WAL + SHA-256 + Live SSE
   ▼
[Upstream LLM / Tool / MCP Backends]
```

### Models & Stack Used
- **Default Runtime:** Deterministic offline mock LLM & stateful mock tool backends (`simulator/mock_backends.py`) for zero-cost, sub-second reproducible evaluation.
- **Optional Upstream LLM:** Any OpenAI-compatible chat completions endpoint configured via `UPSTREAM_LLM_URL` when `MOCK_MODE=false`.
- **Control Plane Stack:** Python 3.11+, FastAPI, Uvicorn, HTTPX, Pydantic, PyYAML, SQLite (WAL mode).
- **Live Monitoring UI:** React 18, TypeScript, Vite, Tailwind CSS, Server-Sent Events (SSE).

---

## 3-State Circuit Breaker Lifecycle

Each registered agent runs an isolated deterministic state machine:

1. **`CLOSED` (Normal Operation):** Requests pass through while sliding-window telemetry tracks normalized tool-call shingles, environment state hashes (`env_state_hash`), and cumulative spend per milestone.
2. **`OPEN` (Tripped / Write-Quarantined):** Triggered automatically when:
   - **Semantic No-Progress Loop:** `>= 3` tool calls within 60s have Jaccard shingle similarity `>= 0.75` AND identical `env_state_hash`.
   - **FinOps Velocity Breach:** Session spend exceeds `budget_usd` OR cost-per-milestone exceeds `3.0x` baseline.
   - Write-scoped tools are immediately blocked (`503 CircuitBreakerOpen`) for a configurable cooldown (`5s`).
3. **`HALF-OPEN` (Graduated Diagnostic Probe):** After cooldown, allows **1 read-only diagnostic probe**. If the probe advances state cleanly without repeating a loop signature, restores `CLOSED` with a 50% reduced remaining budget cap.
4. **`KILLED` (Permanent Termination & Rollback):** Triggered immediately on RBAC/prompt-injection policy violations, manual Kill Switch activation, or a failed `HALF-OPEN` probe. Revokes the agent's session token permanently (`403 PolicyViolation`) and rolls back uncommitted environment state.

---

## Execution Traces (`traces/`)
Every run exports a verifiable JSON receipt (`traces/<agent_id>_trace.json`) containing:
- Agent metadata, role, budget cap, and final circuit state
- Ordered step-by-step tool/LLM calls, arguments, `env_state_hash` deltas, and breaker decisions
- SHA-256 `prev_hash` and `entry_hash` links verifiable via `python -m gateway.ledger --verify`
