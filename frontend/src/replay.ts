import { useEffect, useState } from 'react';

export const tugIds = ['T01', 'T02', 'T03'] as const;

export const flightFields = ['case_id', 'flight_id', 'operation', 'etd', 'stand', 'collection',
  'uld_id', 'uld_uid', 'priority', 'uld_ready'] as const;
export const sensorFields = ['case_id', 'ts', 'tug_id', 'task_id', 'state', 'enc_l', 'enc_r',
  'dist_mm', 'obstacle_mm', 'rfid_uid', 'uld_match', 'alert_code'] as const;
export type Flight = Record<typeof flightFields[number], string>;
type Value = string | number | boolean | null;
export type Telemetry = Record<typeof sensorFields[number], Value> & { battery_pct?: number; demo_handoff?: boolean };
type Trace = { seq: number; trace_id?: string; from: string; to: string; ts: string; received_at?: string; payload: unknown };
type TaskStatus = {
  task_id: string; flight_id?: string; tug_id?: string; uld_id?: string; uld_uid?: string;
  operation?: string;
  priority?: string; collection?: string; stand?: string; etd?: string; status: string;
  cancel_reason?: string; operator_until?: string; automatic_requested?: boolean; failed_tugs?: string[];
};
export type Task = TaskStatus & {
  case_id?: string; updated_at: string; recorded_at?: string; alerts: number; latest_alert?: string;
  status_detail?: string; timeline?: string[];
};
export type RecordedAlert = {
  seq: number; traceId?: string; taskId: string; code: string; at?: string;
  acknowledgedAt?: string; acknowledgedBy?: string; resolvedAt?: string;
  physical?: boolean; distanceMm?: number; detail?: string;
};
export type Route = {
  steps: { leg: string; dist_mm: string; turn_deg: string }[];
  positive_turn_direction: string;
};
type Snapshot = { stream_id: string; traces: Trace[]; route?: Route; can_acknowledge?: boolean; can_dispatch?: boolean };
type Link = 'Connecting' | 'Live' | 'Polling' | 'Offline';

