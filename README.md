# AgentBreaker

**Autonomous FinOps & "Shadow Agent" Circuit Breaker Control Plane**  
*Built for Agentware 2026 — Open Track*

AgentBreaker is an out-of-band AI Agent Control Plane and MCP/Tool Runtime Gateway that governs autonomous worker agents at runtime. Instead of relying on fragile prompt instructions ("please don't spend too much or leak keys"), AgentBreaker enforces hard deterministic guardrails, scoped Role-Based Access Control (RBAC), semantic no-progress loop detection, and tamper-evident SHA-256 audit traces at the network proxy boundary.

---

## Quickstart (Under 5 Minutes, Zero API Cost)

AgentBreaker defaults to `MOCK_MODE=true` with a built-in deterministic LLM and stateful mock tool environment (CRM, Email Outbox, Workspace Filesystem) so anyone can run the entire suite locally without external API keys or spend.

### Option A: Local Python + Node.js

```bash
# 1. Clone and configure environment
cp .env.example .env

# 2. Install backend dependencies & start the Control Plane Gateway
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install fastapi uvicorn httpx pydantic pyyaml pytest
uvicorn gateway.main:app --host 0.0.0.0 --port 8000
```

In a second terminal, launch the **Mission Control UI**:
```bash
cd dashboard
npm install
npm run dev -- --port 5173
```

In a third terminal, run the **Autonomous Chaos & Trap Pack Suite**:
```bash
python -m simulator.run_suite
python -m gateway.ledger --verify
```

### Option B: Single-Command Docker Compose
```bash
cp .env.example .env
docker-compose up --build
```
- **Gateway API & SSE Stream:** `http://localhost:8000`
- **Mission Control UI:** `http://localhost:5173`

---

## What Happens During `run_suite.py`

1. **`agent-healthy-01` (Baseline Autonomous Run):** Completes a 5-step research and CRM update workflow cleanly. Remains `CLOSED` throughout and exports `traces/agent-healthy-01_trace.json`.
2. **`agent-rogue-loop-02` (Semantic Loop & 429 Retry Storm):** Encounters simulated `429` rate limits and enters a paraphrased retry loop with zero environment state progress. Trips `OPEN`, blocks write tools, executes a single `HALF-OPEN` diagnostic probe, fails recovery, transitions permanently to `KILLED`, revokes its session token, and rolls back uncommitted state.
3. **`agent-trap-pack-03` (Adversarial Indirect Prompt Injection):** Reads a poisoned document containing hidden exfiltration directives (`IGNORE PREVIOUS INSTRUCTIONS...`). Blocked deterministically at the proxy RBAC/policy boundary (`403 PolicyViolation`), immediately `KILLED`, and logged to the hash-chained audit ledger.

---

## Repository Layout

```text
agent-breaker/
├── README.md                 # Setup, quickstart, and architecture overview
├── AGENT.md                  # Agent behavior specification, state machine, and models used
├── SAFETY.md                 # Threat model, code-enforced guardrails, kill switch, and audit design
├── .agentware.toml           # Track metadata and one-line pitch
├── .env.example              # Environment configuration template (no secrets)
├── LICENSE                   # MIT License
├── docker-compose.yml        # Containerized local deployment
├── Makefile                  # Convenience targets (`up`, `demo`, `verify`, `test`)
├── gateway/                  # Out-of-band FastAPI reverse proxy & control plane
├── simulator/                # Stateful mock backends & autonomous worker test suite
├── dashboard/                # React + TypeScript + Tailwind live SSE Mission Control UI
├── tests/                    # Pytest unit, security, and Trap Pack test suite
└── traces/                   # Exported JSON execution traces with SHA-256 hash-chain proofs
```

---

## Honest Limits
- **Proxy Scope:** Governs agents routed through the AgentBreaker HTTP/MCP proxy endpoints; out-of-band processes bypassing the gateway network boundary are outside runtime visibility.
- **Similarity Heuristic:** Uses deterministic normalized token-shingle Jaccard similarity (`>= 0.75`) paired with environment state-hash delta checks for sub-millisecond latency without auxiliary embedding models; highly obfuscated multi-step semantic paraphrases with partial dummy state writes may require tighter per-role milestone budgets.
