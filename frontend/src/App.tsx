import { FormEvent, useEffect, useMemo, useRef, useState } from 'react';
import { PlatformLogo } from './PlatformLogo';
import type {
  ApprovalRecord,
  ChatMessage,
  FrameworkName,
  HealthInfo,
  PlatformAccount,
  PlatformKey,
  ResultRecord,
  RunRecord,
  RunStepRecord,
} from './types';

function formatStepTarget(step: RunStepRecord): string {
  const detail = step.detail ?? {};
  const args = step.args ?? {};
  if (step.outcome === 'error') {
    return String(detail.error ?? 'Error');
  }
  if (step.tool === 'goto') return String(args.url ?? step.ref_or_url ?? '');
  if (step.tool === 'observe') {
    const count = detail.element_count;
    return typeof count === 'number' ? `${count} pruned elements` : 'accessibility tree';
  }
  if (step.tool === 'click') {
    return `${detail.role ?? ''} "${detail.name ?? step.ref_or_url ?? ''}"`.trim();
  }
  if (step.tool === 'type') {
    const len = typeof args.length === 'number' ? args.length : String(args.text ?? '').length;
    return `${step.ref_or_url ?? ''} (${len} chars)`;
  }
  if (step.tool === 'request_removal') {
    const count = Array.isArray(args.targets) ? args.targets.length : 0;
    return `${count} target(s) -> ${step.outcome}`;
  }
  return step.ref_or_url ?? JSON.stringify(args);
}

function statusBadgeClass(status: string): string {
  if (status === 'completed' || status === 'connected' || status === 'supabase' || status === 'approved' || status === 'removed') {
    return 'badge ok';
  }
  if (
    status === 'failed' ||
    status === 'error' ||
    status === 'budget_exhausted' ||
    status === 'timeout' ||
    status === 'rejected' ||
    status === 'expired' ||
    status === 'needs_reconnect' ||
    status === 'still_visible'
  ) {
    return 'badge err';
  }
  if (status === 'running' || status === 'pending') return 'badge active';
  if (status === 'unverified' || status === 'not_connected' || status === 'stopped') return 'badge neutral';
  return 'badge warn';
}

function formatStatusLabel(status: string): string {
  return status.replace(/_/g, ' ');
}

function formatElapsed(startedAt: string, finishedAt: string | null, nowMs: number): string {
  const start = Date.parse(startedAt);
  const end = finishedAt ? Date.parse(finishedAt) : nowMs;
  if (!Number.isFinite(start)) return '00:00';
  const secs = Math.max(0, Math.floor((end - start) / 1000));
  const m = String(Math.floor(secs / 60)).padStart(2, '0');
  const s = String(secs % 60).padStart(2, '0');
  return `${m}:${s}`;
}

function formatMessageTime(ts: string): string {
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
}

