"""
gateway.ledger — Append-only hash-chained audit ledger.

Storage: SQLite with WAL journal mode.
Integrity: ``entry_hash = sha256(f"{prev_hash}:{agent_id}:{event_type}:{payload_json}")``
Real-time: Broadcasts every new event + updated AgentStatus to SSE subscribers
           via ``asyncio.Queue`` instances.
CLI: ``python -m gateway.ledger --verify`` validates the entire hash chain.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from gateway import config
from gateway.models import AgentStatus, LedgerEvent, SSEMessage

# Genesis previous-hash sentinel
_GENESIS_PREV_HASH = "0" * 64


class Ledger:
    """
    Append-only, hash-chained SQLite ledger with live SSE fanout.
    """

    def __init__(self, db_path: str | None = None) -> None:
        self._db_path = db_path or config.SQLITE_DB_PATH
        # Ensure parent directory exists
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ledger_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp   TEXT    NOT NULL,
                agent_id    TEXT    NOT NULL,
                event_type  TEXT    NOT NULL,
                payload_json TEXT   NOT NULL,
                prev_hash   TEXT    NOT NULL,
                entry_hash  TEXT    NOT NULL
            );
            """
        )
        self._conn.commit()

        # SSE subscriber queues
        self._subscribers: list[asyncio.Queue[SSEMessage]] = []
        # Cache the latest hash for chain continuity
        self._last_hash: str = self._fetch_last_hash()

    # -- Internal helpers ---------------------------------------------------

    def _fetch_last_hash(self) -> str:
        row = self._conn.execute(
            "SELECT entry_hash FROM ledger_events ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return row[0] if row else _GENESIS_PREV_HASH

    @staticmethod
    def _compute_hash(
        prev_hash: str, agent_id: str, event_type: str, payload_json: str
    ) -> str:
        raw = f"{prev_hash}:{agent_id}:{event_type}:{payload_json}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    # -- Public API ---------------------------------------------------------

    def append(
        self,
        agent_id: str,
        event_type: str,
        payload: dict[str, Any],
        agent_status: AgentStatus | None = None,
    ) -> LedgerEvent:
        """
        Append an event to the ledger, compute hash chain link, and
        broadcast to all SSE subscribers.
        """
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        payload_json = json.dumps(payload, sort_keys=True, default=str)
        prev_hash = self._last_hash
        entry_hash = self._compute_hash(prev_hash, agent_id, event_type, payload_json)

        cur = self._conn.execute(
            """
            INSERT INTO ledger_events
                (timestamp, agent_id, event_type, payload_json, prev_hash, entry_hash)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (ts, agent_id, event_type, payload_json, prev_hash, entry_hash),
        )
        self._conn.commit()
        row_id = cur.lastrowid or 0
        self._last_hash = entry_hash

        event = LedgerEvent(
            id=row_id,
            timestamp=ts,
            agent_id=agent_id,
            event_type=event_type,
            payload=payload,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )

        # Broadcast to SSE subscribers
        self._broadcast(event, agent_status)
        return event

    def _broadcast(
        self, event: LedgerEvent, agent_status: AgentStatus | None
    ) -> None:
        """Push event + optional agent status update to all subscriber queues."""
        ledger_msg = SSEMessage(
            type="ledger_event",
            data=event.model_dump(),
        )
        status_msg: SSEMessage | None = None
        if agent_status is not None:
            status_msg = SSEMessage(
                type="agent_update",
                data=agent_status.model_dump(),
            )
        dead: list[int] = []
        for idx, q in enumerate(self._subscribers):
            try:
                q.put_nowait(ledger_msg)
                if status_msg is not None:
                    q.put_nowait(status_msg)
            except asyncio.QueueFull:
                dead.append(idx)
        # Remove full/dead queues (iterate in reverse to preserve indices)
        for idx in reversed(dead):
            self._subscribers.pop(idx)

    def subscribe(self) -> asyncio.Queue[SSEMessage]:
        """Create and return a new SSE subscriber queue."""
        q: asyncio.Queue[SSEMessage] = asyncio.Queue(maxsize=256)
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[SSEMessage]) -> None:
        """Remove a subscriber queue."""
        try:
            self._subscribers.remove(q)
        except ValueError:
            pass

    # -- Query helpers ------------------------------------------------------

    def get_events_for_agent(self, agent_id: str) -> list[LedgerEvent]:
        """Return all ledger events for a given agent, ordered by id."""
        rows = self._conn.execute(
            "SELECT id, timestamp, agent_id, event_type, payload_json, prev_hash, entry_hash "
            "FROM ledger_events WHERE agent_id = ? ORDER BY id",
            (agent_id,),
        ).fetchall()
        return [
            LedgerEvent(
                id=r[0],
                timestamp=r[1],
                agent_id=r[2],
                event_type=r[3],
                payload=json.loads(r[4]),
                prev_hash=r[5],
                entry_hash=r[6],
            )
            for r in rows
        ]

    # -- Trace export -------------------------------------------------------

    def export_trace(
        self,
        agent_id: str,
        agent_status: AgentStatus | None = None,
        output_dir: str = "traces",
    ) -> str:
        """
        Export an ordered JSON trace for *agent_id* to ``output_dir/``.

        Returns the absolute path of the written file.
        """
        events = self.get_events_for_agent(agent_id)
        out_path = Path(output_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        file_path = out_path / f"{agent_id}_trace.json"

        trace: dict[str, Any] = {
            "agent_id": agent_id,
            "total_events": len(events),
            "final_state": agent_status.state if agent_status else "UNKNOWN",
            "human_interventions": 0,
            "summary_metrics": {
                "cumulative_spend_usd": (
                    agent_status.cumulative_spend_usd if agent_status else 0.0
                ),
                "completed_milestones": (
                    agent_status.completed_milestones if agent_status else 0
                ),
                "budget_usd": agent_status.budget_usd if agent_status else 0.0,
                "role": agent_status.role if agent_status else "unknown",
            },
            "events": [e.model_dump() for e in events],
        }

        with open(file_path, "w", encoding="utf-8") as fh:
            json.dump(trace, fh, indent=2, default=str)
        return str(file_path.resolve())

    # -- Chain verification -------------------------------------------------

    def verify_chain(self) -> tuple[bool, int | None]:
        """
        Walk the entire ledger and verify every hash link.

        Returns ``(True, None)`` if valid, or ``(False, row_id)`` on the first
        corrupted entry.
        """
        rows = self._conn.execute(
            "SELECT id, agent_id, event_type, payload_json, prev_hash, entry_hash "
            "FROM ledger_events ORDER BY id"
        ).fetchall()

        expected_prev = _GENESIS_PREV_HASH
        for row in rows:
            row_id, agent_id, event_type, payload_json, prev_hash, entry_hash = row
            if prev_hash != expected_prev:
                return False, row_id
            computed = self._compute_hash(prev_hash, agent_id, event_type, payload_json)
            if computed != entry_hash:
                return False, row_id
            expected_prev = entry_hash
        return True, None

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()


# ---------------------------------------------------------------------------
# CLI entrypoint: python -m gateway.ledger --verify
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="AgentBreaker Ledger CLI")
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Verify the hash chain integrity and exit.",
    )
    args = parser.parse_args()

    if args.verify:
        ledger = Ledger()
        valid, bad_id = ledger.verify_chain()
        ledger.close()
        if valid:
            print("✓ Hash chain is valid.")
            sys.exit(0)
        else:
            print(f"✗ Hash chain corrupted at row ID {bad_id}.")
            sys.exit(1)
    else:
        parser.print_help()