export function useTraces() {
  const [snapshot, setSnapshot] = useState<Snapshot>({ stream_id: '', traces: [] });
  const [link, setLink] = useState<Link>('Connecting');
  useEffect(() => {
    let socket: WebSocket | undefined;
    let stopped = false;
    let poll: number | undefined;
    let reconnect: number | undefined;
    const merge = (next: Snapshot) => setSnapshot(previous => {
      if (next.stream_id !== previous.stream_id) return next;
      const pending = next.traces.filter(trace => trace.seq > (previous.traces.at(-1)?.seq ?? 0));
      return pending.length ? { ...next, traces: [...previous.traces, ...pending] } : previous;
    });
    const fetchTraces = async () => {
      try {
        const response = await fetch('/api/traces');
        if (!response.ok) throw new Error('Trace endpoint unavailable');
        const next: Snapshot = await response.json();
        if (!stopped && socket?.readyState !== WebSocket.OPEN) {
          merge(next);
          setLink('Polling');
        }
      } catch {
        if (!stopped && socket?.readyState !== WebSocket.OPEN) setLink('Offline');
      }
    };
    function connect() {
      socket = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/live`);
      socket.onopen = () => {
        setLink('Live');
        window.clearInterval(poll);
      };
      socket.onmessage = event => merge(JSON.parse(event.data) as Snapshot);
      socket.onclose = () => {
        if (stopped) return;
        window.clearInterval(poll);
        void fetchTraces();
        poll = window.setInterval(fetchTraces, 1000);
        reconnect = window.setTimeout(connect, 2500);
      };
    }
    connect();
    return () => {
      stopped = true;
      socket?.close();
      window.clearInterval(poll);
      window.clearTimeout(reconnect);
    };
  }, []);
  return { ...snapshot, link };
}

export function readRows(traces: Trace[]) {
  const flights = new Map<string, { seq: number; row: Flight }>();
  const sensors: { seq: number; row: Telemetry & { received_at: string | null } }[] = [];
  for (const trace of traces) {
    if (trace.to === 'Flights') {
      const row = trace.payload as Flight;
      const key = JSON.stringify([row.case_id, row.uld_id]);
      flights.delete(key);
      flights.set(key, { seq: trace.seq, row });
    } else if (trace.to === 'Telemetry') {
      sensors.push({ seq: trace.seq, row: { ...trace.payload as Telemetry, received_at: trace.received_at ?? null } });
    }
  }
  return { flights: Array.from(flights.values()).reverse(), sensors: sensors.reverse() };
}

function receiptTimes(traces: Trace[]) {
  const receipts = new Map<string, string | undefined>();
  for (const trace of traces) {
    if (trace.to === 'Telemetry' && trace.trace_id) receipts.set(trace.trace_id, trace.received_at);
  }
  return (trace: Trace) => trace.trace_id && receipts.has(trace.trace_id) ? receipts.get(trace.trace_id) : trace.ts;
}

export function readAlertHistory(traces: Trace[]): RecordedAlert[] {
  const recordedTime = receiptTimes(traces);
  const acknowledgments = new Map<string, { at: string; by?: string }>();
  const samples = new Map<Value, Telemetry[]>();
  const expectedTags = new Map<string, string>();
  for (const trace of traces) {
    if (trace.to === 'Alert acknowledgment') {
      const row = trace.payload as { alert_seq: number; alert_trace_id: string; acknowledged_at: string; acknowledged_by?: string };
      acknowledgments.set(`${row.alert_seq}:${row.alert_trace_id}`, { at: row.acknowledged_at, by: row.acknowledged_by });
    } else if (trace.to === 'Telemetry') {
      const row = trace.payload as Telemetry;
      const tugSamples = samples.get(row.tug_id) ?? [];
      tugSamples.push(row);
      samples.set(row.tug_id, tugSamples);
    } else if (trace.to === 'Tasks') {
      const row = trace.payload as TaskStatus;
      if (row.uld_uid) expectedTags.set(row.task_id, row.uld_uid.toUpperCase());
    }
  }
  for (const events of samples.values()) events.sort((a, b) => Date.parse(String(a.ts)) - Date.parse(String(b.ts)));
  return traces.flatMap(trace => {
    if (trace.to !== 'Alerts') return [];
    const row = trace.payload as Telemetry & { task_id: string; detected_alert_code?: string };
    if (!row.task_id || !row.detected_alert_code) return [];
    const code = row.detected_alert_code;
    const expected = expectedTags.get(row.task_id);
    const recovery = samples.get(row.tug_id)?.find(sample => {
      if (!(Date.parse(String(sample.ts)) > Date.parse(String(row.ts ?? trace.ts)))) return false;
      if (code === 'ENCODER_L_FAULT') return ['PARKED', 'TO_PICKUP', 'SCANNING', 'TO_STAND', 'TO_BHS', 'DONE'].includes(String(sample.state));
      if (sample.task_id !== row.task_id) return false;
      if (code === 'OBSTACLE') return ['TO_STAND', 'TO_BHS', 'UNLOADING', 'DONE'].includes(String(sample.state))
        && (sample.obstacle_mm === null || Number(sample.obstacle_mm) >= 150);
      return ['ULD_MISMATCH', 'ULD_MISSING', 'RFID_FLAG_DISAGREEMENT'].includes(code)
        && sample.state === 'SCANNING' && sample.uld_match === true
        && Boolean(expected && String(sample.rfid_uid).toUpperCase() === expected);
    });
    const acknowledgment = acknowledgments.get(`${trace.seq}:${trace.trace_id}`);
    return [{ seq: trace.seq, traceId: trace.trace_id, taskId: row.task_id, code, at: recordedTime(trace),
      acknowledgedAt: acknowledgment?.at, acknowledgedBy: acknowledgment?.by,
      resolvedAt: recovery ? String(recovery.ts) : undefined }];
  }).sort((a, b) => (b.at ? Date.parse(b.at) : -Infinity) - (a.at ? Date.parse(a.at) : -Infinity) || b.seq - a.seq);
}

export function readTasks(traces: Trace[]) {
  const recordedTime = receiptTimes(traces);
  const tasks = new Map<string, Task>();
  const flights = new Map<string, Flight>();
  const alerts = new Map<string, { count: number; code: string; ts: string }>();
  for (const trace of traces) {
    if (trace.to === 'Flights') {
      const row = trace.payload as Flight;
      flights.set(JSON.stringify([row.flight_id, row.uld_id]), row);
    } else if (trace.to === 'Tasks') {
      const row = trace.payload as TaskStatus;
      if (typeof row.task_id !== 'string' || typeof row.status !== 'string') continue;
      tasks.set(row.task_id, { ...tasks.get(row.task_id), ...row, updated_at: trace.ts,
        recorded_at: recordedTime(trace), alerts: 0 });
    } else if (trace.to === 'Alerts') {
      const row = trace.payload as { task_id: string; detected_alert_code: string };
      if (!row.task_id || !row.detected_alert_code) continue;
      const previous = alerts.get(row.task_id);
      const latest = previous && Date.parse(previous.ts) > Date.parse(trace.ts)
        ? previous : { code: row.detected_alert_code, ts: trace.ts };
      alerts.set(row.task_id, { ...latest, count: (previous?.count ?? 0) + 1 });
    }
  }
  return [...tasks.values()].sort((a, b) => a.task_id.localeCompare(b.task_id)).map(task => {
    const alert = alerts.get(task.task_id);
    const flight = flights.get(JSON.stringify([task.flight_id, task.uld_id]));
    return { ...task, operation: task.operation ?? flight?.operation, case_id: flight?.case_id,
      alerts: alert?.count ?? 0, latest_alert: alert?.code };
  });
}
