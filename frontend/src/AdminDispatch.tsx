import { useEffect, useRef, useState, type FormEvent } from 'react';
import { Members } from './AccountAccess';
import { fleetRecords, useHardwareFleet } from './PhysicalDemo';
import { BrandLogo } from './BrandLogo';

type AuditRecord = {
  trace_id: string; task_id: string; flight_id?: string; recorded_at: string;
  rotation_tug?: string; recommended_tug: string | null; model_version: string;
  assigned_tug?: string | null; assignment_source?: 'model' | 'round_robin' | 'queued' | 'operator';
  assigned_by?: string;
  reason?: string;
  acknowledgments?: { code: string; at: string; operator: string | null }[];
  workload_balance?: {
    reason: 'recent_workload' | 'projected_battery' | null;
    window_minutes: number; near_tie_seconds: number; recent_work_sec: Record<string, number>;
  };
  status: string;
};

const time = new Intl.DateTimeFormat('en-IN', {
  dateStyle: 'medium', timeStyle: 'medium', timeZone: 'Asia/Kolkata', hourCycle: 'h23',
});

const comparison = (row: AuditRecord) => {
  if (row.assignment_source === 'operator') return 'Operator selected';
  if (row.workload_balance?.reason === 'recent_workload') return 'Tug had less recent work';
  if (row.workload_balance?.reason === 'projected_battery') return 'Tug had more battery remaining';
  if (row.assignment_source === 'model' && !row.rotation_tug) return 'Top model recommendation';
  if (row.recommended_tug) return row.recommended_tug === row.rotation_tug ? 'Matched recommendation' : 'Different from recommendation';
  if (row.status === 'no_eligible_tug') return 'No eligible tug';
  if (row.status === 'error') return 'Scoring error';
  if (row.reason === 'model_unavailable') return 'Dispatch model unavailable';
  return 'Skipped';
};

const assignmentSource = (row: AuditRecord) => {
  if (row.assignment_source === 'operator') return 'Operator';
  if (row.assignment_source === 'model') return 'Model';
  if (row.assignment_source === 'queued') return 'Waiting for model assignment';
  if (row.assignment_source === 'round_robin') return 'Round-robin fallback';
  return 'Round-robin (shadow run)';
};

