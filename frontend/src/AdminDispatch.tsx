import { useEffect, useRef, useState, type FormEvent } from 'react';

type AuditRecord = {
  trace_id: string; task_id: string; flight_id?: string; recorded_at: string;
  rotation_tug?: string; recommended_tug: string | null; model_version: string;
  assigned_tug?: string | null; assignment_source?: 'model' | 'round_robin' | 'queued' | 'operator';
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
  if (row.workload_balance?.reason === 'recent_workload') return 'Workload tipped the decision';
  if (row.workload_balance?.reason === 'projected_battery') return 'Battery tipped the decision';
  if (row.assignment_source === 'model' && !row.rotation_tug) return 'Assigned';
  if (row.recommended_tug) return row.recommended_tug === row.rotation_tug ? 'Matched' : 'Different';
  if (row.status === 'no_eligible_tug') return 'No eligible tug';
  if (row.status === 'error') return 'Scoring error';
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
        <p>This deletes all demo records, including Dispatch Audit history, from DynamoDB. Stop the sender before resetting.</p>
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
  const [rows, setRows] = useState<AuditRecord[]>([]);
  const [next, setNext] = useState<string | undefined>();
  const [before, setBefore] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const lastReset = useRef<string | undefined>(undefined);

  useEffect(() => {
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
  }, [before, refresh]);

  useEffect(() => {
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
  }, []);

  return <div className="admin-dispatch">
    <header className="admin-toolbar">
      <a className="admin-home" href="/"><span className="brand-mark" aria-hidden="true">T</span>TROLVYN</a>
      <a className="admin-back" href="/">← Fleet dashboard</a>
      <span className="mode">SIMULATED</span>
    </header>
    <main>
      <header className="overview admin-overview"><div><h1>Dispatch audit</h1>
        <p>Compare the model’s recommendation with the actual assignment.</p></div>
        <span className="admin-access">Admin access</span>
      </header>
      {error && <p className="admin-notice" role="alert">{error}</p>}
      {loading && <p className="admin-notice" role="status">Loading recommendations…</p>}
      {!error && <section className="data-section" aria-label="Dispatch recommendations">
        <header className="audit-section-header"><h2>Assignment history</h2>
          <span>{rows.length} loaded</span></header>
        <div className="table-scroll" tabIndex={0}>
          <table aria-label="Dispatch recommendations">
            <thead><tr>
              <th scope="col">Recorded (IST)</th><th scope="col">Task</th><th scope="col">Assigned tug</th>
              <th scope="col">Recommended tug</th><th scope="col">Assignment source</th>
              <th scope="col">Result</th><th scope="col">Task alert acknowledgments</th>
            </tr></thead>
            <tbody>
              {rows.map(row => <tr key={row.trace_id}>
                <td><time dateTime={row.recorded_at}>{time.format(new Date(row.recorded_at))}</time></td>
                <th scope="row">{row.task_id}{row.flight_id && <small>{row.flight_id}</small>}</th>
                <td className="audit-assigned">{row.assignment_source === 'queued' ? '—' : row.assigned_tug ?? row.rotation_tug}</td>
                <td className="audit-recommended">{row.recommended_tug ?? '—'}</td>
                <td>{assignmentSource(row)}</td>
                <td><span className="audit-comparison"
                  data-result={row.workload_balance?.reason ?? row.assignment_source}
                  data-difference={comparison(row) === 'Different'}>{comparison(row)}</span></td>
                <td>{row.acknowledgments?.length ? <ul className="audit-acknowledgments">
                  {row.acknowledgments.map(item => <li key={`${item.code}:${item.at}`}>
                    <strong>{item.operator ?? 'Operator not recorded'}</strong>
                    <small>{item.code.replaceAll('_', ' ')} · <time dateTime={item.at}>{time.format(new Date(item.at))} IST</time></small>
                  </li>)}
                </ul> : <span className="audit-no-ack">—</span>}</td>
              </tr>)}
              {!loading && rows.length === 0 && <tr><td colSpan={7} className="empty">No recommendations have been recorded.</td></tr>}
            </tbody>
          </table>
        </div>
      </section>}
      {!error && next && <button type="button" className="audit-more" disabled={loading} onClick={() => setBefore(next)}>
        Load older recommendations
      </button>}
      <section className="admin-demo-control" aria-labelledby="demo-data-heading">
        <div><h2 id="demo-data-heading">Demo data</h2>
          <p>Clear the current replay and its Dispatch Audit history.</p></div>
        <ResetReplay onReset={() => { setRows([]); setNext(undefined); setBefore(''); setRefresh(value => value + 1); }}/>
      </section>
    </main>
  </div>;
}
