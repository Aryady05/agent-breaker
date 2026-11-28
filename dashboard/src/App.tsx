import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  AgentStatus,
  BreakerState,
  LedgerEvent,
  SSEMessage,
} from "./types";

const GATEWAY_URL = "http://localhost:8000";

type SSEConnectionState = "CONNECTED" | "RECONNECTING";

const STATE_BADGE_CLASSES: Record<BreakerState, string> = {
  CLOSED:
    "bg-emerald-500/15 text-emerald-300 border border-emerald-500/40 shadow-[0_0_12px_rgba(16,185,129,0.15)]",
  OPEN: "bg-amber-500/15 text-amber-300 border border-amber-500/40 shadow-[0_0_12px_rgba(245,158,11,0.15)]",
  "HALF-OPEN":
    "bg-sky-500/15 text-sky-300 border border-sky-500/40 shadow-[0_0_12px_rgba(14,165,233,0.15)]",
  KILLED:
    "bg-rose-500/20 text-rose-300 border border-rose-500/50 shadow-[0_0_12px_rgba(244,63,94,0.2)]",
};

const STATE_DOT_CLASSES: Record<BreakerState, string> = {
  CLOSED: "bg-emerald-400",
  OPEN: "bg-amber-400 animate-pulse",
  "HALF-OPEN": "bg-sky-400 animate-pulse",
  KILLED: "bg-rose-500",
};

function getEventBadgeClass(eventType: string): string {
  switch (eventType) {
    case "POLICY_BLOCK":
    case "KILL_SWITCH":
      return "bg-rose-500/15 text-rose-300 border border-rose-500/30";
    case "REGISTER":
      return "bg-emerald-500/15 text-emerald-300 border border-emerald-500/30";
    case "LLM_CALL":
      return "bg-sky-500/15 text-sky-300 border border-sky-500/30";
    case "TOOL_CALL":
      return "bg-indigo-500/15 text-indigo-300 border border-indigo-500/30";
    default:
      return "bg-slate-800 text-slate-300 border border-slate-700";
  }
}

function formatPayloadSummary(event: LedgerEvent): string {
  const p = event.payload;
  if (event.event_type === "TOOL_CALL") {
    const tool = String(p.tool_name ?? "unknown");
    const args = p.arguments ? JSON.stringify(p.arguments) : "{}";
    const state = p.breaker_state ? ` -> ${String(p.breaker_state)}` : "";
    const cost =
      typeof p.cost_usd === "number" ? ` ($${p.cost_usd.toFixed(3)})` : "";
    return `${tool}(${args})${cost}${state}`;
  }
  if (event.event_type === "LLM_CALL") {
    const model = String(p.model ?? "llm");
    const preview = String(p.prompt_preview ?? "").slice(0, 72);
    const cost =
      typeof p.cost_usd === "number" ? ` ($${p.cost_usd.toFixed(3)})` : "";
    return `[${model}] "${preview}"${cost}`;
  }
  if (event.event_type === "POLICY_BLOCK") {
    const sig = p.signal ? `Signal ${String(p.signal)}: ` : "";
    const tool = p.tool ? `[${String(p.tool)}] ` : "";
    return `${sig}${tool}${String(p.reason ?? "Blocked")}`;
  }
  if (event.event_type === "KILL_SWITCH") {
    return String(p.reason ?? "Emergency kill switch activated");
  }
  if (event.event_type === "REGISTER") {
    const role = String(p.role ?? "unknown");
    const budget =
      typeof p.budget_usd === "number" ? `$${p.budget_usd.toFixed(2)}` : "$0.00";
    return `Registered role=${role}, budget=${budget}`;
  }
  return JSON.stringify(p);
}

function shortHash(hash: string): string {
  if (!hash || hash.length < 14) return hash || "—";
  return `${hash.slice(0, 8)}…${hash.slice(-6)}`;
}

