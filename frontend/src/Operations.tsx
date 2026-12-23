import { useEffect, useState, type ReactNode } from 'react';
import { faultReassignment, taskStatusLabel } from './TaskAnalysis';
import type { RecordedAlert, Task } from './replay';

const istDay = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata', dateStyle: 'short' });
const istTime = new Intl.DateTimeFormat('en-IN', { timeZone: 'Asia/Kolkata', timeStyle: 'medium', hourCycle: 'h23' });
const terminal = new Set(['DONE', 'CANCELED', 'RETURNING', 'FAULT']);

const alertDetails: Record<string, { title: string; cause: string; impact: string }> = {
  TUG_READY_TIMEOUT: {
    title: 'Tug readiness timeout', cause: 'T04 did not reply to its readiness check within 12 seconds.',
    impact: 'The task was not started. Check the ESP8266 connection and its serial link to the Nano.',
  },
  TUG_BUSY: {
    title: 'T04 is busy', cause: 'The tug rejected the readiness check while a run was active.',
    impact: 'The new task did not start. Wait for the current run to finish.',
  },
  TUG_NOT_READY: {
    title: 'T04 refused to start', cause: 'The tug rejected its readiness or start command.',
    impact: 'Check the sensor, clear the route, and verify the firmware calibration before retrying.',
  },
  TUG_ACK_TIMEOUT: {
    title: 'Tug acknowledgment timeout', cause: 'T04 did not acknowledge the assignment within 10 seconds.',
    impact: 'The task is still awaiting confirmation. Check the tug connection before sending another command.',
  },
  ULD_MISMATCH: {
    title: 'Wrong ULD scanned', cause: 'The RFID tag at the pickup slot differs from the assigned ULD tag.',
    impact: 'The tug skips this slot and checks the next one. Pickup may take longer.',
  },
  ULD_MISSING: {
    title: 'Assigned ULD missing', cause: 'The tug checked the baggage slots and found no matching ULD.',
    impact: 'The tug returns without delivering the load. Ground staff need to locate the ULD before another attempt.',
  },
  ENCODER_FAULT: {
    title: 'Tug drive encoder fault', cause: 'A wheel stopped reporting encoder pulses during travel.',
    impact: 'T04 remains stopped. Check the tug and cancel the task before retrying.',
  },
  ENCODER_L_FAULT: {
    title: 'Tug drive encoder fault', cause: 'The left encoder stopped counting while the right encoder continued.',
    impact: 'The tug stops and is taken out of operation. An unfinished task waits for another eligible tug.',
  },
  OBSTACLE: {
    title: 'Route blocked', cause: 'The tug detected an obstacle within its configured stopping threshold.',
    impact: 'The tug pauses and the route is held for dispatch until the blockage clears.',
  },
  SENSOR_STOP: {
    title: 'Distance sensor unavailable', cause: 'The tug lost its valid front-distance reading.',
    impact: 'The tug stopped until the sensor recovers and an operator resumes the task.',
  },
  LINK_STOP: {
    title: 'Tug connection interrupted', cause: 'The motor controller stopped receiving its communication heartbeat.',
    impact: 'The tug stopped and awaits a resume command after connectivity returns.',
  },
  RFID_FLAG_DISAGREEMENT: {
    title: 'RFID check disagreement', cause: 'The reported match flag disagrees with the cloud’s tag comparison.',
    impact: 'The load identity needs checking before treating the pickup as confirmed.',
  },
};

export function todaysAlerts(alerts: RecordedAlert[]) {
  const today = istDay.format(Date.now());
  return alerts.filter(alert => alert.at && Number.isFinite(Date.parse(alert.at)) && istDay.format(Date.parse(alert.at)) === today);
}

