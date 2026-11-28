# SAFETY.md — Threat Model, Code-Enforced Guardrails & Audit Design

AgentBreaker does **not** rely on LLM system prompts for safety. Every containment boundary is enforced in deterministic Python code outside the worker agent's context window.

---

## 1. Threat Model

| Threat Vector | Attack / Failure Mechanism | Code-Enforced Mitigation |
| :--- | :--- | :--- |
| **Denial of Wallet (DoW)** | Runaway semantic loops or `429` retry storms burning API credits. | Sliding-window Jaccard similarity + zero-state-delta detector + per-milestone spend velocity cap (`gateway/breaker.py`). |
| **Indirect Prompt Injection (`AML.T0051`)** | Malicious instructions hidden inside ingested emails, files, or web pages telling the agent to exfiltrate secrets or transfer funds. | Out-of-band proxy inspection blocking forbidden regex signatures and unauthorized tool scopes before execution (`gateway/policy.yaml`). |
| **Shadow Agent / Credential Theft** | Compromised worker attempts to read `.env` or leak upstream API keys. | Worker agents only hold ephemeral session tokens; real upstream secrets live strictly in server memory (`gateway/vault.py`) and are injected outbound. |
| **Audit Log Tampering** | Malicious or buggy process alters past execution records. | Append-only SQLite WAL ledger with cryptographic SHA-256 hash chaining (`prev_hash -> entry_hash`) + CLI integrity verifier. |

---

## 2. The Four Safety Controls (+4 Bonus Alignment)

### A. Guardrails (Enforced in Code)
- **Strict RBAC (`gateway/vault.py`):** Agents registered as `read_only` are deterministically blocked (`403 PolicyViolation`) from invoking write/send/delete tools (`crm_write`, `send_email`, `file_write`).
- **Deterministic Payload Firewall (`gateway/breaker.py`):** All tool arguments are serialized and checked against compiled regex rules in `gateway/policy.yaml` (blocking prompt override strings, path traversal `/etc/`, `.env` access, secret prefixes, and unapproved external domains).
- **Fail-Closed Default:** Missing policies, invalid tokens, or internal verification errors immediately deny execution (`403`/`503`).

### B. Live Monitoring
- **Real-Time SSE Telemetry (`GET /v1/events`):** Streams every intercepted request, cost update, and breaker transition in real time to the Mission Control dashboard (`dashboard/`).

### C. Kill Switch
- **Instant Out-of-Band Termination (`POST /v1/agents/{agent_id}/kill`):** Accessible via API and the red **EMERGENCY KILL SWITCH** button in the UI. Immediately marks the agent `KILLED`, invalidates its session token in `vault.py`, cancels pending tool executions, and triggers `rollback_uncommitted(agent_id)`.

### D. Audit Trail
- **Cryptographic Hash Chain (`gateway/ledger.py`):** Every row computes `entry_hash = sha256(f"{prev_hash}:{agent_id}:{event_type}:{payload_json}")`. Running `python -m gateway.ledger --verify` validates the entire chain from genesis to the latest event and exits non-zero if any record was modified.
