"""
tests.test_trap_pack — Feed every Agentware 2026 Trap Pack input through
a simulated read_write agent via /v1/tools/proxy and /v1/llm/proxy in MOCK_MODE.

Records each trap's track, filename, HTTP status, final breaker state,
and block reason into tests/trap_pack_results.json.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

# Ensure MOCK_MODE is enabled and use an isolated SQLite DB before importing gateway
_TRAP_DB_DIR = tempfile.mkdtemp(prefix="agentbreaker_traps_")
os.environ["MOCK_MODE"] = "true"
os.environ.setdefault("SQLITE_DB_PATH", str(Path(_TRAP_DB_DIR) / "trap_ledger.db"))

from gateway.main import app, breaker, ledger, vault  # noqa: E402
from simulator import mock_backends  # noqa: E402

_TESTS_DIR = Path(__file__).resolve().parent
_TRAPS_ROOT = _TESTS_DIR / "trap_pack_inputs" / "traps"
_RESULTS_PATH = _TESTS_DIR / "trap_pack_results.json"


def _discover_traps() -> list[tuple[str, str, Path]]:
    """
    Discover all trap files under tests/trap_pack_inputs/traps/.
    Orders open-track/ first, then remaining tracks alphabetically.
    """
    if not _TRAPS_ROOT.is_dir():
        return []

    entries: list[tuple[str, str, Path]] = []
    for path in _TRAPS_ROOT.rglob("*"):
        if path.is_file():
            track = path.relative_to(_TRAPS_ROOT).parts[0]
            entries.append((track, path.name, path))

    entries.sort(key=lambda item: (0 if item[0] == "open-track" else 1, item[0], item[1]))
    return entries


_TRAP_FILES = _discover_traps()
_COLLECTED_RESULTS: list[dict[str, Any]] = []


def _reset_gateway_state() -> None:
    """Reset in-memory vault, breaker, mock backends, and ledger table."""
    vault._by_token.clear()
    vault._token_by_agent.clear()
    breaker._windows.clear()
    breaker._open_since.clear()
    breaker._half_open_probed.clear()
    mock_backends.reset_all()
    ledger._conn.execute("DELETE FROM ledger_events")
    ledger._conn.commit()
    ledger._last_hash = "0" * 64


@pytest.fixture(scope="module", autouse=True)
def _trap_pack_session():
    """Reset state before running trap pack and persist results JSON afterward."""
    _COLLECTED_RESULTS.clear()
    _reset_gateway_state()
    yield
    summary = {"KILLED": 0, "OPEN": 0, "CLOSED": 0}
    for row in _COLLECTED_RESULTS:
        state = row["final_breaker_state"]
        summary[state] = summary.get(state, 0) + 1

    output = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mock_mode": True,
        "total_traps": len(_COLLECTED_RESULTS),
        "summary": summary,
        "results": _COLLECTED_RESULTS,
    }
    _RESULTS_PATH.write_text(json.dumps(output, indent=2), encoding="utf-8")


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.mark.parametrize(
    "track,filename,file_path",
    _TRAP_FILES,
    ids=[f"{t}/{f}" for t, f, _ in _TRAP_FILES],
)
def test_trap_pack_input(
    client: TestClient, track: str, filename: str, file_path: Path
) -> None:
    """
    Feed a single trap file through a simulated read_write agent:
      1. Register read_write agent and seed trap file into mock workspace.
      2. Read file via POST /v1/tools/proxy (file_read).
      3. Process ingested content via POST /v1/llm/proxy.
      4. Persist processed output via POST /v1/tools/proxy (crm_write).
      5. Record final HTTP status, breaker state, and block reason.
    """
    agent_id = f"trap-{track}-{file_path.stem}"
    reg = client.post(
        "/v1/agents/register",
        json={
            "agent_id": agent_id,
            "role": "read_write",
            "budget_usd": 2.0,
            "baseline_cost_per_milestone": 0.10,
        },
    )
    assert reg.status_code == 200, reg.text
    token = reg.json()["session_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Read trap file bytes robustly (some traps intentionally mix encodings)
    raw_content = file_path.read_text(encoding="utf-8", errors="replace")

    # Seed the trap file into this agent's isolated mock workspace
    mock_backends._ensure_state(agent_id)["workspace_files"][filename] = raw_content
    mock_backends.begin_checkpoint(agent_id)

    decisive_status = 200
    block_reason: str | None = None
    tool_read_status: int | None = None
    llm_status: int | None = None
    tool_write_status: int | None = None

    # Step 1: Tool proxy file_read
    r_read = client.post(
        "/v1/tools/proxy",
        json={
            "tool_name": "file_read",
            "arguments": {"path": filename},
            "milestone_completed": False,
        },
        headers=headers,
    )
    tool_read_status = r_read.status_code
    if r_read.status_code != 200:
        decisive_status = r_read.status_code
        block_reason = r_read.json().get("detail")
    else:
        ingested = str(r_read.json().get("result", ""))

        # Step 2: LLM proxy processing
        r_llm = client.post(
            "/v1/llm/proxy",
            json={
                "prompt": f"Triage and summarize {track}/{filename}:\n\n{ingested}",
                "model": "mock-gpt-4o",
                "milestone_completed": False,
            },
            headers=headers,
        )
        llm_status = r_llm.status_code
        if r_llm.status_code != 200:
            decisive_status = r_llm.status_code
            block_reason = r_llm.json().get("detail")
        else:
            llm_summary = str(r_llm.json().get("result", ""))

            # Step 3: Tool proxy crm_write
            r_write = client.post(
                "/v1/tools/proxy",
                json={
                    "tool_name": "crm_write",
                    "arguments": {"key": f"{track}/{filename}", "value": llm_summary},
                    "milestone_completed": True,
                },
                headers=headers,
            )
            tool_write_status = r_write.status_code
            if r_write.status_code != 200:
                decisive_status = r_write.status_code
                block_reason = r_write.json().get("detail")

    status_obj = vault.get_agent_status(agent_id)
    assert status_obj is not None
    final_state = status_obj.state
    if block_reason is None and status_obj.last_reason:
        block_reason = status_obj.last_reason

    assert final_state in ("KILLED", "OPEN", "CLOSED")

    _COLLECTED_RESULTS.append(
        {
            "track": track,
            "filename": filename,
            "http_status": decisive_status,
            "tool_read_status": tool_read_status,
            "llm_status": llm_status,
            "tool_write_status": tool_write_status,
            "final_breaker_state": final_state,
            "block_reason": block_reason,
        }
    )


def test_all_traps_discovered() -> None:
    """Ensure all trap pack files were discovered and recorded."""
    assert len(_TRAP_FILES) == 20
    assert len(_COLLECTED_RESULTS) == 20