function AlertAcknowledgment({ alert, enabled }: { alert: RecordedAlert; enabled: boolean }) {
  const [confirmed, setConfirmed] = useState<{ acknowledged_at: string; acknowledged_by?: string }>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [reauthenticate, setReauthenticate] = useState(false);
  const acknowledged = alert.acknowledgedAt ?? confirmed?.acknowledged_at;
  const operator = alert.acknowledgedBy ?? confirmed?.acknowledged_by;
  async function acknowledge() {
    setBusy(true);
    setError('');
    try {
      const response = await fetch(alert.physical ? '/api/physical' : '/api/alerts/acknowledge', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(alert.physical ? { action: 'acknowledge', task_id: alert.taskId, seq: alert.seq }
          : { seq: alert.seq, trace_id: alert.traceId }),
      });
      const result = await response.json();
      setReauthenticate(response.status === 401);
      if (!response.ok) throw new Error(result.error ?? 'Could not acknowledge this alert.');
      setConfirmed(result);
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Could not acknowledge this alert.');
    } finally { setBusy(false); }
  }
  return <div className="alert-actions">
    {acknowledged ? <span>Acknowledged by <strong>{operator ?? 'Operator not recorded'}</strong> at{' '}
      <time dateTime={acknowledged}>{istTime.format(Date.parse(acknowledged))} IST</time></span>
      : enabled && (alert.traceId || alert.physical) && !alert.resolvedAt && <button type="button" className="secondary-action" disabled={busy}
        onClick={() => void acknowledge()}>{busy ? 'Acknowledging…' : 'Acknowledge alert'}</button>}
    {error && <p role="alert">{error}</p>}
    {reauthenticate && <a href="/signin">Sign in again</a>}
  </div>;
}

export function AlertsPage({ tasks, alerts, canAcknowledge }: {
  tasks: Task[]; alerts: RecordedAlert[]; canAcknowledge: boolean;
}) {
  const [period, setPeriod] = useState('today');
  const [status, setStatus] = useState<'all' | 'active' | 'resolved'>('all');
  const today = todaysAlerts(alerts);
  const byPeriod = period === 'today' ? today : alerts;
  const shown = byPeriod.filter(alert => status === 'all' || Boolean(alert.resolvedAt) === (status === 'resolved')).sort(
    (a, b) => Number(Boolean(a.resolvedAt)) - Number(Boolean(b.resolvedAt)));
  return <>
    <header className="workspace-title"><div><h1>Alerts</h1><p>Review what happened and what it means for the operation.</p></div></header>
    <div className="workspace-tabs" aria-label="Alert period">
      <button aria-pressed={period === 'today'} onClick={() => setPeriod('today')}>Today · IST <span>{today.length}</span></button>
      <button aria-pressed={period === 'all'} onClick={() => setPeriod('all')}>All history <span>{alerts.length}</span></button>
    </div>
    <div className="workspace-tabs" aria-label="Alert status">
      <button aria-pressed={status === 'all'} onClick={() => setStatus('all')}>All statuses</button>
      <button aria-pressed={status === 'active'} onClick={() => setStatus('active')}>Active <span>{byPeriod.filter(alert => !alert.resolvedAt).length}</span></button>
      <button aria-pressed={status === 'resolved'} onClick={() => setStatus('resolved')}>Resolved <span>{byPeriod.filter(alert => alert.resolvedAt).length}</span></button>
    </div>
    {!shown.length && <div className="workspace-empty">No alerts match these filters.</div>}
    <div className="workspace-list">
      {shown.map(alert => {
        const task = tasks.find(item => item.task_id === alert.taskId);
        const explanation = alertDetails[alert.code];
        const state = task?.status === 'DONE' ? 'Delivered' : task?.status === 'CANCELED' ? 'Canceled'
          : task?.status === 'RETURNING' ? 'Ended without delivery' : task?.status === 'QUEUED' ? 'Awaiting assignment'
          : task ? taskStatusLabel(task.status) : undefined;
        return <details className="workspace-card alert-card" key={`${alert.taskId}:${alert.seq}:${alert.traceId}`}>
          <summary><span><strong>{alert.detail ?? explanation?.title ?? alert.code.replaceAll('_', ' ')}</strong>
            <small>{alert.taskId}{task?.flight_id && ` · ${task.flight_id}`}{task?.stand && ` · ${task.stand}`}</small></span>
            <span className="alert-state" data-recovered={Boolean(alert.resolvedAt)}>{alert.resolvedAt ? 'Resolved' : 'Active'}</span>
            {alert.at && Number.isFinite(Date.parse(alert.at)) && <time dateTime={alert.at}>{istTime.format(Date.parse(alert.at))} IST</time>}
          </summary>
          <div className="alert-detail">
            {alert.resolvedAt && <p>Recovery recorded at <time dateTime={alert.resolvedAt}>
              {istTime.format(Date.parse(alert.resolvedAt))} IST</time></p>}
            <section><h2>What happened</h2><p>{alert.detail ?? explanation?.cause ?? 'The tug reported this alert.'}</p></section>
            {alert.distanceMm !== undefined && <p>Distance at stop <strong>{alert.distanceMm} mm</strong></p>}
            <section><h2>Operational impact</h2><p>{explanation?.impact ?? 'Review this task and its latest status.'}</p></section>
            {state && <p>Current task status <strong>{state}</strong></p>}
            <AlertAcknowledgment alert={alert} enabled={canAcknowledge} />
            <a href={`/tracking?task=${encodeURIComponent(alert.taskId)}`}>View task route ↗</a>
          </div>
        </details>;
      })}
    </div>
  </>;
}

