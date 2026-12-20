import { useEffect, useState } from 'react';
import type { RecordedAlert, Task } from './replay';

export const hardwareTugId = 'T04';
const stopped = ['OBSTACLE_STOP', 'SENSOR_STOP', 'LINK_STOP', 'OPERATOR_STOP'];

export type FleetRun = {
  id: string; flight: string; uld: string; collection: string; stand: string;
  event: string; status: string; progress?: string; outcome?: string; etd?: string;
  updated_at?: string; outcome_at?: string; cancel_pending: boolean; timeline?: string[];
  alerts?: { seq: number; code: string; at: string; distance_mm?: number | null; resolved_at?: string;
    acknowledged_at?: string; acknowledged_by?: string }[];
};
type Status = { task: FleetRun | null; history?: FleetRun[] };

export function useHardwareFleet() {
  const [data, setData] = useState<Status>();
  const [disconnected, setDisconnected] = useState(false);
  useEffect(() => {
    const abort = new AbortController();
    let timer: number | undefined;
    async function load() {
      try {
        const response = await fetch('/api/physical', { signal: abort.signal });
        if (response.status === 404) return;
        if (!response.ok) throw new Error();
        const next: Status = await response.json();
        if (!abort.signal.aborted) {
          setData(next);
          setDisconnected(false);
        }
      } catch {
        if (!abort.signal.aborted) setDisconnected(true);
      }
      if (!abort.signal.aborted) timer = window.setTimeout(load, 1000);
    }
    void load();
    return () => { abort.abort(); window.clearTimeout(timer); };
  }, []);
  return { data, disconnected };
}

export function fleetRecords(data?: Status) {
  const runs = [...(data?.task ? [data.task] : []), ...(data?.history ?? [])];
  const assigned = runs.filter(run => !['PREPARING', 'READY_TO_START'].includes(run.event)
    || run.alerts?.some(alert => alert.code === 'TUG_READY_TIMEOUT'));
  const tasks: Task[] = assigned.map(run => {
    const labels: Record<string, string> = {
      '': 'PLANNED', TASK_ACCEPTED: 'ACKNOWLEDGED', TO_PICKUP: 'TO_PICKUP',
      AT_COLLECTION: 'LOADING', TO_STAND: 'TO_STAND', AT_STAND: 'UNLOADING',
      COMPLETE: 'DONE', CANCELED: 'CANCELED', ENCODER_FAULT: 'FAULT', PREPARING: 'BLOCKED',
      READY_TO_START: 'BLOCKED',
    };
    const phase = run.event === 'READY' ? run.outcome ?? 'COMPLETE' : run.event;
    return {
      task_id: run.id, flight_id: run.flight, uld_id: run.uld, stand: run.stand, collection: run.collection,
      operation: 'DEPARTURE', tug_id: hardwareTugId, etd: run.etd,
      status: stopped.includes(phase) ? 'BLOCKED' : labels[phase] ?? 'PLANNED',
      updated_at: run.updated_at ?? '', recorded_at: run.outcome_at ?? run.updated_at,
      alerts: run.alerts?.length ?? 0, latest_alert: run.alerts?.at(-1)?.code,
      status_detail: run.event === 'READY' ? undefined : run.status, timeline: run.timeline,
    };
  });
  const alerts: RecordedAlert[] = runs.flatMap(run => (run.alerts ?? []).map(alert => ({
    seq: alert.seq, code: alert.code, taskId: run.id, at: alert.at, resolvedAt: alert.resolved_at,
    acknowledgedAt: alert.acknowledged_at, acknowledgedBy: alert.acknowledged_by,
    physical: true, distanceMm: alert.distance_mm ?? undefined,
  })));
  return { tasks, alerts, runs };
}

export function TugControls({ run, disconnected }: { run: FleetRun; disconnected: boolean }) {
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function control(action: string) {
    setBusy(true);
    setError('');
    try {
      const response = await fetch('/api/physical', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, task_id: run.id }),
      });
      if (!response.ok) throw new Error((await response.json()).error ?? 'Request could not be confirmed.');
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Request could not be confirmed.');
    } finally {
      setBusy(false);
    }
  }

  const phase = run.event;
  return <>
    {disconnected && <p role="alert">Tug updates unavailable. Use the motor cutoff if the tug needs to stop.</p>}
    <div className="inline-actions">
      {!['CANCELED', 'COMPLETE', 'READY'].includes(phase) &&
        <button className="secondary-action" disabled={busy} onClick={() => void control('cancel')}>
          {run.cancel_pending ? 'Retry cancel' : 'Cancel task'}
        </button>}
      {stopped.includes(phase) && !run.cancel_pending &&
        <button className="primary-action" disabled={busy} onClick={() => void control('resume')}>Resume</button>}
      {['CANCELED', 'COMPLETE', 'ENCODER_FAULT'].includes(phase) && !run.cancel_pending &&
        <button className="secondary-action" disabled={busy} onClick={() => void control('reset')}>
          Confirm tug is back at the start
        </button>}
    </div>
    {error && <p role="alert">{error}</p>}
  </>;
}

export function FleetRoute({ run }: { run: FleetRun }) {
  const positions: Record<string, number> = { AT_COLLECTION: 300, TO_STAND: 300, AT_STAND: 515 };
  const x = run.event === 'READY' ? 85 : positions[run.progress ?? ''] ?? 85;
  const blocked = stopped.includes(run.event);
  return <section className="route-card" aria-labelledby="fleet-route-title">
    <header className="route-header"><div><h2 id="fleet-route-title">Airside route</h2>
      <p className="route-activity" data-state={blocked ? 'BLOCKED' : undefined}>{hardwareTugId} · {run.status}</p>
    </div><span className="route-view-mode" data-selected="true">{run.id} · {run.flight}</span></header>
    <svg className="airside-map" viewBox="0 0 600 245" role="img" aria-label={'Last confirmed position of ' + hardwareTugId}>
      <rect width="600" height="245" className="apron-surface"/>
      <path className="airside-route" data-destination={run.stand} d="M85 125H515"/>
      {[[85, 'Tug stand'], [300, run.collection], [515, run.stand]].map(([point, label]) =>
        <g key={point} className="aircraft-stand" data-active={point === 515} transform={`translate(${point} 65)`}>
          <rect className="stand-pad" x="-48" width="96" height="36" rx="7"/>
          <text className="map-label" textAnchor="middle" y="23">{label}</text>
        </g>)}
      <g transform={`translate(${x} 126)`}>
        <rect x="-14" y="-10" width="28" height="20" rx="5" fill={blocked ? '#a01829' : '#184c94'} stroke="white"/>
        <text className="map-label" textAnchor="middle" y="32">{hardwareTugId} · {run.id}</text>
      </g>
    </svg>
    <footer className="route-legend">Last confirmed position · updates at route milestones</footer>
  </section>;
}
