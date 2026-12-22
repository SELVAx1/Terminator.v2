export type FrameworkName = 'fake' | 'adk' | 'agent_framework';

export type RunStatus =
  | 'pending'
  | 'running'
  | 'awaiting_approval'
  | 'completed'
  | 'failed'
  | 'budget_exhausted'
  | 'timeout';

export interface AccountRecord {
  id: string;
  platform: string;
  label: string;
  expiry: string | null;
  status: 'connected' | 'expired' | 'disconnected' | 'error';
  created_at: string;
  updated_at: string;
}

export interface RunRecord {
  id: string;
  framework: FrameworkName;
  model_version: string;
  objective: string;
  started_at: string;
  finished_at: string | null;
  status: RunStatus;
  totals: Record<string, number>;
  error_message: string | null;
}

export interface RunStepRecord {
  id: string;
  run_id: string;
  step_index: number;
  tool: string;
  args: Record<string, unknown>;
  ref_or_url: string | null;
  latency_ms: number;
  outcome: 'ok' | 'error' | 'pending_approval' | 'rejected' | 'approved';
  detail: Record<string, unknown>;
  tokens_in: number;
  tokens_out: number;
  created_at: string;
}

export interface ApprovalTarget {
  url: string;
  platform: string;
  description: string;
}

export interface ApprovalRecord {
  id: string;
  run_id: string;
  account_id: string | null;
  action: string;
  targets: ApprovalTarget[];
  minted_at: string;
  expires_at: string;
  consumed_at: string | null;
  decision: 'approved' | 'rejected' | 'expired' | null;
}

export interface ChatMessage {
  role: 'user' | 'assistant' | 'error';
  text: string;
  timestamp: string;
}

export interface HealthInfo {
  status: string;
  storage_backend: string;
  frameworks: Record<FrameworkName, { available: boolean; implemented: boolean }>;
  gemini_key_configured: boolean;
}