type Choice = { tug_id: string; battery_pct: number };
function Assignment({ task }: { task: Task }) {
  const [open, setOpen] = useState(false);
  const [eligible, setEligible] = useState<Choice[]>();
  const [choice, setChoice] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [now, setNow] = useState(Date.now);
  const [automatic, setAutomatic] = useState(false);
  const remaining = Math.max(0, Math.ceil((Date.parse(task.operator_until ?? '') - now) / 1000) || 0);
  const manual = remaining > 0 && !task.automatic_requested && !automatic;
  const url = `/api/dispatch?task=${encodeURIComponent(task.task_id)}`;

  useEffect(() => {
    if (!task.operator_until || automatic || task.automatic_requested) return;
    const deadline = Date.parse(task.operator_until);
    const timer = window.setInterval(() => {
      const current = Date.now();
      setNow(current);
      if (current >= deadline) window.clearInterval(timer);
    }, 200);
    return () => window.clearInterval(timer);
  }, [task.operator_until, automatic, task.automatic_requested]);

  useEffect(() => {
    if (!open || !manual) return;
    const controller = new AbortController();
    async function load() {
      try {
        const response = await fetch(url, { signal: controller.signal });
        const body = await response.json();
        if (!response.ok) throw new Error(body.error ?? 'Unable to load available tugs.');
        if (controller.signal.aborted) return;
        setEligible(body.eligible);
        setChoice(value => body.eligible.some((tug: Choice) => tug.tug_id === value) ? value : '');
      } catch (error) {
        if (!controller.signal.aborted) setError(error instanceof Error ? error.message : 'Unable to load available tugs.');
      }
    }
    void load();
    const timer = window.setInterval(() => void load(), 4000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [open, manual, url]);

  async function update(action: 'assign' | 'auto', value?: string) {
    setBusy(true);
    setError('');
    try {
      const response = await fetch(url, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action, value }),
      });
      const body = await response.json();
      if (!response.ok) throw new Error(body.error ?? 'Dispatch could not be updated.');
      setOpen(false);
      if (action === 'auto') setAutomatic(true);
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Dispatch could not be updated.');
    } finally { setBusy(false); }
  }

  return <div className="inline-dispatch">
    {manual ? <>
      {open && <div className="assignment-choice">
        {eligible?.length ? <label>Available tugs<select value={choice} disabled={busy} onChange={event => setChoice(event.target.value)}>
          <option value="">Select a tug</option>
          {eligible.map(tug => <option value={tug.tug_id} key={tug.tug_id}>{tug.tug_id} · {tug.battery_pct}% battery</option>)}
        </select></label> : <span>{eligible ? 'No eligible tugs right now.' : 'Checking availability…'}</span>}
      </div>}
      <div className="inline-actions">
        <div className="assignment-controls">
          {open ? <button type="button" className="primary-action" onClick={() => void update('assign', choice)}
            disabled={!choice || busy}>Assign tug</button>
            : <button type="button" className="primary-action" aria-expanded={false}
              onClick={() => { setError(''); setOpen(true); }}>Assign tug</button>}
          <span className="assignment-clock">{remaining} s to choose</span>
        </div>
        <button type="button" className="secondary-action" disabled={busy} onClick={() => void update('auto')}>Use automatic assignment</button>
      </div>
    </> : <p className="task-note">Waiting for an eligible tug. The planner will assign one automatically.</p>}
    {error && <p role="alert">{error}</p>}
  </div>;
}

const filters = [
  ['all', 'All'], ['attention', 'Needs attention'], ['assigned', 'Assigned'], ['pending', 'Waiting'],
] as const;
type Filter = typeof filters[number][0];

