import { FormEvent, useEffect, useMemo, useRef, useState } from 'react';
import type {
  AccountRecord,
  ApprovalRecord,
  ChatMessage,
  FrameworkName,
  HealthInfo,
  RunRecord,
  RunStepRecord,
} from './types';

function formatStepTarget(step: RunStepRecord): string {
  if (step.outcome === 'error') {
    return String(step.detail.error ?? 'Error');
  }
  if (step.tool === 'goto') {
    return String(step.args.url ?? step.ref_or_url ?? '');
  }
  if (step.tool === 'observe') {
    const count = step.detail.element_count;
    return typeof count === 'number' ? `${count} pruned elements` : 'accessibility tree';
  }
  if (step.tool === 'click') {
    return `${step.detail.role ?? ''} "${step.detail.name ?? step.ref_or_url ?? ''}"`.trim();
  }
  if (step.tool === 'type') {
    return `${step.ref_or_url ?? ''} (${String(step.args.text ?? '').length} chars)`;
  }
  if (step.tool === 'request_removal') {
    const count = Array.isArray(step.args.targets) ? step.args.targets.length : 0;
    return `${count} target(s) -> ${step.outcome}`;
  }
  return step.ref_or_url ?? JSON.stringify(step.args);
}

function statusBadgeClass(status: string): string {
  if (status === 'completed' || status === 'connected' || status === 'supabase' || status === 'approved') return 'badge ok';
  if (status === 'failed' || status === 'error' || status === 'budget_exhausted' || status === 'timeout' || status === 'rejected' || status === 'expired') return 'badge err';
  if (status === 'running' || status === 'pending') return 'badge active';
  return 'badge warn';
}

type TimelineItem =
  | { kind: 'message'; ts: string; seq: number; data: ChatMessage }
  | { kind: 'step'; ts: string; seq: number; data: RunStepRecord }
  | { kind: 'approval'; ts: string; seq: number; data: ApprovalRecord };

