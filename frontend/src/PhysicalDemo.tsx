import { useEffect, useState } from 'react';
import type { RecordedAlert, Task } from './replay';

export const hardwareTugId = 'T04';
const stopped = ['OBSTACLE_STOP', 'SENSOR_STOP', 'LINK_STOP', 'OPERATOR_STOP'];

export type FleetRun = {
  id: string; flight: string; uld: string; collection: string; stand: string;
  event: string; status: string; progress?: string; outcome?: string; etd?: string;
  route?: { pickup_mm: number; pause_ms: number; delivery_mm: number };
  returning?: boolean; delivered_at?: string; updated_at?: string; outcome_at?: string; cancel_pending: boolean; timeline?: string[];
  alerts?: { seq: number; code: string; at: string; detail?: string; distance_mm?: number | null; resolved_at?: string;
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

export function taskDeliveryReached(run: FleetRun) {
  return run.progress === 'AT_STAND' || run.outcome === 'COMPLETE' || run.event === 'COMPLETE';
}

function taskOnly(run: FleetRun): FleetRun {
  if (!taskDeliveryReached(run)) return run;
  const cutoff = run.delivered_at ?? run.outcome_at;
  const timeline = run.timeline ?? [];
  const arrival = timeline.indexOf('Unloading (simulated)');
  const unloading = run.event === 'AT_STAND';
  return {
    ...run,
    event: unloading ? 'AT_STAND' : 'COMPLETE',
    status: unloading ? 'Unloading' : 'Delivered',
    updated_at: cutoff,
    timeline: [
      ...(arrival >= 0 ? timeline.slice(0, arrival + 1) : []),
      ...(!unloading ? ['Delivered'] : []),
    ],
    alerts: run.alerts?.filter(alert => cutoff ? alert.at <= cutoff : unloading),
  };
}

export function fleetRecords(data?: Status) {
  const runs = [...(data?.task ? [data.task] : []), ...(data?.history ?? [])].map(taskOnly);
  const assigned = runs.filter(run => !['PREPARING', 'READY_TO_START'].includes(run.event)
    || Boolean(run.alerts?.length));
  const tasks: Task[] = assigned.map(run => {
    const labels: Record<string, string> = {
      '': 'PLANNED', TASK_ACCEPTED: 'ACKNOWLEDGED', TO_PICKUP: 'TO_PICKUP',
      AT_COLLECTION: 'LOADING', TO_STAND: 'TO_STAND', AT_STAND: 'UNLOADING',
      COMPLETE: 'DONE', CANCELED: 'CANCELED', ENCODER_FAULT: 'FAULT', PREPARING: 'BLOCKED',
      READY_TO_START: 'BLOCKED', START_REJECTED: 'FAULT',
    };
    const phase = run.outcome === 'COMPLETE' || run.event === 'READY' ? run.outcome ?? 'COMPLETE' : run.event;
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
    physical: true,
    detail: alert.detail ?? (alert.code === 'ENCODER_L_FAULT' ? 'Encoder stopped counting · side unknown' : undefined),
    distanceMm: alert.distance_mm ?? undefined,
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

  if (taskDeliveryReached(run)) return null;
  const phase = run.event;
  return <>
    {disconnected && <p role="alert">Tug updates unavailable. Use the motor cutoff if the tug needs to stop.</p>}
    <div className="inline-actions">
      {(!['CANCELED', 'COMPLETE', 'READY', 'START_REJECTED'].includes(phase) || run.returning) &&
        <button className="secondary-action" disabled={busy} onClick={() => void control('cancel')}>
          {run.cancel_pending ? 'Retry cancel' : 'Cancel task'}
        </button>}
      {stopped.includes(phase) && !run.cancel_pending &&
        <button className="primary-action" disabled={busy} onClick={() => void control('resume')}>Resume</button>}
    </div>
    {error && <p role="alert">{error}</p>}
  </>;
}