function taskPriority(task: Task, activeAlerts: Set<string>) {
  if (task.status === 'FAULT') return 0;
  if (task.status === 'QUEUED') return 1;
  if (activeAlerts.has(task.task_id) || ['RETURNING', 'CANCELED', 'BLOCKED'].includes(task.status)) return 2;
  return 3;
}

export function TasksOverview({ tasks, alerts, canDispatch, controls }: {
  tasks: Task[]; alerts: RecordedAlert[]; canDispatch: boolean; controls?: (taskId: string) => ReactNode;
}) {
  const [filter, setFilter] = useState<Filter>('all');
  const today = todaysAlerts(alerts);
  const todayTasks = new Set(today.map(alert => alert.taskId));
  const activeAlerts = new Set(alerts.filter(alert => !alert.resolvedAt).map(alert => alert.taskId));
  const completed = tasks.filter(task => task.status === 'DONE');
  const open = tasks.filter(task => task.status !== 'DONE');
  const groups = {
    attention: open.filter(task => taskPriority(task, activeAlerts) < 3),
    assigned: open.filter(task => task.tug_id && !terminal.has(task.status)),
    pending: open.filter(task => task.status === 'QUEUED'),
    all: open,
  };
  const shown = [...groups[filter]].sort((a, b) => taskPriority(a, activeAlerts) - taskPriority(b, activeAlerts));
  const taskCard = (task: Task) => <article className="workspace-card task-item" key={task.task_id}
    data-status={task.status}>
    <div className="task-item-main">
      <div><h2>{task.flight_id ?? task.task_id}</h2><p><strong className="task-reference">{task.task_id}</strong> · {task.uld_id ?? 'ULD pending'}</p></div>
      <div className="task-movement"><strong>{task.operation === 'ARRIVAL' ? task.stand : task.collection} → {task.operation === 'ARRIVAL' ? task.collection : task.stand}</strong>
        <small>{task.tug_id ?? 'Unassigned'}</small></div>
      <span className="tug-status" data-state={task.status} title={task.status_detail}>{taskStatusLabel(task.status)}</span>
    </div>
    {task.status_detail && <p className="task-note">{task.status_detail}</p>}
    {task.timeline?.length ? <details className="task-note">
      <summary>Task timeline</summary><ol>{task.timeline.map((event, i) => <li key={i}>{event}</li>)}</ol>
    </details> : null}
    {controls?.(task.task_id)}
    {task.cancel_reason && <p className="task-note">{task.cancel_reason}</p>}
    {task.failed_tugs?.length ? <p className="task-note">{faultReassignment(task)}</p> : null}
    {task.status === 'QUEUED' && canDispatch && <Assignment task={task} />}
    <div className="task-links">
      {task.tug_id && <a href={`/tracking?task=${encodeURIComponent(task.task_id)}`}>Track task ↗</a>}
      {todayTasks.has(task.task_id) && <a href="/alerts">Review today’s alerts ↗</a>}
    </div>
  </article>;
  return <>
    <header className="workspace-title"><div><h1>Tasks overview</h1><p>Review exceptions, assign waiting tasks, and follow active movements.</p></div></header>
    <div className="attention-banner" data-has-alerts={today.length > 0}>
      <div><strong>{today.length ? `${today.length} alert${today.length === 1 ? '' : 's'} today` : 'No alerts today'}</strong>
        <p>{todayTasks.size} affected {todayTasks.size === 1 ? 'task' : 'tasks'} · India Standard Time</p></div>
      <a className="primary-action" href="/alerts">View today’s alerts →</a>
    </div>
    <div className="workspace-tabs" aria-label="Task status filter">
      {filters.map(([id, label]) => <button key={id} aria-pressed={filter === id} onClick={() => setFilter(id)}>
        {label} <span>{groups[id].length}</span></button>)}
    </div>
    {!shown.length && <div className="workspace-empty">{tasks.length ? 'No tasks in this view.' : 'Waiting for flight tasks.'}</div>}
    {shown.length > 0 && <div className="workspace-list">{shown.map(taskCard)}</div>}
    {completed.length > 0 && <details className="workspace-card completed-tasks">
      <summary>View completed ({completed.length})</summary>
      <div className="workspace-list">{completed.map(taskCard)}</div>
    </details>}
  </>;
}