function ResetReplay({ onReset }: { onReset: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');

  async function reset(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const token = new FormData(event.currentTarget).get('token');
    event.currentTarget.reset();
    setBusy(true);
    setError('');
    try {
      const response = await fetch('/api/reset', { method: 'POST', headers: { Authorization: `Bearer ${token}` } });
      const result = await response.json();
      if (!response.ok || !result.reset) throw new Error(result.error || 'Reset could not be confirmed.');
      onReset();
      dialog.current?.close();
      setMessage('Demo data cleared. You can start a new replay.');
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Reset could not be confirmed.');
    } finally {
      setBusy(false);
    }
  }

  return <div className="reset-replay">
    <button type="button" onClick={() => { setError(''); setMessage(''); dialog.current?.showModal(); }}>
      Reset demo
    </button>
    {message && <p role="status">{message}</p>}
    <dialog ref={dialog} aria-labelledby="reset-title" onCancel={event => { if (busy) event.preventDefault(); }}
      onClose={() => dialog.current?.querySelector('form')?.reset()}>
      <form onSubmit={reset}>
        <h2 id="reset-title">Clear demo data?</h2>
        <p>This clears simulation records, T04 task history, and Dispatch Audit. Stop the sender and return T04 to the start before resetting.</p>
        <label>Replay API token<input name="token" type="password" required autoComplete="off" /></label>
        {error && <p role="alert">{error}</p>}
        <footer>
          <button type="button" disabled={busy} onClick={() => dialog.current?.close()}>Cancel</button>
          <button type="submit" disabled={busy}>{busy ? 'Clearing…' : 'Clear demo data'}</button>
        </footer>
      </form>
    </dialog>
  </div>;
}

export function AdminDispatch() {
  const showMembers = new URLSearchParams(window.location.search).get('view') === 'members';
  const { data: hardware } = useHardwareFleet();
  const fleet = fleetRecords(hardware);
  const [rows, setRows] = useState<AuditRecord[]>([]);
  const [next, setNext] = useState<string | undefined>();
  const [before, setBefore] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const lastReset = useRef<string | undefined>(undefined);

  useEffect(() => {
    if (showMembers) return;
    const abort = new AbortController();
    const url = '/api/admin/dispatch-audit' + (before ? '?' + new URLSearchParams({ before }) : '');
    async function load() {
      setLoading(true);
      setError('');
      try {
        const response = await fetch(url, { signal: abort.signal });
        if (response.status === 401) throw new Error('Sign in to view dispatch recommendations.');
        if (response.status === 403) throw new Error('Admin access is required to view dispatch recommendations.');
        if (!response.ok) throw new Error('The dispatch audit could not be loaded.');
        const page: { records: AuditRecord[]; next_before?: string; generation: string; resetting: boolean } = await response.json();
        const reset = `${page.generation}:${page.resetting}`;
        const sameRun = lastReset.current === reset;
        lastReset.current = reset;
        setRows(previous => before && sameRun ? [...previous, ...page.records] : page.records);
        setNext(page.next_before);
      } catch (failure) {
        if (!abort.signal.aborted) setError(failure instanceof Error ? failure.message : 'The dispatch audit is unavailable.');
      } finally {
        if (!abort.signal.aborted) setLoading(false);
      }
    }
    void load();
    return () => abort.abort();
  }, [before, refresh, showMembers]);

  useEffect(() => {
    if (showMembers) return;
    const abort = new AbortController();
    async function checkReset() {
      try {
        const response = await fetch('/api/admin/dispatch-audit?state=1', { signal: abort.signal });
        if (!response.ok) return;
        const { generation, resetting } = await response.json();
        const reset = `${generation}:${resetting}`;
        if (lastReset.current === undefined || lastReset.current === reset || abort.signal.aborted) return;
        lastReset.current = reset;
        setRows([]);
        setBefore('');
        setNext(undefined);
        setRefresh(value => value + 1);
      } catch {
        // The next poll can retry a failed status check.
      }
    }
    const timer = window.setInterval(() => { void checkReset(); }, 5000);
    return () => { window.clearInterval(timer); abort.abort(); };
  }, [showMembers]);

  return <div className="admin-dispatch">
    <header className="admin-toolbar">
      <a className="admin-home" href="/"><BrandLogo /></a>
      <a className="admin-back" href="/">← Fleet dashboard</a>
      <form method="post" action="/auth/logout"><button className="secondary-action">Sign out</button></form>
    </header>
    <main>
      <nav className="admin-nav" aria-label="Admin views">
        <a href="/admin" aria-current={!showMembers ? 'page' : undefined}>Dispatch Audit</a>
        <a href="/admin?view=members" aria-current={showMembers ? 'page' : undefined}>Members</a>
      </nav>
      <header className="overview admin-overview"><div><h1>{showMembers ? 'Members' : 'Dispatch audit'}</h1>
        <p>{showMembers ? 'Manage operator access to TROLVYN.' : 'Compare the model’s recommendation with the actual assignment.'}</p></div>
        <span className="admin-access">Admin access</span>
      </header>
      {showMembers ? <Members /> : <>
      {error && <p className="admin-notice" role="alert">{error}</p>}
      {loading && <p className="admin-notice" role="status">Loading recommendations…</p>}
      {!error && <section className="data-section" aria-label="Dispatch recommendations">
        <header className="audit-section-header"><h2>Assignment history</h2></header>
        <div className="table-scroll" tabIndex={0}>
          <table aria-label="Dispatch recommendations">
            <thead><tr>
              <th scope="col">Task</th><th scope="col">Assigned tug</th>
              <th scope="col">Assigned by</th><th scope="col">Decision</th>
              <th scope="col">Recorded (IST)</th><th scope="col">Alert acknowledgments</th>
            </tr></thead>
            <tbody>
              {rows.map(row => <tr key={row.trace_id}>
                <th scope="row">{row.task_id}{row.flight_id && <small>{row.flight_id}</small>}</th>
                <td className="audit-assigned"><span className="audit-tug" data-waiting={row.assignment_source === 'queued'}>
                  {row.assignment_source === 'queued' ? 'Waiting' : row.assigned_tug ?? row.rotation_tug ?? '—'}
                </span></td>
                <td>{assignmentSource(row)}{row.assignment_source === 'operator' && <small>{row.assigned_by ?? 'Name not recorded'}</small>}</td>
                <td><span className="audit-comparison"
                  data-result={row.workload_balance?.reason ?? row.assignment_source}
                  data-difference={comparison(row) === 'Different from recommendation'}>{comparison(row)}</span>
                  {row.recommended_tug && <small>Model recommendation · {row.recommended_tug}</small>}</td>
                <td><time dateTime={row.recorded_at}>{time.format(new Date(row.recorded_at))}</time></td>
                <td>{row.acknowledgments?.length ? <ul className="audit-acknowledgments">
                  {row.acknowledgments.map(item => <li key={`${item.code}:${item.at}`}>
                    <strong>{item.operator ?? 'Operator not recorded'}</strong>
                    <small>{item.code.replaceAll('_', ' ')} · <time dateTime={item.at}>{time.format(new Date(item.at))} IST</time></small>
                  </li>)}
                </ul> : <span className="audit-no-ack">—</span>}</td>
              </tr>)}
              {!loading && rows.length === 0 && <tr><td colSpan={6} className="empty">No recommendations have been recorded.</td></tr>}
            </tbody>
          </table>
        </div>
      </section>}
      {!error && next && <button type="button" className="audit-more" disabled={loading} onClick={() => setBefore(next)}>
        Load older recommendations
      </button>}
      <section className="data-section" aria-labelledby="physical-audit-title">
        <header className="audit-section-header"><h2 id="physical-audit-title">T04 task and alert history</h2></header>
        <div className="table-scroll" tabIndex={0}>
          <table>
            <thead><tr><th scope="col">Task</th><th scope="col">Route</th><th scope="col">Status</th><th scope="col">Alerts</th></tr></thead>
            <tbody>{fleet.tasks.map(task => <tr key={task.task_id}>
              <th scope="row"><a href={`/tracking?task=${encodeURIComponent(task.task_id)}`}>{task.task_id}</a><small>{task.flight_id}</small></th>
              <td>{task.collection} → {task.stand}</td>
              <td>{task.status_detail ?? task.status}</td>
              <td><ul className="audit-acknowledgments">{fleet.alerts.filter(alert => alert.taskId === task.task_id).map(alert =>
                <li key={alert.seq}>
                  <strong>{alert.detail ?? alert.code.replaceAll('_', ' ')} · {alert.resolvedAt ? 'Resolved' : 'Active'}</strong>
                  {alert.at && <small>{time.format(new Date(alert.at))} IST</small>}
                  {alert.acknowledgedAt && <small>Acknowledged by {alert.acknowledgedBy} · {time.format(new Date(alert.acknowledgedAt))} IST</small>}
                </li>)}</ul>{!task.alerts && '—'}</td>
            </tr>)}
            {!fleet.tasks.length && <tr><td colSpan={4} className="empty">No T04 tasks recorded.</td></tr>}</tbody>
          </table>
        </div>
      </section>
      <section className="admin-demo-control" aria-labelledby="demo-data-heading">
        <div><h2 id="demo-data-heading">Demo data</h2>
          <p>Clear both demo runs and their audit history.</p></div>
        <ResetReplay onReset={() => { setRows([]); setNext(undefined); setBefore(''); setRefresh(value => value + 1); }}/>
      </section>
      </>}
    </main>
  </div>;
}
