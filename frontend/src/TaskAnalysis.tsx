import { useState } from 'react';
import type { RecordedAlert, Task } from './replay';

const time = (value?: string) => {
  if (!value || !Number.isFinite(Date.parse(value))) return '—';
  return new Intl.DateTimeFormat('en-IN', {
    dateStyle: 'medium', timeStyle: 'medium', timeZone: 'Asia/Kolkata', hourCycle: 'h23',
  }).format(new Date(value));
};
const labels: Record<string, string> = {
  CANCELED: 'Canceled', DONE: 'Delivered', PLANNED: 'Assigned', QUEUED: 'Waiting for an eligible tug', FAULT: 'Stopped by fault',
  RETURNING: 'Returning without delivery', BLOCKED: 'Blocked',
  TO_PICKUP: 'Heading to pickup', SCANNING: 'Checking ULD', TO_STAND: 'Heading to stand',
  TO_BHS: 'Heading to baggage handling',
  ACKNOWLEDGED: 'Tug acknowledged', LOADING: 'Loading',
  UNLOADING: 'Unloading',
  TO_CHARGE: 'Heading to charging station', CHARGING: 'Charging', TO_PARK: 'Returning to tug stand',
  PARKED: 'Parked at tug stand',
};

export const taskStatusLabel = (status: string) => labels[status] ?? status.replaceAll('_', ' ');

export function faultReassignment(task: Task) {
  if (!task.failed_tugs?.length) return undefined;
  const previous = task.failed_tugs.at(-1);
  return task.tug_id ? `Reassigned from ${previous} to ${task.tug_id} after a tug fault.`
    : `${previous} stopped with a fault. Waiting for a replacement tug.`;
}

const outcomes = [
  { id: 'delivered', label: 'Delivered' },
  { id: 'in-progress', label: 'In progress' },
  { id: 'undelivered', label: 'Ended without delivery' },
] as const;
type Outcome = typeof outcomes[number]['id'];

function taskOutcome(status: string): Outcome {
  if (status === 'DONE') return 'delivered';
  if (['RETURNING', 'FAULT', 'CANCELED'].includes(status)) return 'undelivered';
  return 'in-progress';
}

function TaskResults({ tasks, title }: { tasks: Task[]; title: string }) {
  return <details className="workspace-card result-group">
    <summary><strong>{title}</strong><span>{tasks.length}</span></summary>
    {!tasks.length && <p>No tasks in this view.</p>}
    {tasks.map(task => <details className="result-task" key={task.task_id}>
      <summary><strong>{task.flight_id ?? task.task_id}</strong>
        <span>{task.task_id} · {task.status === 'RETURNING' ? 'Returned without delivery' : taskStatusLabel(task.status)}</span>
      </summary>
      <dl>
        <div><dt>Assigned tug</dt><dd>{task.tug_id ?? '—'}</dd></div>
        {task.failed_tugs?.length ? <div><dt>Fault recovery</dt><dd>{faultReassignment(task)}</dd></div> : null}
        <div><dt>Assigned ULD</dt><dd>{task.uld_id ?? '—'}{task.uld_uid && <span className="task-uid">{task.uld_uid}</span>}</dd></div>
        <div><dt>Route</dt><dd>{task.stand && task.collection
          ? task.operation === 'ARRIVAL' ? `${task.stand} → ${task.collection}` : `${task.collection} → ${task.stand}`
          : '—'}</dd></div>
        {task.case_id && <div><dt>Case</dt><dd>{task.case_id.replaceAll('_', ' ')}</dd></div>}
        <div><dt>Scheduled ETD (IST)</dt><dd><time dateTime={task.etd}>{time(task.etd)}</time></dd></div>
        <div><dt>Status recorded (IST)</dt><dd><time dateTime={task.recorded_at}>{time(task.recorded_at)}</time></dd></div>
        <div><dt>Recorded alerts</dt><dd>{task.alerts}{task.latest_alert && ` · ${task.latest_alert.replaceAll('_', ' ')}`}</dd></div>
        {task.timeline?.length ? <div><dt>Task timeline</dt><dd>
          <ol>{task.timeline.map((event, i) => <li key={i}>{event}</li>)}</ol>
        </dd></div> : null}
        {task.cancel_reason && <div><dt>Cancellation reason</dt><dd>{task.cancel_reason}</dd></div>}
      </dl>
    </details>)}
  </details>;
}

