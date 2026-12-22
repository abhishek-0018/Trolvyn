import { useEffect, useMemo, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { RouteMap } from './RouteMap';
import { AdminDispatch } from './AdminDispatch';
import { SignIn } from './AccountAccess';
import { BrandLogo } from './BrandLogo';
import { TaskAnalysis, taskStatusLabel } from './TaskAnalysis';
import { AlertsPage, TasksOverview } from './Operations';
import { readAlertHistory, readRows, readTasks, tugIds, useTraces, type Task, type Telemetry } from './replay';
import './styles.css';

const indiaTime = new Intl.DateTimeFormat('en-IN', {
  timeZone: 'Asia/Kolkata', dateStyle: 'medium', timeStyle: 'medium', hourCycle: 'h23',
});
const RECENT_TELEMETRY_MS = 30_000;

function Time({ value }: { value?: string | null }) {
  return value && Number.isFinite(Date.parse(value))
    ? <time dateTime={value}>{indiaTime.format(new Date(value))} IST</time>
    : <>—</>;
}

function useOutOfOperation(samples: { row: Telemetry & { received_at: string | null } }[],
  streamId: string) {
  const firstSeen = useRef(new Map<string, number>());
  const [offline, setOffline] = useState(new Set<string>());
  useEffect(() => {
    const now = Date.now();
    const starts = new Map<string, number>();
    for (const id of tugIds) {
      const key = `${streamId}:${id}`;
      const rows = samples.filter(({ row }) => row.tug_id === id);
      if (rows[0]?.row.state !== 'FAULT') {
        firstSeen.current.delete(key);
        continue;
      }
      let first = firstSeen.current.get(key) ?? now;
      for (const { row } of rows) {
        if (row.state !== 'FAULT') break;
        const received = row.received_at ? Date.parse(row.received_at) : NaN;
        if (Number.isFinite(received)) first = Math.min(first, received);
      }
      firstSeen.current.set(key, first);
      starts.set(id, first);
    }
    let timer: number | undefined;
    function refresh() {
      const hidden = new Set<string>();
      let next = Infinity;
      for (const [id, first] of starts) {
        const remaining = first + 3000 - Date.now();
        if (remaining <= 0) hidden.add(id);
        else next = Math.min(next, remaining);
      }
      setOffline(hidden);
      if (next !== Infinity) timer = window.setTimeout(refresh, next);
    }
    refresh();
    return () => window.clearTimeout(timer);
  }, [samples, streamId]);
  return offline;
}

function TugStatus({ samples, tasks, outOfOperation, run }: {
  samples: { row: Telemetry }[]; tasks: Task[]; outOfOperation: Set<string>; run?: FleetRun | null;
}) {
  return <section className="task-card fleet-status" aria-labelledby="fleet-status-heading">
    <header><h2 id="fleet-status-heading">Tug status</h2></header>
    <ul className="fleet-cards" aria-label="Tug status">
      {tugIds.map(id => {
        const sample = samples.find(({ row }) => row.tug_id === id)?.row;
        const battery = sample?.battery_pct ?? (sample ? undefined : 95);
        const planned = tasks.find(task => task.tug_id === id && task.status === 'PLANNED');
        const deliveredReturn = sample && (sample.state === 'DONE' || (sample.state === 'RETURNING' &&
          tasks.some(task => task.task_id === sample.task_id && task.status === 'DONE')));
        const active = planned ?? (sample && !deliveredReturn && sample.state !== 'PARKED'
          ? tasks.find(task => task.task_id === sample.task_id && task.tug_id === id) : undefined);
        const state = outOfOperation.has(id) ? 'Out of operation · fault' : planned ? taskStatusLabel(planned.status)
          : sample?.state === 'PARKED' ? 'Available · parked' : deliveredReturn ? 'Available'
          : sample?.state === 'SCANNING' && active?.status === 'RETURNING' ? taskStatusLabel(active.status)
          : typeof sample?.state === 'string' ? taskStatusLabel(sample.state) : 'Parked';
        return <li key={id}><div><strong>{id}</strong><span>{state}</span></div>
          {typeof battery === 'number' && <label className="fleet-charge" data-low={battery <= 20}>
            <span>{battery}% battery</span><meter min={0} max={100} low={20} value={battery} aria-label={`${id} battery`} />
          </label>}
          {active && <a href={`/tracking?task=${encodeURIComponent(active.task_id)}`}>{[active.task_id, active.flight_id].filter(Boolean).join(' · ')}</a>}
        </li>;
      })}
      {run && <li><div><strong>{hardwareTugId}</strong>
        <span>{run.event === 'READY' ? 'Available · parked' : run.status}</span></div>
        <a href={`/tracking?task=${encodeURIComponent(run.id)}`}>{run.id} · {run.flight}</a>
      </li>}
    </ul>
  </section>;
}

function TelemetryFreshness({ receivedAt, hasSamples }: { receivedAt?: string; hasSamples: boolean }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const age = receivedAt ? Math.max(0, now - Date.parse(receivedAt)) : undefined;
  const recent = age !== undefined && age < RECENT_TELEMETRY_MS;
  const label = age === undefined
    ? hasSamples ? 'Receipt time unavailable' : 'Waiting for telemetry'
    : recent ? 'Recent telemetry' : 'No recent telemetry';
  return <div className="telemetry-freshness" aria-label="Tug data freshness">
    <strong data-recent={recent}>{label}</strong>
    <span>Last tug update <Time value={receivedAt} /></span>
  </div>;
}

const pages = [
  ['/', 'Tasks overview', 'dashboard-icon'], ['/tracking', 'Live tracking', 'tracking-icon'],
  ['/alerts', 'Alerts', 'alerts-icon'], ['/analysis', 'Task analysis', 'analysis-icon'],
] as const;

function Dashboard() {
  const { traces, link, route, stream_id, can_dispatch, can_acknowledge } = useTraces();
  const [selectedId, setSelectedId] = useState(() => new URLSearchParams(window.location.search).get('task') ?? '');
  const path = window.location.pathname.replace(/\/$/, '') || '/';
  const page = pages.find(([url]) => url === path) ?? pages[0];
  const { data: hardware, disconnected } = useHardwareFleet();
  const fleet = useMemo(() => fleetRecords(hardware), [hardware]);
  const displayedRun = fleet.runs.find(run => run.id === hardware?.task?.id);
  const tasks = useMemo(() => [...readTasks(traces), ...fleet.tasks], [traces, fleet]);
  const alertHistory = useMemo(() => [...readAlertHistory(traces), ...fleet.alerts]
    .sort((a, b) => (b.at ?? '').localeCompare(a.at ?? '')), [traces, fleet]);
  const samples = useMemo(() => readRows(traces).sensors.sort((a, b) =>
    Date.parse(String(b.row.ts)) - Date.parse(String(a.row.ts))), [traces]);
  const outOfOperation = useOutOfOperation(samples, stream_id);
  const selected = tasks.find(task => task.task_id === selectedId);
  const rows = selected ? samples.filter(({ row }) => row.task_id === selected.task_id) : samples;
  const task = selected ?? tasks.find(task => task.task_id === rows[0]?.row.task_id);
  const focusedRun = selected ? fleet.runs.find(run => run.id === selected.task_id)
    : displayedRun && !['READY', 'PREPARING', 'READY_TO_START'].includes(displayedRun.event)
      && (!rows.length || Date.parse(displayedRun.updated_at ?? '') >=
        Date.parse(rows[0].row.received_at ?? String(rows[0].row.ts)))
      ? displayedRun : undefined;
  const lastSampleReceipt = samples.flatMap(({ row }) => row.received_at && Number.isFinite(Date.parse(row.received_at))
    ? [row.received_at] : []).reduce<string | undefined>((latest, value) =>
      !latest || Date.parse(value) > Date.parse(latest) ? value : latest, undefined);
  const latestReceipt = focusedRun?.updated_at ?? lastSampleReceipt;

  return <div className="app-shell operations-shell ground-workspace">
    <aside className="app-sidebar">
      <a className="identity" href="/" aria-label="TROLVYN home">
        <BrandLogo />
      </a>
      <nav className="page-nav" aria-label="Pages">
        {pages.map(([url, label, icon]) => <a key={url} href={url} aria-current={page[0] === url ? 'page' : undefined}>
          <span className={`nav-icon ${icon}`} aria-hidden="true"/>{label}
        </a>)}
      </nav>
    </aside>
    <header className="page-header">
      <span className="page-location">{page[1]}</span>
      <span className="connection" data-status={link} role="status">Connection · <span>{link}</span></span>
      <form method="post" action="/auth/logout"><button className="secondary-action">Sign out</button></form>
    </header>
    <main>
      {page[0] === '/' && <>
        <TasksOverview tasks={tasks} alerts={alertHistory} canDispatch={Boolean(can_dispatch)}
          controls={id => hardware?.task?.id === id
            ? <TugControls key={id} run={hardware.task} disconnected={disconnected} /> : null} />
      </>}
      {page[0] === '/alerts' && <AlertsPage tasks={tasks} alerts={alertHistory} canAcknowledge={Boolean(can_acknowledge)} />}
      {page[0] === '/analysis' && <TaskAnalysis tasks={tasks} alertHistory={alertHistory} />}
      {page[0] === '/tracking' && <>
        <header className="workspace-title">
          <div><h1>Live tracking</h1><p>Follow tug movement, stand routes, and fleet availability.</p></div>
          <label className="task-picker">Route view
            <select value={selected?.task_id ?? ''} onChange={event => setSelectedId(event.target.value)}>
              <option value="">Follow live tug</option>
              {tasks.map(item => <option key={item.task_id} value={item.task_id}>
                {item.task_id} · {item.flight_id ?? item.uld_id ?? 'Flight task'} · {item.tug_id ?? 'Waiting for tug'}
              </option>)}
            </select>
          </label>
        </header>
        <div className="airside">
          <RouteMap key={stream_id} route={route} rows={samples} task={task} tasks={tasks}
            selectedTaskId={selected?.task_id} outOfOperation={outOfOperation}
            hardware={focusedRun ?? displayedRun} focusHardware={Boolean(focusedRun)} />
          <div className="route-sidebar">
            <TugStatus samples={samples} tasks={tasks} outOfOperation={outOfOperation} run={displayedRun} />
            {focusedRun && hardware?.task?.id === focusedRun.id &&
              <TugControls key={focusedRun.id} run={focusedRun} disconnected={disconnected} />}
            <section className="task-card">
              <TelemetryFreshness receivedAt={latestReceipt} hasSamples={Boolean(focusedRun) || samples.length > 0} />
            </section>
            {selected && <button type="button" className="secondary-action" onClick={() => setSelectedId('')}>Follow live</button>}
          </div>
        </div>
      </>}
    </main>
  </div>;
}

const entry = window.location.pathname.replace(/\/$/, '');
createRoot(document.getElementById('root')!).render(
  entry === '/signin' ? <SignIn /> : entry === '/admin' ? <AdminDispatch /> : <Dashboard />
);
import { fleetRecords, hardwareTugId, TugControls, useHardwareFleet, type FleetRun } from './PhysicalDemo';
