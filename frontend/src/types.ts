export type FrameworkName = 'fake' | 'adk' | 'agent_framework';

export type PlatformKey = 'x' | 'instagram' | 'facebook' | 'reddit';

export type RunStatus =
  | 'pending'
  | 'running'
  | 'awaiting_approval'
  | 'completed'
  | 'stopped'
  | 'failed'
  | 'budget_exhausted'
  | 'timeout';

export type AccountStatus =
  | 'connected'
  | 'expiring_soon'
  | 'needs_reconnect'
  | 'not_connected'
  | 'expired'
  | 'disconnected'
  | 'error';

export interface PlatformAccount {
  id: string | null;
  platform: PlatformKey;
  display_name: string;
  handle: string | null;
  expiry: string | null;
  status: AccountStatus;
  daily_action_count: number;
  daily_action_limit: number;
  required_cookies: string[];
  domain_allowlist: string[];
  last_error: string | null;
}

export interface RunRecord {
  id: string;
  framework: FrameworkName;
  model_version: string;
  objective: string;
  account_id: string | null;
  platform: string | null;
  step_budget: number;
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

export interface ResultRecord {
  id: string;
  run_id: string;
  approval_id: string | null;
  target_url: string;
  platform: string;
  verdict: 'removed' | 'still_visible' | 'unverified' | 'rejected' | 'failed';
  evidence: string | null;
  verified_at: string;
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
  encryption_key_configured: boolean;
}
