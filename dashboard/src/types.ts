export type BreakerState = "CLOSED" | "OPEN" | "HALF-OPEN" | "KILLED";

export interface AgentStatus {
  agent_id: string;
  role: string;
  state: BreakerState;
  budget_usd: number;
  cumulative_spend_usd: number;
  completed_milestones: number;
  last_reason: string | null;
}

export interface LedgerEvent {
  id: number;
  timestamp: string;
  agent_id: string;
  event_type: string;
  payload: Record<string, unknown>;
  prev_hash: string;
  entry_hash: string;
}

export type SSEMessage =
  | {
      type: "agent_update";
      data: AgentStatus;
    }
  | {
      type: "ledger_event";
      data: LedgerEvent;
    };