export function TaskAnalysis({ tasks, alertHistory }: { tasks: Task[]; alertHistory: RecordedAlert[] }) {
  const [from, setFrom] = useState('');
  const [through, setThrough] = useState('');
  const start = from ? Date.parse(`${from}+05:30`) : -Infinity;
  const end = through ? Date.parse(`${through}+05:30`) + 60_000 : Infinity;
  const invalid = start >= end;
  const inRange = (eventTime?: string) => {
    if (!from && !through) return true;
    if (!eventTime) return false;
    const instant = Date.parse(eventTime);
    return instant >= start && instant < end;
  };
  const alerts = alertHistory.filter(alert => inRange(alert.at));
  const alertsByTask = new Map<string, { count: number; latest: string }>();
  for (const alert of alerts) {
    const current = alertsByTask.get(alert.taskId);
    alertsByTask.set(alert.taskId, { count: (current?.count ?? 0) + 1, latest: current?.latest ?? alert.code });
  }
  const filteredTasks = tasks.filter(task => inRange(task.recorded_at)).map(task => ({
    ...task, alerts: alertsByTask.get(task.task_id)?.count ?? 0,
    latest_alert: alertsByTask.get(task.task_id)?.latest,
  }));
  const groups = outcomes.map(outcome => ({
    ...outcome, tasks: filteredTasks.filter(task => taskOutcome(task.status) === outcome.id),
  }));
  const summary = [['Total tasks', filteredTasks.length], ...groups.map(group => [group.label, group.tasks.length])];
  const standTotals = [...new Set(tasks.map(task => task.stand ?? 'Unassigned'))].sort().map(stand => {
    const taskIds = new Set(tasks.filter(task => (task.stand ?? 'Unassigned') === stand).map(task => task.task_id));
    const breakdown = groups.map(group => ({
      id: group.id, label: group.label, count: group.tasks.filter(task => taskIds.has(task.task_id)).length,
    }));
    return { stand, breakdown, assigned: breakdown.reduce((sum, group) => sum + group.count, 0),
      alerts: alerts.filter(alert => taskIds.has(alert.taskId)).length };
  });
  const largestOutcome = Math.max(1, ...standTotals.flatMap(row => row.breakdown.map(group => group.count)));
  const totalStandAlerts = standTotals.reduce((sum, row) => sum + row.alerts, 0);
  let alertOffset = 0;
  const alertSlices = standTotals.map((row, index) => {
    const percent = totalStandAlerts ? 100 * row.alerts / totalStandAlerts : 0;
    const slice = { ...row, tone: index % 3, percent, offset: alertOffset };
    alertOffset += percent;
    return slice;
  });
  return <>
    <header className="overview">
      <div><h1>Task analysis</h1></div>
    </header>
    <fieldset className="analysis-filter" aria-describedby="analysis-time-help">
      <legend>Time range (IST)</legend>
      <div>
        <label>From<input type="datetime-local" value={from} onChange={event => setFrom(event.target.value)} /></label>
        <label>Through<input type="datetime-local" value={through} onChange={event => setThrough(event.target.value)} /></label>
        <button type="button" disabled={!from && !through} onClick={() => { setFrom(''); setThrough(''); }}>
          Clear filter
        </button>
      </div>
      <p id="analysis-time-help">Filter by when the dashboard backend recorded each status or alert. Scheduled ETD comes from the flight data.</p>
      {invalid && <p role="alert">Choose an end time on or after the start time.</p>}
    </fieldset>
    {!invalid && <>
    <dl className="task-summary">{summary.map(([label, count]) =>
      <div key={label}><dt>{label}</dt><dd>{count}</dd></div>)}</dl>
    <div className="analysis-charts">
      <section className="analysis-chart" aria-labelledby="stand-outcomes">
        <h2 id="stand-outcomes">Outcomes by stand</h2>
        {!standTotals.some(row => row.assigned) && <p>No task outcomes in this range.</p>}
        <ul className="plot-legend">{outcomes.map(group => <li key={group.id}>
          <span className={`chart-dot ${group.id}`} aria-hidden="true"/>{group.label}</li>)}</ul>
        <div className="stand-columns">
          {standTotals.map(row => <section key={row.stand} aria-label={`Stand ${row.stand}`}>
            <div className="stand-column-group">
              {row.breakdown.map(group => <div key={group.id} className="stand-column" aria-label={`${group.label}: ${group.count}`}>
                <div className={`outcome-bar ${group.id}`} style={{ height: `${76 * group.count / largestOutcome}px` }} />
                <span aria-hidden="true" className="stand-column-count">{group.count}</span>
              </div>)}
            </div>
            <h3>{row.stand}</h3>
          </section>)}
        </div>
      </section>
      <section className="analysis-chart" aria-labelledby="stand-alerts">
        <h2 id="stand-alerts">Recorded alerts by stand</h2>
        {!totalStandAlerts && <p>No recorded alerts in this range.</p>}
        {standTotals.length > 0 && <div className="alert-donut-layout">
          <div className="alert-donut" aria-hidden="true">
            <svg viewBox="0 0 120 120">
              <circle className="donut-track" cx="60" cy="60" r="48" />
              <g transform="rotate(-90 60 60)">
                {alertSlices.filter(row => row.percent > 0).map(row => <circle key={row.stand}
                  data-tone={row.tone} cx="60" cy="60" r="48" pathLength="100"
                  strokeDasharray={`${row.percent} ${100 - row.percent}`} strokeDashoffset={-row.offset}/>)}
              </g>
            </svg>
            <div className="alert-donut-total"><strong>{totalStandAlerts}</strong><span>total alerts</span></div>
          </div>
          <ul className="alert-donut-legend">
            {alertSlices.map(row => <li key={row.stand}>
              <span className="donut-key" data-tone={row.tone} aria-hidden="true"/><strong>{row.stand}</strong>
              <span>{row.alerts} {row.alerts === 1 ? 'alert' : 'alerts'}</span>
            </li>)}
          </ul>
        </div>}
      </section>
    </div>
    <div className="feeds">
      {groups.map(group => <TaskResults key={group.id} title={group.label} tasks={group.tasks} />)}
      <details className="workspace-card result-group" id="alert-history">
        <summary><strong>Alert history</strong><span>{alerts.length}</span></summary>
        {!alerts.length && <p>No alerts in this range.</p>}
        <ul className="analysis-alerts">
          {alerts.map(alert => <li key={`${alert.taskId}:${alert.seq}:${alert.traceId ?? ''}`}>
            <strong>{alert.code.replaceAll('_', ' ')}</strong>
            <span>{alert.taskId} · <time dateTime={alert.at}>{time(alert.at)} IST</time></span>
          </li>)}
        </ul>
        <a href="/alerts">Open alert details ↗</a>
      </details>
    </div>
    </>}
  </>;
}