export function App() {
  const [health, setHealth] = useState<HealthInfo | null>(null);
  const [accounts, setAccounts] = useState<AccountRecord[]>([]);
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [selectedFramework, setSelectedFramework] = useState<FrameworkName>('fake');
  const [activeRun, setActiveRun] = useState<RunRecord | null>(null);
  const [steps, setSteps] = useState<RunStepRecord[]>([]);
  const [approvals, setApprovals] = useState<ApprovalRecord[]>([]);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [expandedSteps, setExpandedSteps] = useState<Record<string, boolean>>({});
  const [decidingId, setDecidingId] = useState<string | null>(null);
  const [objective, setObjective] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [uiError, setUiError] = useState<string | null>(null);
  const eventSourceRef = useRef<EventSource | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);

  const isFrameworkLocked = activeRun !== null;

  const timeline = useMemo<TimelineItem[]>(() => {
    const items: TimelineItem[] = [];
    messages.forEach((m, i) => items.push({ kind: 'message', ts: m.timestamp, seq: i, data: m }));
    steps.forEach((s, i) => items.push({ kind: 'step', ts: s.created_at, seq: 1000 + i, data: s }));
    approvals.forEach((a, i) => items.push({ kind: 'approval', ts: a.minted_at, seq: 2000 + i, data: a }));
    return items.sort((a, b) => {
      const dt = Date.parse(a.ts) - Date.parse(b.ts);
      if (Number.isFinite(dt) && dt !== 0) return dt;
      return a.seq - b.seq;
    });
  }, [messages, steps, approvals]);

  async function refreshSidebar() {
    try {
      const [hRes, aRes, rRes] = await Promise.all([
        fetch('/api/health'),
        fetch('/api/accounts'),
        fetch('/api/runs'),
      ]);
      if (hRes.ok) {
        const h: HealthInfo = await hRes.json();
        setHealth(h);
      }
      if (aRes.ok) {
        const data = await aRes.json();
        setAccounts(data.accounts ?? []);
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
    setUiError(null);
    eventSourceRef.current?.close();
    setSteps([]);
    setApprovals([]);
    setMessages([]);
    setExpandedSteps({});
    const res = await fetch(`/api/runs/${runId}`);
    if (!res.ok) {
      setUiError(`Failed to load run ${runId}: ${res.status}`);
      return;
    }
    const data = await res.json();
    setActiveRun(data.run);
    setSelectedFramework(data.run.framework);
    setMessages(data.messages ?? []);
    setSteps(data.steps ?? []);
    setApprovals(data.approvals ?? []);
    if (data.run.status === 'pending' || data.run.status === 'running' || data.run.status === 'awaiting_approval') {
      openEventStream(runId);
    }
  }

  async function handleApprovalDecision(approvalId: string, decision: 'approved' | 'rejected') {
    setDecidingId(approvalId);
    setUiError(null);
    try {
      const res = await fetch(`/api/approvals/${approvalId}/decision`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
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
    setMessages([]);
    setExpandedSteps({});
    setUiError(null);
  }

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    const trimmed = objective.trim();
    if (!trimmed || submitting) return;
    setSubmitting(true);
    setUiError(null);
    setSteps([]);
    setApprovals([]);
    setMessages([]);
    setExpandedSteps({});

    try {
      const res = await fetch('/api/runs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          objective: trimmed,
          framework: selectedFramework,
        }),
      });
      if (!res.ok) {
        const errBody = await res.json().catch(() => ({ detail: res.statusText }));
        setUiError(errBody.detail ?? `Run failed to start (${res.status})`);
        return;
      }
      const run: RunRecord = await res.json();
      setActiveRun(run);
      setObjective('');
      openEventStream(run.id);
    } catch (err) {
      setUiError(`Network error starting run: ${String(err)}`);
    } finally {
      setSubmitting(false);
    }
  }

  const displayedFramework = activeRun ? activeRun.framework : selectedFramework;

  return (
    <div className="app-shell">
      <header className="run-header">
        <div className="brand">
          <h1>Terminator v2</h1>
          {health && (
            <span className={statusBadgeClass(health.storage_backend)}>
              store: {health.storage_backend}
            </span>
          )}
          {activeRun && (
            <span className={statusBadgeClass(activeRun.status)}>
              {activeRun.status.replace('_', ' ')}
            </span>
          )}
        </div>

        <div className="header-controls">
          <div className="framework-switch" role="group" aria-label="Agent framework">
            {(['fake', 'adk', 'agent_framework'] as FrameworkName[]).map((fw) => {
              const label =
                fw === 'fake' ? 'Fake (demo)' : fw === 'adk' ? 'ADK' : 'Agent Framework';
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
          {activeRun && (
            <button type="button" className="new-run-btn" onClick={startNewSession}>
              New run
            </button>
          )}
        </div>
      </header>

      <div className="workspace">
        <main className="conversation-col">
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
                Running on the in-memory development store because SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY are not set.
              </div>
            )}

            {!activeRun && timeline.length === 0 && (
              <div className="empty-state">
                <h2>Give the agent an objective.</h2>
                <p>
                  Enter a single sentence below. Every tool call streams live over SSE as it executes.
                  Removal requests always pause at a single-use approval card before anything is acted on.
                </p>
              </div>
            )}

            {timeline.map((item, i) => {
              if (item.kind === 'message') {
                const msg = item.data;
                return (
                  <div
                    key={`msg-${msg.timestamp}-${i}`}
                    className={`msg-card ${msg.role === 'user' ? 'user' : msg.role === 'error' ? 'error' : ''}`}
                  >
                    <div className="msg-meta">{msg.role}</div>
                    {msg.text}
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
                        {step.outcome}
                      </span>
                    </button>
                    {isOpen && (
                      <pre className="step-detail">
                        {typeof step.detail.formatted === 'string'
                          ? step.detail.formatted
                          : JSON.stringify({ args: step.args, detail: step.detail }, null, 2)}
                      </pre>
                    )}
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
                    <strong>Approval Required — {approval.action} ({approval.targets.length} item{approval.targets.length === 1 ? '' : 's'})</strong>
                    <span className={statusBadgeClass(approval.decision ?? 'awaiting_approval')}>
                      {approval.decision ?? 'pending approval'}
                    </span>
                  </div>
                  <div className="approval-targets">
                    {approval.targets.map((t, idx) => (
                      <div key={`${approval.id}-${idx}`} className="approval-target-item">
                        <div className="approval-target-top">
                          <strong>{t.platform}</strong>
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
                      onClick={() => void handleApprovalDecision(approval.id, 'approved')}
                    >
                      Approve
                    </button>
                    <button
                      type="button"
                      className="btn-reject"
                      disabled={decided || decidingId === approval.id}
                      onClick={() => void handleApprovalDecision(approval.id, 'rejected')}
                    >
                      Reject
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

            {activeRun?.error_message && (
              <div className="msg-card error" role="alert">
                <div className="msg-meta">Run Failure</div>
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
              placeholder="e.g. Delete the posts on this profile that mention my phone number"
              aria-label="Objective"
              disabled={submitting}
            />
            <button type="submit" disabled={submitting || !objective.trim()}>
              {submitting ? 'Starting…' : 'Run'}
            </button>
          </form>
        </main>

        <aside className="side-panel">
          <section className="panel-section">
            <h3>Active Run</h3>
            {activeRun ? (
              <div className="kv-grid">
                <span className="kv-label">Framework</span>
                <span className="kv-value">{activeRun.framework}</span>
                <span className="kv-label">Model</span>
                <span className="kv-value">{activeRun.model_version}</span>
                <span className="kv-label">Status</span>
                <span className="kv-value">{activeRun.status}</span>
                <span className="kv-label">Steps</span>
                <span className="kv-value">{steps.length}</span>
                <span className="kv-label">Run ID</span>
                <span className="kv-value">{activeRun.id.slice(0, 8)}</span>
              </div>
            ) : (
              <p className="muted">No run selected. Switch locks once a run starts.</p>
            )}
          </section>

          <section className="panel-section">
            <h3>Connected Accounts</h3>
            {accounts.length === 0 ? (
              <p className="muted">No accounts connected yet.</p>
            ) : (
              accounts.map((acc) => (
                <div key={acc.id} className="account-row">
                  <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4 }}>
                    <strong>{acc.platform}</strong>
                    <span className={statusBadgeClass(acc.status)}>{acc.status}</span>
                  </div>
                  <div className="muted">{acc.label}</div>
                </div>
              ))
            )}
          </section>

          <section className="panel-section">
            <h3>Recent Runs</h3>
            {runs.length === 0 ? (
              <p className="muted">No recorded runs yet.</p>
            ) : (
              runs.map((r) => (
                <button
                  key={r.id}
                  type="button"
                  className={`run-row ${activeRun?.id === r.id ? 'selected' : ''}`}
                  onClick={() => void selectRun(r.id)}
                >
                  <div className="run-row-title">{r.objective}</div>
                  <div className="run-row-meta">
                    <span>{r.framework}</span>
                    <span>{r.status}</span>
                  </div>
                </button>
              ))
            )}
          </section>
        </aside>
      </div>
    </div>
  );
}