export default function App() {
  const [agents, setAgents] = useState<AgentStatus[]>([]);
  const [ledgerEvents, setLedgerEvents] = useState<LedgerEvent[]>([]);
  const [sseStatus, setSseStatus] = useState<SSEConnectionState>("RECONNECTING");
  const [killingIds, setKillingIds] = useState<Record<string, boolean>>({});
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [chainVerifiedNote, setChainVerifiedNote] = useState<string | null>(
    null
  );
  const ledgerScrollRef = useRef<HTMLDivElement | null>(null);

  const fetchAgents = useCallback(async () => {
    try {
      const res = await fetch(`${GATEWAY_URL}/v1/agents`);
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      const data: AgentStatus[] = await res.json();
      setAgents(data);
      setFetchError(null);
    } catch (err) {
      setFetchError(
        err instanceof Error ? err.message : "Failed to connect to gateway"
      );
    }
  }, []);

  useEffect(() => {
    void fetchAgents();

    const eventSource = new EventSource(`${GATEWAY_URL}/v1/events`);

    eventSource.onopen = () => {
      setSseStatus("CONNECTED");
      setFetchError(null);
      void fetchAgents();
    };

    eventSource.onerror = () => {
      setSseStatus("RECONNECTING");
    };

    const handleAgentUpdate = (evt: MessageEvent<string>) => {
      try {
        const msg = JSON.parse(evt.data) as SSEMessage;
        if (msg.type !== "agent_update") return;
        const updated = msg.data;
        setAgents((prev) => {
          const idx = prev.findIndex((a) => a.agent_id === updated.agent_id);
          if (idx === -1) {
            return [...prev, updated];
          }
          const next = [...prev];
          next[idx] = updated;
          return next;
        });
      } catch {
        // Ignore malformed SSE payload
      }
    };

    const handleLedgerEvent = (evt: MessageEvent<string>) => {
      try {
        const msg = JSON.parse(evt.data) as SSEMessage;
        if (msg.type !== "ledger_event") return;
        const incoming = msg.data;
        setLedgerEvents((prev) => {
          if (prev.some((e) => e.id === incoming.id)) return prev;
          const next = [incoming, ...prev];
          return next.slice(0, 250);
        });
      } catch {
        // Ignore malformed SSE payload
      }
    };

    eventSource.addEventListener(
      "agent_update",
      handleAgentUpdate as EventListener
    );
    eventSource.addEventListener(
      "ledger_event",
      handleLedgerEvent as EventListener
    );

    return () => {
      eventSource.removeEventListener(
        "agent_update",
        handleAgentUpdate as EventListener
      );
      eventSource.removeEventListener(
        "ledger_event",
        handleLedgerEvent as EventListener
      );
      eventSource.close();
    };
  }, [fetchAgents]);

  const handleKillAgent = async (agentId: string) => {
    setKillingIds((prev) => ({ ...prev, [agentId]: true }));
    try {
      const res = await fetch(
        `${GATEWAY_URL}/v1/agents/${encodeURIComponent(agentId)}/kill`,
        { method: "POST" }
      );
      if (res.ok) {
        const updated: AgentStatus = await res.json();
        setAgents((prev) =>
          prev.map((a) => (a.agent_id === updated.agent_id ? updated : a))
        );
      }
    } finally {
      setKillingIds((prev) => ({ ...prev, [agentId]: false }));
    }
  };

  // Aggregate fleet budget & spend metrics
  const { totalBudget, totalSpend, activeCount, killedCount } = useMemo(() => {
    return agents.reduce(
      (acc, a) => {
        acc.totalBudget += a.budget_usd;
        acc.totalSpend += a.cumulative_spend_usd;
        if (a.state === "KILLED") acc.killedCount += 1;
        else acc.activeCount += 1;
        return acc;
      },
      { totalBudget: 0, totalSpend: 0, activeCount: 0, killedCount: 0 }
    );
  }, [agents]);

  // Verify prev_hash -> entry_hash continuity across contiguous streamed events
  const hashChainStatus = useMemo(() => {
    if (ledgerEvents.length === 0) {
      return { valid: true, checkedLinks: 0 };
    }
    const ordered = [...ledgerEvents].sort((a, b) => a.id - b.id);
    let checkedLinks = 0;
    for (let i = 1; i < ordered.length; i += 1) {
      const prev = ordered[i - 1];
      const curr = ordered[i];
      if (curr.id === prev.id + 1) {
        checkedLinks += 1;
        if (curr.prev_hash !== prev.entry_hash) {
          return { valid: false, checkedLinks };
        }
      }
    }
    return { valid: true, checkedLinks };
  }, [ledgerEvents]);

  const handleVerifyBadgeClick = () => {
    setChainVerifiedNote(
      hashChainStatus.valid
        ? `Stream chain intact (${ledgerEvents.length} events, ${hashChainStatus.checkedLinks} contiguous links verified). Full DB check: python -m gateway.ledger --verify`
        : "Hash chain mismatch detected in live stream!"
    );
    window.setTimeout(() => setChainVerifiedNote(null), 5000);
  };

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 flex flex-col">
      {/* Top Control Plane Header */}
      <header className="sticky top-0 z-20 border-b border-slate-800/80 bg-slate-950/90 backdrop-blur-md">
        <div className="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8 py-4 flex flex-wrap items-center justify-between gap-4">
          {/* Brand */}
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-emerald-500/10 border border-emerald-500/30 text-emerald-400">
              <svg
                className="h-5 w-5"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" />
                <path d="m9 12 2 2 4-4" />
              </svg>
            </div>
            <div>
              <h1 className="text-lg sm:text-xl font-semibold tracking-tight text-slate-50">
                AgentBreaker Control Plane
              </h1>
              <p className="text-xs text-slate-400">
                Out-of-Band Circuit Breaker &amp; Tamper-Evident Audit Gateway
              </p>
            </div>
          </div>

          {/* Right Status Telemetry */}
          <div className="flex flex-wrap items-center gap-3">
            {/* Total Protected Budget */}
            <div className="rounded-lg border border-slate-800 bg-slate-900/90 px-3.5 py-2">
              <div className="text-[10px] uppercase tracking-wider text-slate-400 font-medium">
                Protected Budget
              </div>
              <div className="font-mono text-sm font-semibold text-slate-100">
                ${totalBudget.toFixed(2)}
                <span className="ml-2 text-xs font-normal text-slate-400">
                  (${totalSpend.toFixed(3)} spent)
                </span>
              </div>
            </div>

            {/* Verify Hash Chain Badge */}
            <button
              type="button"
              onClick={handleVerifyBadgeClick}
              title="Click to inspect hash chain verification details"
              className={`flex items-center gap-2 rounded-lg px-3.5 py-2 text-xs font-semibold transition-colors ${
                hashChainStatus.valid
                  ? "border border-emerald-500/35 bg-emerald-500/10 text-emerald-300 hover:bg-emerald-500/20"
                  : "border border-rose-500/40 bg-rose-500/15 text-rose-300 hover:bg-rose-500/25"
              }`}
            >
              <svg
                className="h-4 w-4"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <rect width="18" height="11" x="3" y="11" rx="2" ry="2" />
                <path d="M7 11V7a5 5 0 0 1 10 0v4" />
              </svg>
              <span>
                Verify Hash Chain:{" "}
                {hashChainStatus.valid ? "VALID" : "MISMATCH"}
              </span>
            </button>

            {/* Live SSE Connection Indicator */}
            <div
              className={`flex items-center gap-2 rounded-lg px-3.5 py-2 text-xs font-mono font-semibold border ${
                sseStatus === "CONNECTED"
                  ? "border-emerald-500/35 bg-emerald-500/10 text-emerald-300"
                  : "border-amber-500/35 bg-amber-500/10 text-amber-300"
              }`}
            >
              <span
                className={`h-2 w-2 rounded-full ${
                  sseStatus === "CONNECTED"
                    ? "bg-emerald-400 animate-pulse"
                    : "bg-amber-400 animate-ping"
                }`}
              />
              <span>{sseStatus}</span>
            </div>
          </div>
        </div>

        {/* Optional banner when Verify Hash Chain badge clicked or gateway unreachable */}
        {chainVerifiedNote && (
          <div className="border-t border-emerald-500/20 bg-emerald-950/40 px-4 py-2 text-center font-mono text-xs text-emerald-300">
            {chainVerifiedNote}
          </div>
        )}
        {fetchError && (
          <div className="border-t border-amber-500/20 bg-amber-950/40 px-4 py-2 text-center text-xs text-amber-300">
            Gateway unreachable at {GATEWAY_URL} ({fetchError}) — retrying via
            SSE...
          </div>
        )}
      </header>

      {/* Main Content */}
      <main className="mx-auto w-full max-w-7xl flex-1 px-4 sm:px-6 lg:px-8 py-6 space-y-8">
        {/* Section 1: Agent Fleet Grid */}
        <section>
          <div className="mb-4 flex items-center justify-between">
            <div>
              <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-300">
                Agent Fleet Telemetry
              </h2>
              <p className="text-xs text-slate-400">
                {agents.length} registered • {activeCount} active • {killedCount}{" "}
                killed
              </p>
            </div>
            <button
              type="button"
              onClick={() => void fetchAgents()}
              className="rounded-md border border-slate-800 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-300 hover:border-slate-700 hover:bg-slate-800 transition-colors"
            >
              Refresh Fleet
            </button>
          </div>

          {agents.length === 0 ? (
            <div className="rounded-xl border border-dashed border-slate-800 bg-slate-900/40 p-10 text-center">
              <p className="text-sm font-medium text-slate-300">
                No autonomous agents registered yet.
              </p>
              <p className="mt-1 font-mono text-xs text-slate-500">
                Start the gateway and run:{" "}
                <span className="text-slate-300">
                  python -m simulator.run_suite
                </span>
              </p>
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-5 md:grid-cols-2 xl:grid-cols-3">
              {agents.map((agent) => {
                const isKilled = agent.state === "KILLED";
                const isTripped =
                  agent.state === "OPEN" ||
                  agent.state === "HALF-OPEN" ||
                  isKilled;
                const pct =
                  agent.budget_usd > 0
                    ? Math.min(
                        100,
                        (agent.cumulative_spend_usd / agent.budget_usd) * 100
                      )
                    : 0;

                const barColor = isKilled
                  ? "bg-rose-500"
                  : pct >= 90
                  ? "bg-amber-400"
                  : "bg-emerald-400";

                return (
                  <article
                    key={agent.agent_id}
                    className={`flex flex-col justify-between rounded-xl border bg-slate-900/80 p-5 transition-all ${
                      isKilled
                        ? "border-rose-500/40"
                        : agent.state === "OPEN"
                        ? "border-amber-500/40"
                        : agent.state === "HALF-OPEN"
                        ? "border-sky-500/40"
                        : "border-slate-800 hover:border-slate-700"
                    }`}
                  >
                    <div className="space-y-4">
                      {/* Card Header: agent_id + role + Breaker State */}
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <h3 className="truncate font-mono text-base font-semibold text-slate-50">
                            {agent.agent_id}
                          </h3>
                          <span className="mt-1 inline-flex items-center rounded bg-slate-800 px-2 py-0.5 font-mono text-[11px] font-medium text-slate-300 border border-slate-700">
                            RBAC: {agent.role}
                          </span>
                        </div>

                        <span
                          className={`inline-flex shrink-0 items-center gap-1.5 rounded-full px-2.5 py-1 font-mono text-xs font-bold ${
                            STATE_BADGE_CLASSES[agent.state]
                          }`}
                        >
                          <span
                            className={`h-1.5 w-1.5 rounded-full ${
                              STATE_DOT_CLASSES[agent.state]
                            }`}
                          />
                          {agent.state}
                        </span>
                      </div>

                      {/* Spend vs Budget Progress Bar */}
                      <div className="space-y-1.5">
                        <div className="flex items-center justify-between text-xs">
                          <span className="text-slate-400 font-medium">
                            Spend / Budget
                          </span>
                          <span className="font-mono font-semibold text-slate-200">
                            ${agent.cumulative_spend_usd.toFixed(2)} / $
                            {agent.budget_usd.toFixed(2)}
                          </span>
                        </div>
                        <div className="h-2 w-full overflow-hidden rounded-full bg-slate-800">
                          <div
                            className={`h-full rounded-full transition-all duration-300 ${barColor}`}
                            style={{ width: `${pct}%` }}
                          />
                        </div>
                        <div className="flex items-center justify-between text-[11px] text-slate-400">
                          <span>
                            Milestones:{" "}
                            <strong className="font-mono text-slate-200">
                              {agent.completed_milestones}
                            </strong>
                          </span>
                          <span className="font-mono">{pct.toFixed(1)}%</span>
                        </div>
                      </div>

                      {/* Alert banner when tripped or killed */}
                      {(isTripped || agent.last_reason) && agent.last_reason && (
                        <div
                          className={`rounded-lg border px-3 py-2 text-xs leading-relaxed ${
                            isKilled
                              ? "border-rose-500/35 bg-rose-950/50 text-rose-200"
                              : agent.state === "HALF-OPEN"
                              ? "border-sky-500/35 bg-sky-950/50 text-sky-200"
                              : "border-amber-500/35 bg-amber-950/50 text-amber-200"
                          }`}
                        >
                          <div className="font-semibold uppercase tracking-wide text-[10px] opacity-80 mb-0.5">
                            Breaker Telemetry
                          </div>
                          <p className="font-mono break-words">
                            {agent.last_reason}
                          </p>
                        </div>
                      )}
                    </div>

                    {/* Emergency Kill Switch */}
                    <div className="mt-5 pt-4 border-t border-slate-800/80">
                      <button
                        type="button"
                        disabled={isKilled || Boolean(killingIds[agent.agent_id])}
                        onClick={() => void handleKillAgent(agent.agent_id)}
                        className={`w-full flex items-center justify-center gap-2 rounded-lg px-4 py-2.5 text-xs font-bold uppercase tracking-wider transition-all ${
                          isKilled
                            ? "cursor-not-allowed bg-slate-800/70 text-slate-500 border border-slate-800"
                            : "bg-rose-600 text-white hover:bg-rose-500 active:bg-rose-700 shadow-lg shadow-rose-950/50 border border-rose-500"
                        }`}
                      >
                        <svg
                          className="h-4 w-4"
                          viewBox="0 0 24 24"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="2.2"
                          strokeLinecap="round"
                          strokeLinejoin="round"
                        >
                          <circle cx="12" cy="12" r="10" />
                          <path d="m15 9-6 6" />
                          <path d="m9 9 6 6" />
                        </svg>
                        {isKilled
                          ? "AGENT TERMINATED (KILLED)"
                          : killingIds[agent.agent_id]
                          ? "TERMINATING..."
                          : "EMERGENCY KILL SWITCH"}
                      </button>
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </section>

        {/* Section 2: Tamper-Evident Audit Ledger Stream */}
        <section className="rounded-xl border border-slate-800 bg-slate-900/70 overflow-hidden">
          <div className="border-b border-slate-800 px-5 py-3.5 flex flex-wrap items-center justify-between gap-2 bg-slate-900">
            <div>
              <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-200">
                Tamper-Evident Audit Ledger Stream
              </h2>
              <p className="text-xs text-slate-400">
                Real-time SHA-256 hash-chained events streamed via{" "}
                <span className="font-mono text-slate-300">/v1/events</span>
              </p>
            </div>
            <span className="rounded-md bg-slate-800 px-2.5 py-1 font-mono text-xs text-slate-300 border border-slate-700">
              {ledgerEvents.length} events buffered
            </span>
          </div>

          <div
            ref={ledgerScrollRef}
            className="max-h-[420px] overflow-y-auto divide-y divide-slate-800/70 font-mono text-xs"
          >
            {ledgerEvents.length === 0 ? (
              <div className="p-8 text-center text-slate-500">
                Waiting for live ledger events from SSE stream...
              </div>
            ) : (
              ledgerEvents.map((ev) => (
                <div
                  key={ev.id}
                  className="px-5 py-3 hover:bg-slate-800/40 transition-colors flex flex-col gap-1.5 sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="flex flex-wrap items-center gap-2.5 min-w-0">
                    <span className="text-slate-500 shrink-0">
                      #{ev.id} {ev.timestamp}
                    </span>
                    <span className="font-semibold text-slate-100 shrink-0">
                      {ev.agent_id}
                    </span>
                    <span
                      className={`rounded px-2 py-0.5 text-[11px] font-bold shrink-0 ${getEventBadgeClass(
                        ev.event_type
                      )}`}
                    >
                      {ev.event_type}
                    </span>
                    <span className="truncate text-slate-300 max-w-xl">
                      {formatPayloadSummary(ev)}
                    </span>
                  </div>

                  <span
                    title={`entry_hash: ${ev.entry_hash}\nprev_hash: ${ev.prev_hash}`}
                    className="inline-flex shrink-0 items-center gap-1 rounded-full border border-slate-700 bg-slate-950 px-2.5 py-0.5 text-[11px] text-emerald-400"
                  >
                    <span className="text-slate-500">sha256:</span>
                    {shortHash(ev.entry_hash)}
                  </span>
                </div>
              ))
            )}
          </div>
        </section>
      </main>
    </div>
  );
}