function SeenCheckIcon() {
  return (
    <svg
      className="msg-check"
      viewBox="0 0 18 18"
      width="14"
      height="14"
      aria-hidden="true"
    >
      <circle cx="9" cy="9" r="7.5" fill="rgba(255,255,255,0.22)" />
      <path
        d="M5.6 9.3l2.1 2.1 4.7-4.8"
        fill="none"
        stroke="#ffffff"
        strokeWidth="1.65"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

type TimelineItem =
  | { kind: 'message'; ts: string; seq: number; data: ChatMessage }
  | { kind: 'step'; ts: string; seq: number; data: RunStepRecord }
  | { kind: 'approval'; ts: string; seq: number; data: ApprovalRecord }
  | { kind: 'result'; ts: string; seq: number; data: ResultRecord };

interface ConnectModalState {
  platform: PlatformAccount;
  tab: 'extension' | 'paste';
  code: string | null;
  codeExpiresAt: string | null;
  pasteJson: string;
  busy: boolean;
  error: string | null;
}

const DEFAULT_PLATFORM_ACCOUNTS: PlatformAccount[] = [
  {
    id: null,
    platform: 'x',
    display_name: 'X',
    handle: null,
    expiry: null,
    status: 'not_connected',
    daily_action_count: 0,
    daily_action_limit: 30,
    required_cookies: ['auth_token', 'ct0', 'twid'],
    domain_allowlist: ['.x.com', 'x.com', '.twitter.com', 'twitter.com'],
    last_error: null,
  },
  {
    id: null,
    platform: 'instagram',
    display_name: 'Instagram',
    handle: null,
    expiry: null,
    status: 'not_connected',
    daily_action_count: 0,
    daily_action_limit: 30,
    required_cookies: ['sessionid', 'csrftoken', 'ds_user_id'],
    domain_allowlist: ['.instagram.com', 'instagram.com'],
    last_error: null,
  },
  {
    id: null,
    platform: 'facebook',
    display_name: 'Facebook',
    handle: null,
    expiry: null,
    status: 'not_connected',
    daily_action_count: 0,
    daily_action_limit: 30,
    required_cookies: ['c_user', 'xs', 'datr'],
    domain_allowlist: ['.facebook.com', 'facebook.com'],
    last_error: null,
  },
  {
    id: null,
    platform: 'reddit',
    display_name: 'Reddit',
    handle: null,
    expiry: null,
    status: 'not_connected',
    daily_action_count: 0,
    daily_action_limit: 30,
    required_cookies: ['reddit_session'],
    domain_allowlist: ['.reddit.com', 'reddit.com'],
    last_error: null,
  },
];

export function App() {
  const [health, setHealth] = useState<HealthInfo | null>(null);
  const [accounts, setAccounts] = useState<PlatformAccount[]>(DEFAULT_PLATFORM_ACCOUNTS);
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [selectedFramework, setSelectedFramework] = useState<FrameworkName>('adk');
  const [activeRun, setActiveRun] = useState<RunRecord | null>(null);
  const [steps, setSteps] = useState<RunStepRecord[]>([]);
  const [approvals, setApprovals] = useState<ApprovalRecord[]>([]);
  const [results, setResults] = useState<ResultRecord[]>([]);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [expandedSteps, setExpandedSteps] = useState<Record<string, boolean>>({});
  const [decidingId, setDecidingId] = useState<string | null>(null);
  const [objective, setObjective] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [uiError, setUiError] = useState<string | null>(null);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  const [connectModal, setConnectModal] = useState<ConnectModalState | null>(null);
  const [confirmDisconnect, setConfirmDisconnect] = useState<PlatformKey | null>(null);
  const runTokensRef = useRef<Record<string, string>>({});

  const eventSourceRef = useRef<EventSource | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const selectReqIdRef = useRef(0);

  const isFrameworkLocked = activeRun !== null;
  const isRunLive =
    activeRun !== null &&
    (activeRun.status === 'pending' ||
      activeRun.status === 'running' ||
      activeRun.status === 'awaiting_approval');

  const pendingApproval = useMemo(
    () => approvals.find((a) => a.decision === null) ?? null,
    [approvals]
  );

  const timeline = useMemo<TimelineItem[]>(() => {
    const items: TimelineItem[] = [];
    messages.forEach((m, i) => items.push({ kind: 'message', ts: m.timestamp, seq: i, data: m }));
    steps.forEach((s, i) => items.push({ kind: 'step', ts: s.created_at, seq: 1000 + i, data: s }));
    approvals.forEach((a, i) => items.push({ kind: 'approval', ts: a.minted_at, seq: 2000 + i, data: a }));
    results.forEach((r, i) => items.push({ kind: 'result', ts: r.verified_at, seq: 3000 + i, data: r }));
    return items.sort((a, b) => {
      const dt = Date.parse(a.ts) - Date.parse(b.ts);
      if (Number.isFinite(dt) && dt !== 0) return dt;
      return a.seq - b.seq;
    });
  }, [messages, steps, approvals, results]);

  async function refreshSidebar() {
    try {
      const [hRes, aRes, rRes] = await Promise.all([
        fetch('/api/health'),
        fetch('/api/accounts'),
        fetch('/api/runs'),
      ]);
      if (hRes.ok) setHealth(await hRes.json());
      if (aRes.ok) {
        const data = await aRes.json();
        setAccounts(
          Array.isArray(data.accounts) && data.accounts.length > 0
            ? data.accounts
            : DEFAULT_PLATFORM_ACCOUNTS
        );
      } else {
        const bodyText = await aRes.text().catch(() => '');
        const firstLine = (bodyText.split(/\r?\n/).find((l) => l.trim()) ?? aRes.statusText).trim();
        setAccounts(DEFAULT_PLATFORM_ACCOUNTS);
        setUiError(`Failed to load accounts (${aRes.status}): ${firstLine}`);
      }
      if (rRes.ok) {
        const data = await rRes.json();
        setRuns(data.runs ?? []);
      }
    } catch (err) {
      setUiError(`Failed to reach backend API: ${String(err)}`);
    }
  }

  useEffect(() => {
    void refreshSidebar();
    return () => {
      eventSourceRef.current?.close();
    };
  }, []);

  // Tick elapsed clock while a run is active.
  useEffect(() => {
    if (!isRunLive) return;
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [isRunLive]);

  // Keyboard shortcuts: Escape closes modal/confirm; R rejects pending approval card.
  // Item 7: Approve is explicit click only — A and Enter never approve.
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        if (connectModal) setConnectModal(null);
        if (confirmDisconnect) setConfirmDisconnect(null);
        return;
      }
      const tag = (e.target as HTMLElement | null)?.tagName?.toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
      if (pendingApproval && decidingId === null) {
        if (e.key.toLowerCase() === 'r') {
          e.preventDefault();
          void handleApprovalDecision(pendingApproval.id, 'rejected');
        }
      }
    }
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  });

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [timeline.length]);

  function upsertApproval(approval: ApprovalRecord) {
    setApprovals((prev) => {
      const idx = prev.findIndex((a) => a.id === approval.id);
      if (idx === -1) return [...prev, approval];
      const copy = [...prev];
      copy[idx] = approval;
      return copy;
    });
  }

  function openEventStream(runId: string) {
    eventSourceRef.current?.close();
    const es = new EventSource(`/api/runs/${runId}/events`);
    eventSourceRef.current = es;

    es.addEventListener('run_status', (ev) => {
      const run: RunRecord = JSON.parse((ev as MessageEvent).data);
      setActiveRun(run);
      setSelectedFramework(run.framework);
      setRuns((prev) => {
        const idx = prev.findIndex((r) => r.id === run.id);
        if (idx === -1) return [run, ...prev];
        const copy = [...prev];
        copy[idx] = run;
        return copy;
      });
    });

    es.addEventListener('message', (ev) => {
      const msg: ChatMessage = JSON.parse((ev as MessageEvent).data);
      setMessages((prev) => {
        if (prev.some((m) => m.timestamp === msg.timestamp && m.role === msg.role && m.text === msg.text)) {
          return prev;
        }
        return [...prev, msg];
      });
    });

    es.addEventListener('step', (ev) => {
      const step: RunStepRecord = JSON.parse((ev as MessageEvent).data);
      setSteps((prev) => {
        if (prev.some((s) => s.id === step.id)) return prev;
        return [...prev, step].sort((a, b) => a.step_index - b.step_index);
      });
    });

    es.addEventListener('approval_requested', (ev) => {
      upsertApproval(JSON.parse((ev as MessageEvent).data));
    });

    es.addEventListener('approval_decided', (ev) => {
      upsertApproval(JSON.parse((ev as MessageEvent).data));
    });

    es.addEventListener('result', (ev) => {
      const resRec: ResultRecord = JSON.parse((ev as MessageEvent).data);
      setResults((prev) => (prev.some((r) => r.id === resRec.id) ? prev : [...prev, resRec]));
    });

    es.addEventListener('done', () => {
      es.close();
      eventSourceRef.current = null;
      void refreshSidebar();
    });

    es.onerror = () => {
      if (es.readyState === EventSource.CLOSED) return;
      setUiError('Live SSE connection interrupted; retrying…');
    };
  }

  async function selectRun(runId: string) {
    const reqId = ++selectReqIdRef.current;
    setUiError(null);
    eventSourceRef.current?.close();
    eventSourceRef.current = null;
    setSteps([]);
    setApprovals([]);
    setResults([]);
    setMessages([]);
    setExpandedSteps({});
    try {
      const res = await fetch(`/api/runs/${encodeURIComponent(runId)}`);
      if (reqId !== selectReqIdRef.current) return;
      if (!res.ok) {
        const bodyText = await res.text().catch(() => '');
        const firstLine = (bodyText.split(/\r?\n/).find((l) => l.trim()) ?? res.statusText).trim();
        setUiError(`Failed to load run ${runId} (${res.status}): ${firstLine}`);
        return;
      }
      const data = await res.json();
      if (reqId !== selectReqIdRef.current) return;
      setActiveRun(data.run);
      setSelectedFramework(data.run.framework);
      setMessages(Array.isArray(data.messages) ? data.messages : []);
      setSteps(Array.isArray(data.steps) ? data.steps : []);
      setApprovals(Array.isArray(data.approvals) ? data.approvals : []);
      setResults(Array.isArray(data.results) ? data.results : []);
      if (
        data.run.status === 'pending' ||
        data.run.status === 'running' ||
        data.run.status === 'awaiting_approval'
      ) {
        openEventStream(runId);
      }
    } catch (err) {
      if (reqId !== selectReqIdRef.current) return;
      setUiError(`Failed to load run ${runId}: ${String(err)}`);
    }
  }

  async function handleStopRun() {
    if (!activeRun) return;
    setUiError(null);
    const res = await fetch(`/api/runs/${activeRun.id}/stop`, { method: 'POST' });
    if (!res.ok) {
      const errBody = await res.json().catch(() => ({ detail: res.statusText }));
      setUiError(errBody.detail ?? `Failed to stop run (${res.status})`);
    }
  }

  async function handleApprovalDecision(approvalId: string, decision: 'approved' | 'rejected') {
    setDecidingId(approvalId);
    setUiError(null);
    try {
      const headers: Record<string, string> = { 'Content-Type': 'application/json' };
      const token = activeRun ? runTokensRef.current[activeRun.id] : undefined;
      if (token) headers['X-Run-Approval-Token'] = token;
      const res = await fetch(`/api/approvals/${approvalId}/decision`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ decision }),
      });
      if (!res.ok) {
        const errBody = await res.json().catch(() => ({ detail: res.statusText }));
        setUiError(errBody.detail ?? `Approval decision failed (${res.status})`);
        return;
      }
      const body = await res.json();
      upsertApproval(body.approval);
    } catch (err) {
      setUiError(`Network error submitting decision: ${String(err)}`);
    } finally {
      setDecidingId(null);
    }
  }

  function startNewSession() {
    eventSourceRef.current?.close();
    eventSourceRef.current = null;
    setActiveRun(null);
    setSteps([]);
    setApprovals([]);
    setResults([]);
    setMessages([]);
    setExpandedSteps({});
    setUiError(null);
  }

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    const trimmed = objective.trim();
    if (!trimmed || submitting || pendingApproval) return;
    setSubmitting(true);
    setUiError(null);

    const continuing = Boolean(activeRun && !isRunLive);
    if (!continuing) {
      setSteps([]);
      setApprovals([]);
      setResults([]);
      setMessages([]);
      setExpandedSteps({});
    }

    try {
      const res = continuing
        ? await fetch(`/api/runs/${activeRun!.id}/continue`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ message: trimmed }),
          })
        : await fetch('/api/runs', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              objective: trimmed,
              framework: selectedFramework,
            }),
          });
      if (!res.ok) {
        const errBody = await res.json().catch(() => ({ detail: res.statusText }));
        setUiError(errBody.detail ?? `Run refused to start (${res.status})`);
        return;
      }
      const run: RunRecord & { approval_token?: string } = await res.json();
      if (run.approval_token) {
        runTokensRef.current[run.id] = run.approval_token;
      }
      setActiveRun(run);
      setNowMs(Date.now());
      setObjective('');
      openEventStream(run.id);
    } catch (err) {
      setUiError(`Network error starting run: ${String(err)}`);
    } finally {
      setSubmitting(false);
    }
  }

  async function openConnectModal(platform: PlatformAccount, tab: 'extension' | 'paste' = 'extension') {
    setConnectModal({
      platform,
      tab,
      code: null,
      codeExpiresAt: null,
      pasteJson: '',
      busy: tab === 'extension',
      error: null,
    });
    if (tab === 'extension') {
      await requestExtensionCode(platform.platform);
    }
  }

  async function requestExtensionCode(platform: PlatformKey) {
    try {
      const res = await fetch(`/api/accounts/${platform}/extension-code`, { method: 'POST' });
      const body = await res.json();
      if (!res.ok) {
        setConnectModal((prev) =>
          prev && prev.platform.platform === platform
            ? { ...prev, busy: false, error: body.detail ?? 'Failed to mint pairing code.' }
            : prev
        );
        return;
      }
      setConnectModal((prev) =>
        prev && prev.platform.platform === platform
          ? { ...prev, busy: false, code: body.code, codeExpiresAt: body.expires_at, error: null }
          : prev
      );
    } catch (err) {
      setConnectModal((prev) =>
        prev && prev.platform.platform === platform
          ? { ...prev, busy: false, error: String(err) }
          : prev
      );
    }
  }

  async function submitPasteConnect() {
    if (!connectModal) return;
    setConnectModal({ ...connectModal, busy: true, error: null });
    try {
      const res = await fetch(`/api/accounts/${connectModal.platform.platform}/connect/paste`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ storage_state: connectModal.pasteJson }),
      });
      const body = await res.json().catch(() => ({ detail: res.statusText }));
      if (!res.ok) {
        setConnectModal((prev) => (prev ? { ...prev, busy: false, error: body.detail ?? 'Validation failed.' } : null));
        return;
      }
      setConnectModal(null);
      await refreshSidebar();
    } catch (err) {
      setConnectModal((prev) => (prev ? { ...prev, busy: false, error: String(err) } : null));
    }
  }

  async function handleDisconnect(platform: PlatformKey) {
    setConfirmDisconnect(null);
    const res = await fetch(`/api/accounts/${platform}`, { method: 'DELETE' });
    if (!res.ok) {
      const body = await res.json().catch(() => ({ detail: res.statusText }));
      setUiError(body.detail ?? `Disconnect failed (${res.status})`);
    }
    await refreshSidebar();
  }

  const displayedFramework = activeRun ? activeRun.framework : selectedFramework;

  return (
    <div className="app-shell">
      {/* TOP: Run Header */}
      <header className="run-header">
        <div className="header-left">
          <h1>Terminator v2</h1>
          {health && (
            <span className={statusBadgeClass(health.storage_backend)}>
              store: {health.storage_backend}
            </span>
          )}
          {activeRun && (
            <>
              <span className={statusBadgeClass(activeRun.status)}>
                {formatStatusLabel(activeRun.status)}
              </span>
              <span className="header-objective" title={activeRun.objective}>
                {activeRun.objective}
              </span>
            </>
          )}
        </div>

        {activeRun && (
          <div className="header-metrics">
            <span>{formatElapsed(activeRun.started_at, activeRun.finished_at, nowMs)}</span>
            <span>steps {steps.length}</span>
          </div>
        )}

        <div className="header-controls">
          <div className="framework-switch" role="group" aria-label="Agent framework">
            {(['fake', 'adk', 'agent_framework'] as FrameworkName[]).map((fw) => {
              const label =
                fw === 'fake' ? 'Fake' : fw === 'adk' ? 'ADK' : 'Agent Framework';
              return (
                <button
                  key={fw}
                  type="button"
                  className={displayedFramework === fw ? 'selected' : ''}
                  disabled={isFrameworkLocked}
                  title={
                    isFrameworkLocked
                      ? `Locked to ${activeRun?.framework} for this run`
                      : `Select ${label}`
                  }
                  onClick={() => setSelectedFramework(fw)}
                >
                  {label}
                </button>
              );
            })}
          </div>
          {isRunLive && (
            <button type="button" className="btn-stop" onClick={() => void handleStopRun()}>
              Stop
            </button>
          )}
          {activeRun && !isRunLive && (
            <button type="button" className="btn-connect btn-new-run" onClick={startNewSession}>
              New run
            </button>
          )}
        </div>
      </header>

      <div className="workspace">
        {/* LEFT: Sessions (always visible) + Run History comparison log */}
        <aside className="sessions-panel">
          <section className="panel-section">
            <h3>Sessions</h3>
            {accounts.map((acc) => {
              const isConnected = acc.status === 'connected' || acc.status === 'expiring_soon';
              const isConfirming = confirmDisconnect === acc.platform;
              return (
                <div key={acc.platform} className="session-card">
                  <div className="session-top">
                    <span className="platform-label">
                      <PlatformLogo platform={acc.platform} size={20} />
                      <strong>{acc.display_name}</strong>
                    </span>
                    <span className={statusBadgeClass(acc.status)}>
                      {formatStatusLabel(acc.status)}
                    </span>
                  </div>
                  <div className="session-meta">
                    <div>Handle: {acc.handle ?? 'handle unknown'}</div>
                    <div>
                      Expiry:{' '}
                      {acc.expiry ? new Date(acc.expiry).toLocaleDateString() : '—'}
                    </div>
                    <div>Actions today: {acc.daily_action_count} / {acc.daily_action_limit}</div>
                    {acc.last_error && (
                      <div style={{ color: '#fca5a5', marginTop: 3 }}>{acc.last_error}</div>
                    )}
                  </div>
                  <div className="session-actions">
                    <button
                      type="button"
                      className="btn-connect"
                      onClick={() => void openConnectModal(acc, 'extension')}
                    >
                      {isConnected ? 'Reconnect' : 'Connect'}
                    </button>
                    {acc.id && !isConfirming && (
                      <button
                        type="button"
                        className="btn-danger-outline"
                        onClick={() => setConfirmDisconnect(acc.platform)}
                      >
                        Disconnect
                      </button>
                    )}
                    {isConfirming && (
                      <>
                        <button
                          type="button"
                          className="btn-danger-outline"
                          onClick={() => void handleDisconnect(acc.platform)}
                        >
                          Confirm disconnect
                        </button>
                        <button
                          type="button"
                          className="btn-connect"
                          onClick={() => setConfirmDisconnect(null)}
                        >
                          Cancel
                        </button>
                      </>
                    )}
                  </div>
                </div>
              );
            })}
          </section>

          <section className="panel-section">
            <h3>Run History</h3>
            {runs.length === 0 ? (
              <p className="muted">No past runs yet.</p>
            ) : (
              runs.map((r) => (
                <button
                  key={r.id}
                  type="button"
                  className={`run-history-row ${activeRun?.id === r.id ? 'selected' : ''}`}
                  onClick={() => void selectRun(r.id)}
                >
                  <div className="run-history-title">{r.objective}</div>
                  <div className="run-history-meta">
                    <span className="badge neutral">
                      {r.framework === 'agent_framework' ? 'AF' : r.framework.toUpperCase()}
                    </span>
                    <span>{formatStatusLabel(r.status)}</span>
                  </div>
                </button>
              ))
            )}
          </section>
        </aside>

        {/* CENTRE: Conversation */}
        <main className={`conversation-col ${!activeRun && timeline.length === 0 ? 'is-empty' : ''}`}>
          <div className="stream-scroll">
            {uiError && (
              <div className="msg-card error" role="alert">
                <div className="msg-meta">Error</div>
                {uiError}
              </div>
            )}

            {health?.storage_backend === 'memory' && (
              <div className="msg-card" role="status">
                <div className="msg-meta">Persistence Notice</div>
                Running on the in-memory store because SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY are not set.
              </div>
            )}

            {!activeRun && timeline.length === 0 && (
              <div className="empty-state">
                <h2>What should I clean up?</h2>
              </div>
            )}

            {timeline.map((item, i) => {
              if (item.kind === 'message') {
                const msg = item.data;
                if (msg.role === 'error') {
                  return (
                    <div key={`msg-${msg.timestamp}-${i}`} className="msg-card error" role="alert">
                      <div className="msg-meta">Error</div>
                      {msg.text}
                    </div>
                  );
                }
                const prev = timeline[i - 1];
                const next = timeline[i + 1];
                const samePrev = prev?.kind === 'message' && prev.data.role === msg.role;
                const sameNext = next?.kind === 'message' && next.data.role === msg.role;
                const isUser = msg.role === 'user';
                const classes = [
                  'chat-bubble',
                  isUser ? 'user' : 'assistant',
                  samePrev ? 'group-prev' : '',
                  sameNext ? 'group-next' : '',
                ]
                  .filter(Boolean)
                  .join(' ');
                const timeLabel = formatMessageTime(msg.timestamp);
                return (
                  <div key={`msg-${msg.timestamp}-${i}`} className={classes}>
                    <span className="chat-text">{msg.text}</span>
                    {!sameNext && (
                      <span className="chat-meta">
                        {timeLabel && <span>{timeLabel}</span>}
                        {isUser && <SeenCheckIcon />}
                      </span>
                    )}
                  </div>
                );
              }

              if (item.kind === 'step') {
                const step = item.data;
                const isOpen = Boolean(expandedSteps[step.id]);
                return (
                  <div
                    key={`step-${step.id}`}
                    className={`step-line ${step.outcome === 'error' ? 'outcome-error' : ''}`}
                  >
                    <button
                      type="button"
                      className="step-summary"
                      onClick={() =>
                        setExpandedSteps((prev) => ({ ...prev, [step.id]: !prev[step.id] }))
                      }
                    >
                      <span className="step-idx">{step.step_index}.</span>
                      <span className="step-tool">{step.tool}</span>
                      <span className="step-target">{formatStepTarget(step)}</span>
                      <span className="step-latency">{step.latency_ms}ms</span>
                      <span className={step.outcome === 'error' ? 'step-outcome-error' : 'step-outcome-ok'}>
                        {formatStatusLabel(step.outcome)}
                      </span>
                    </button>
                    {isOpen && (
                      <pre className="step-detail">
                        {JSON.stringify(
                          {
                            tool: step.tool,
                            args: step.args,
                            ref_or_url: step.ref_or_url,
                            latency_ms: step.latency_ms,
                            outcome: step.outcome,
                            detail: step.detail,
                          },
                          null,
                          2
                        )}
                      </pre>
                    )}
                  </div>
                );
              }

              if (item.kind === 'result') {
                const resRec = item.data;
                return (
                  <div key={`res-${resRec.id}`} className="result-card">
                    <div className="result-top">
                      <span className="platform-label">
                        <PlatformLogo platform={resRec.platform} size={16} />
                        <strong>{resRec.platform}</strong>
                      </span>
                      <span className={statusBadgeClass(resRec.verdict)}>
                        {formatStatusLabel(resRec.verdict)}
                      </span>
                    </div>
                    <div className="approval-target-url">{resRec.target_url}</div>
                    {resRec.evidence && <div className="muted" style={{ marginTop: 4 }}>{resRec.evidence}</div>}
                  </div>
                );
              }

              const approval = item.data;
              const decided = approval.decision !== null;
              const cardClass = decided
                ? `approval-card decided-${approval.decision}`
                : 'approval-card';
              return (
                <div key={`appr-${approval.id}`} className={cardClass} role="region" aria-label="Approval gate">
                  <div className="approval-header">
                    <strong>
                      Approval Required — {approval.action} ({approval.targets.length} item
                      {approval.targets.length === 1 ? '' : 's'})
                    </strong>
                    <span className={statusBadgeClass(approval.decision ?? 'awaiting_approval')}>
                      {formatStatusLabel(approval.decision ?? 'pending approval')}
                    </span>
                  </div>
                  <div className="approval-targets">
                    {approval.targets.map((t, idx) => (
                      <div key={`${approval.id}-${idx}`} className="approval-target-item">
                        <div className="approval-target-top">
                          <span className="platform-label">
                            <PlatformLogo platform={t.platform} size={16} />
                            <strong>{t.platform}</strong>
                          </span>
                          <a className="approval-target-url" href={t.url} target="_blank" rel="noreferrer">
                            {t.url}
                          </a>
                        </div>
                        <div>{t.description}</div>
                      </div>
                    ))}
                  </div>
                  <div className="approval-actions">
                    <button
                      type="button"
                      className="btn-approve"
                      disabled={decided || decidingId === approval.id}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar') {
                          e.preventDefault();
                          e.stopPropagation();
                        }
                      }}
                      onKeyUp={(e) => {
                        if (e.key === ' ' || e.key === 'Spacebar') {
                          e.preventDefault();
                          e.stopPropagation();
                        }
                      }}
                      onClick={(e) => {
                        // Pass 2 #3: Approve requires a real pointer click (detail >= 1);
                        // keyboard activations always emit detail === 0.
                        if (e.detail === 0) {
                          e.preventDefault();
                          return;
                        }
                        void handleApprovalDecision(approval.id, 'approved');
                      }}
                    >
                      Approve
                    </button>
                    <button
                      type="button"
                      className="btn-reject"
                      disabled={decided || decidingId === approval.id}
                      onClick={() => void handleApprovalDecision(approval.id, 'rejected')}
                    >
                      Reject<kbd>R</kbd>
                    </button>
                    <span className="muted">
                      {decided
                        ? `Decision recorded (${approval.decision})`
                        : `Single-use • expires ${new Date(approval.expires_at).toLocaleTimeString()}`}
                    </span>
                  </div>
                </div>
              );
            })}

            {activeRun?.error_message &&
              !messages.some(
                (m) => m.role === 'error' && m.text.includes(activeRun.error_message ?? '')
              ) && (
                <div className="msg-card error" role="alert">
                  <div className="msg-meta">Run Status Detail</div>
                  {activeRun.error_message}
                </div>
              )}
            <div ref={bottomRef} />
          </div>

          <form className="composer" onSubmit={handleSubmit}>
            <input
              type="text"
              value={objective}
              onChange={(e) => setObjective(e.target.value)}
              placeholder={
                pendingApproval
                  ? 'Answer the approval card above before continuing (click Approve, or press R to Reject)'
                  : activeRun && !isRunLive
                  ? 'Continue this run (e.g. yes delete those replies) — or click New run'
                  : 'e.g. Clean up my replies on X from 2019'
              }
              aria-label="Objective"
              disabled={submitting || Boolean(pendingApproval)}
            />
            <button type="submit" disabled={submitting || !objective.trim() || Boolean(pendingApproval)}>
              {submitting ? 'Starting…' : 'Run'}
            </button>
          </form>
        </main>
      </div>

      {/* Connect Modal (Extension + Paste tabs) */}
      {connectModal && (
        <div
          className="modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={`Connect ${connectModal.platform.display_name}`}
          onClick={(e) => {
            if (e.target === e.currentTarget) setConnectModal(null);
          }}
        >
          <div className="modal">
            <div className="modal-header">
              <h2 className="platform-label">
                <PlatformLogo platform={connectModal.platform.platform} size={22} />
                Connect {connectModal.platform.display_name}
              </h2>
              <button type="button" className="btn-ghost" onClick={() => setConnectModal(null)}>
                Close<kbd>Esc</kbd>
              </button>
            </div>

            <div className="modal-tabs" role="tablist">
              <button
                type="button"
                role="tab"
                className={connectModal.tab === 'extension' ? 'active' : ''}
                onClick={() => {
                  setConnectModal({ ...connectModal, tab: 'extension', busy: !connectModal.code, error: null });
                  if (!connectModal.code) {
                    void requestExtensionCode(connectModal.platform.platform);
                  }
                }}
              >
                Extension
              </button>
              <button
                type="button"
                role="tab"
                className={connectModal.tab === 'paste' ? 'active' : ''}
                onClick={() => setConnectModal({ ...connectModal, tab: 'paste', error: null })}
              >
                Paste storageState
              </button>
            </div>

            {connectModal.error && <div className="modal-error">{connectModal.error}</div>}

            {connectModal.tab === 'extension' ? (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                <div className="muted">
                  Open the <strong>Terminator v2 Connector</strong> Chrome extension, select{' '}
                  <strong>{connectModal.platform.display_name}</strong>, and paste this single-use code:
                </div>
                <div className="code-box">{connectModal.code ?? (connectModal.busy ? 'Generating…' : '—')}</div>
                <div className="muted">
                  Required cookies: {connectModal.platform.required_cookies.join(', ')}
                  <br />
                  Allowlist: {connectModal.platform.domain_allowlist.join(', ')}
                  {connectModal.codeExpiresAt && (
                    <>
                      <br />
                      Expires: {new Date(connectModal.codeExpiresAt).toLocaleTimeString()} (5 min, single use)
                    </>
                  )}
                </div>
                <div style={{ display: 'flex', gap: 8 }}>
                  {connectModal.code && (
                    <button
                      type="button"
                      className="btn-connect"
                      onClick={() => void navigator.clipboard.writeText(connectModal.code ?? '')}
                    >
                      Copy code
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn-ghost"
                    onClick={() => {
                      setConnectModal({ ...connectModal, busy: true, code: null, error: null });
                      void requestExtensionCode(connectModal.platform.platform);
                    }}
                  >
                    New code
                  </button>
                  <button
                    type="button"
                    className="btn-ghost"
                    onClick={() => void refreshSidebar().then(() => setConnectModal(null))}
                  >
                    Done
                  </button>
                </div>
              </div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                <div className="muted">
                  Paste Playwright <code>storageState</code> JSON containing required cookies:{' '}
                  {connectModal.platform.required_cookies.join(', ')}.
                </div>
                <textarea
                  value={connectModal.pasteJson}
                  onChange={(e) => setConnectModal({ ...connectModal, pasteJson: e.target.value })}
                  placeholder='{"cookies": [...], "origins": []}'
                />
                <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
                  <button type="button" className="btn-ghost" onClick={() => setConnectModal(null)}>
                    Cancel
                  </button>
                  <button
                    type="button"
                    className="btn-approve"
                    disabled={connectModal.busy || !connectModal.pasteJson.trim()}
                    onClick={() => void submitPasteConnect()}
                  >
                    {connectModal.busy ? 'Validating…' : 'Validate & Connect'}
                  </button>
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
