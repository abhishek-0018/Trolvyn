import { useLayoutEffect, useRef, useEffect, type CSSProperties } from 'react';
import { hardwareTugId, type FleetRun } from './PhysicalDemo';
import { taskStatusLabel } from './TaskAnalysis';
import { tugIds, type Route, type Task, type Telemetry } from './replay';

type Point = { x: number; y: number; heading: number };
const home: Point = { x: 154, y: 279, heading: -90 };
const scale = 0.27;
const charger: Point = { x: 263, y: 357, heading: 0 };
const rackSlots = [60, 93, 126];
const standRows: Record<string, number> = { A1: 53, A2: 149, A3: 230 };

function advance(point: Point, mm: number, heading = point.heading): Point {
  const radians = heading * Math.PI / 180;
  return { x: point.x + Math.cos(radians) * mm * scale,
    y: point.y + Math.sin(radians) * mm * scale, heading };
}

function routePoints(origin: Point, steps: Route['steps'], direction: number, distance = Infinity) {
  const points = [origin];
  let remaining = distance;
  for (const step of steps) {
    const length = Number(step.dist_mm);
    const previous = points[points.length - 1];
    points.push(advance(previous, Math.min(remaining, length), previous.heading + direction * Number(step.turn_deg)));
    remaining -= length;
    if (remaining <= 0) break;
  }
  return points;
}

function Container({ x = 0, y = 0 }: { x?: number; y?: number }) {
  return <g transform={`translate(${x} ${y})`}>
    <path d="M-9 7v-11l4-5H6l4 5V7Z" fill="#e0ac54" stroke="#754710" strokeWidth="1.3"/>
    <path d="M-5-3h11M-5 1h11" stroke="#754710" strokeWidth="1"/>
  </g>;
}

function Stand({ id, x, y, active, arrival }: { id: string; x: number; y: number; active: boolean; arrival?: boolean }) {
  return <g className="aircraft-stand" data-active={active} data-stand={id} transform={`translate(${x} ${y})`}>
    <rect className="stand-pad" width="154" height="59" rx="8" />
    <path transform="translate(58 4) scale(.69)" d="M99 11c4 2 6 7 6 13v14l22 16v5l-22-7v18l8 8v4l-14-3-14 3v-4l8-8V52l-22 7v-5l22-16V24c0-6 2-11 6-13Z"/>
    <text x="12" y="27" className="stand-id">{id}</text>
    <text x="12" y="44" className="map-caption">{active ? arrival ? 'PICKUP' : 'DESTINATION' : 'AIRCRAFT STAND'}</text>
  </g>;
}

type Sample = { seq: number; row: Telemetry };
type MapProps = { hardware?: FleetRun; focusHardware?: boolean; route?: Route; rows: Sample[]; task?: Task; tasks?: Task[]; selectedTaskId?: string;
  outOfOperation?: Set<string> };
type Motion = { points: Point[]; distance: number };

function routeLayout(route: Route | undefined, destination: string | undefined, pickupOverride?: Point) {
  const steps = route?.steps ?? [];
  const direction = route?.positive_turn_direction === 'counterclockwise' ? -1 : 1;
  const pickupSteps = steps.filter(step => step.leg === 'PICKUP');
  const standSteps = steps.filter(step => step.leg === (destination && destination !== 'A1' ? `STAND_${destination}` : 'STAND'));
  const pickupPath = routePoints(home, pickupSteps, direction);
  const pickup = pickupOverride ?? pickupPath.at(-1)!;
  const standPath = routePoints(pickup, standSteps, direction);
  const stand = standPath.at(-1)!;
  const junction = standPath[1];
  // Keep movement tied to configured millimetres while lining up the drawn docking points.
  const project = (point: Point) => {
    if (!junction || stand.x <= junction.x) return point;
    const dockY = standRows[destination ?? 'A1'] + 63;
    const progress = Math.min(1, Math.max(0, (point.x - pickup.x) / (junction.x - pickup.x)));
    const x = point.x <= junction.x ? point.x
      : junction.x + (point.x - junction.x) * (508 - junction.x) / (stand.x - junction.x);
    return { ...point, x, y: point.y + (dockY - stand.y) * progress };
  };
  return { pickup, stand, standPath, project, outbound: [...pickupPath.slice(0, -1), ...standPath],
    pickupLength: pickupSteps.reduce((total, step) => total + Number(step.dist_mm), 0) };
}

function partialPath(points: Point[], mm: number) {
  let left = mm * scale;
  const path = [points[0]];
  for (let index = 1; index < points.length && left > 0; index++) {
    const from = points[index - 1];
    const to = points[index];
    const length = Math.hypot(to.x - from.x, to.y - from.y);
    if (!length) continue;
    const heading = Math.atan2(to.y - from.y, to.x - from.x) * 180 / Math.PI;
    path.push(advance(from, Math.min(left, length) / scale, heading));
    left -= length;
  }
  return path;
}

function track(route: Route | undefined, rows: Sample[], task?: Task, parking: Point = home) {
  const latest = rows[0];
  const tug = latest?.row;
  const recent = rows.filter(({ row }) => row.task_id === tug?.task_id && row.tug_id === tug?.tug_id);
  const moving = recent.find(({ row }) => row.state !== 'FAULT')?.row;
  const state = String(tug?.state ?? '');
  const movement = String(moving?.state ?? '');
  const missingReturn = tug?.case_id === 'ULD_MISSING' && (movement === 'RETURNING'
    || (state === 'SCANNING' && (tug.alert_code === 'ULD_MISSING' || task?.status === 'RETURNING')));
  const distance = Number(moving?.dist_mm ?? 0);
  const arrival = task?.operation === 'ARRIVAL';
  const returningAvailable = (state === 'DONE' || state === 'RETURNING') &&
    recent.some(({ row }) => row.state === 'DONE');
  const scan = recent.find(({ row }) => row.state === 'SCANNING')?.row;
  const initial = routeLayout(route, task?.stand);
  const pickup = scan && !arrival ? advance(initial.pickup, Number(scan.dist_mm) - initial.pickupLength) : initial.pickup;
  const layout = routeLayout(route, task?.stand, pickup);
  const { stand, standPath, outbound, project } = layout;
  const dock = project(stand);
  const rackSlot = rackSlots.reduce((closest, y) => Math.abs(y - pickup.y) < Math.abs(closest - pickup.y) ? y : closest);
  const drop = arrival ? { ...pickup, x: 103, y: rackSlot } : { ...dock, x: dock.x + 24 };
  const chargingPath = [parking, { ...parking, y: charger.y }, charger];
  let points = [parking];
  let segment = 'park';
  if (['TO_CHARGE', 'CHARGING'].includes(movement)) {
    segment = 'charger';
    points = chargingPath;
  } else if (movement === 'PARKED' && tug?.case_id === 'ULD_MISSING') {
    points = [parking];
  } else if (movement === 'TO_PARK' || movement === 'PARKED') {
    segment = 'park-from-charge';
    points = [...chargingPath].reverse();
  } else if (movement === 'DONE') {
    segment = 'return';
    points = arrival ? [pickup, home, parking] : [...standPath].reverse().concat(home, parking);
  } else if (missingReturn) {
    segment = 'missing-return';
    points = [pickup, home, parking];
  } else if (movement === 'SCANNING' && arrival) {
    segment = 'approach';
    points = outbound;
  } else if (['TO_PICKUP', 'SCANNING'].includes(movement)) {
    segment = 'approach';
    points = arrival ? partialPath(outbound, distance) : [home, advance(home, distance)];
  } else if (movement === 'RETURNING') {
    segment = returningAvailable ? 'return' : 'rejected';
    const path = returningAvailable && !arrival ? [...standPath].reverse().concat(home, parking)
      : [pickup, home, parking];
    points = returningAvailable || tug?.case_id === 'ULD_MISSING' ? path : partialPath(path, distance);
  } else if (['TO_STAND', 'TO_BHS', 'BLOCKED', 'UNLOADING'].includes(movement)) {
    segment = 'haul';
    const delivery = arrival ? [...standPath].reverse() : standPath;
    points = movement === 'UNLOADING' ? delivery : partialPath(delivery, distance);
  }
  if (['return', 'approach', 'haul'].includes(segment)) {
    points = points.map(point => point === home || point === parking ? point : project(point));
  }
  const endpoint = points.at(-1)!;
  const preceding = points.slice(0, -1).reverse().find(point => point.x !== endpoint.x || point.y !== endpoint.y);
  const position = preceding
    ? { ...endpoint, heading: Math.atan2(endpoint.y - preceding.y, endpoint.x - preceding.x) * 180 / Math.PI }
    : endpoint;
  const loading = state === 'SCANNING' && tug?.uld_match === true;
  const unloading = state === 'UNLOADING';
  const cargo = recent.find(({ row }) => (row.state === 'SCANNING' && row.uld_match === true)
    || row.state === 'UNLOADING' || row.state === 'DONE');
  const carrying = ['TO_STAND', 'TO_BHS', 'BLOCKED', 'FAULT'].includes(state) && cargo?.row.state === 'SCANNING';
  const delivered = returningAvailable || (recent.some(({ row }) => row.state === 'DONE') &&
    ['TO_CHARGE','CHARGING','TO_PARK','PARKED'].includes(state));
  const source = arrival ? { ...dock, x: dock.x + 24 } : { x: 103, y: rackSlot };
  const cargoStyle = {
    '--cargo-x': `${(loading ? source.x : drop.x) - position.x}px`,
    '--cargo-y': `${(loading ? source.y : drop.y) - position.y}px`,
  } as CSSProperties;
  return { latest, tug, position, points, segment, state, distance, loading, unloading, carrying, delivered,
    cargoStyle, drop, pickup, scan, rackSlot, arrival, returningAvailable, missingReturn };
}

function motionPoints(previous: Motion, next: Motion) {
  let travelled = 0;
  return next.points.slice(0, -1).filter((point, index) => {
    if (index) travelled += Math.hypot(point.x - next.points[index - 1].x, point.y - next.points[index - 1].y);
    return travelled > previous.distance;
  });
}

function TugVehicle({ id, movement, taskId }: { id: string; movement: ReturnType<typeof track>; taskId?: string }) {
  const { latest, position, points, segment, state, distance, loading, unloading, carrying, cargoStyle } = movement;
  const ref = useRef<SVGGElement>(null);
  const running = useRef<Animation | null>(null);
  const previous = useRef<{ position: Point; segment: string; motion: Motion; taskId?: unknown } | null>(null);
  useLayoutEffect(() => () => running.current?.cancel(), []);
  const travelled = points.reduce((sum, point, i) => i ? sum + Math.hypot(point.x - points[i-1].x, point.y - points[i-1].y) : sum, 0);
  useLayoutEffect(() => {
    const before = previous.current;
    const motion = { points, distance: travelled };
    const taskId = latest?.row.task_id;
    previous.current = { position, segment, motion, taskId };
    const marker = ref.current;
    if (!before || !marker || window.matchMedia('(prefers-reduced-motion: reduce)').matches ||
        (before.position.x === position.x && before.position.y === position.y)) return;
    const interrupted = running.current?.playState === 'running' && marker;
    const current = interrupted ? new DOMMatrixReadOnly(getComputedStyle(marker).transform) : null;
    running.current?.cancel();
    const reassigned = before.taskId !== taskId;
    const via = reassigned && before.segment === 'return' ? [] :
      before.segment === segment && !reassigned ? motionPoints(before.motion, motion) :
      ['approach', 'haul', 'return', 'charger', 'park-from-charge'].includes(segment) ? points.slice(0, -1) : [];
    const route = [current ? { ...before.position, x: current.e, y: current.f } : before.position, ...via, position];
    const distances = [0];
    for (let i = 1; i < route.length; i++) {
      distances.push(distances[i-1] + Math.hypot(route[i].x - route[i-1].x, route[i].y - route[i-1].y));
    }
    const total = distances.at(-1)!;
    if (!total) return;
    running.current = marker.animate(route.map((point, i) => ({
      transform: `translate(${point.x}px, ${point.y}px)`, offset: distances[i] / total,
    })), { duration: segment === 'missing-return' ? 2800
      : segment === 'return' ? latest?.row.demo_handoff ? 9500 : Math.min(920, Math.max(260, total * 1.8))
      : Math.min(1400, Math.max(360, total * 3)), easing: 'ease-in-out' });
  }, [latest?.seq, segment, position.x, position.y]);
  const color = id === 'T01' ? '#184c94' : id === 'T02' ? '#177866' : '#734395';
  const label = taskId ? `${id} · ${taskId}` : id;
  const labelWidth = taskId ? Math.max(76, label.length * 6) : 28;
  return <g data-fleet-lane={id}><g ref={ref} className="map-tug" data-tug={id} data-heading={position.heading}
    data-task={taskId} data-label-width={labelWidth}
    data-distance={distance} data-phase={loading ? 'loading' : unloading ? 'unloading' : carrying ? 'carrying' : 'travel'}
    style={{ transform: `translate(${position.x}px, ${position.y}px)` }} aria-label={`Tug ${label}`}>
    <g transform={`rotate(${position.heading})`}>
      <rect x="-13" y="-10" width="26" height="20" rx="5" fill={color} stroke="white" strokeWidth="1.5"/>
      <path d="M4-5h4l3 5-3 5H4Z" fill="#e5f4ff"/>
      <path d="M-9-11h5m-5 22h5M5-11h5m-5 22h5" stroke="#9fb9cc" strokeWidth="2"/>
    </g>
    <rect x={-labelWidth / 2} y="14" width={labelWidth} height="15" rx="4" fill={color} />
    <text className="tug-map-id" y="24.5" textAnchor="middle">{label}</text>
    {(loading || unloading || carrying) && <g key={loading || unloading ? latest?.seq : 'carrying'}
      className={loading ? 'uld-loading' : unloading ? 'uld-unloading' : undefined} style={cargoStyle}><Container/></g>}
    {state === 'CHARGING' && <circle className="charging-ring" r="20" />}
  </g></g>;
}

function useSeparateTugs(mapRef: React.RefObject<SVGSVGElement | null>) {
  useEffect(() => {
    let frame: number;
    function layout() {
      const placed: {x: number; y: number; width: number}[] = [];
      mapRef.current?.querySelectorAll<SVGGElement>('[data-fleet-lane]').forEach(lane => {
        const marker = lane.firstElementChild as SVGGElement;
        const position = new DOMMatrixReadOnly(getComputedStyle(marker).transform);
        const width = Number(marker.dataset.labelWidth);
        const angle = (Number(marker.dataset.heading) + 90) * Math.PI / 180;
        const offset = [0, 34, -34, 68, -68, 102, -102].map(distance => ({
          x: Math.cos(angle) * distance, y: Math.sin(angle) * distance,
        })).find(point => placed.every(other => {
          const dx = Math.abs(position.e + point.x - other.x);
          const dy = Math.abs(position.f + point.y - other.y);
          return Math.hypot(dx, dy) >= 34 && (dy >= 16 || dx >= (width + other.width) / 2 + 3);
        })) ?? { x: 0, y: 0 };
        lane.setAttribute('transform', `translate(${offset.x} ${offset.y})`);
        placed.push({x: position.e + offset.x, y: position.f + offset.y, width});
      });
      frame = requestAnimationFrame(layout);
    }
    frame = requestAnimationFrame(layout);
    return () => cancelAnimationFrame(frame);
  }, [mapRef]);
}

function HardwareMarker({ run }: { run?: FleetRun }) {
  const progress = run?.progress;
  const atStand = progress === 'AT_STAND';
  const atCollection = progress === 'AT_COLLECTION' || progress === 'TO_STAND';
  const [x, y] = atStand ? [450, 82] : atCollection ? [146, 93] : [217, 280];
  return <g data-fleet-lane={hardwareTugId}><g className="hardware-map-tug map-tug" data-tug={hardwareTugId}
    data-label-width={run ? (run.flight.length + 6) * 7 : 28} aria-label={`Tug ${hardwareTugId}`} style={{ transform: `translate(${x}px, ${y}px)` }}>
    <rect x="-14" y="-9" width="28" height="18" rx="5" fill="#116e83" stroke="white"/>
    <path d="M-7 5v-10h10l4 5v5Z" fill="#a4e7ed"/>
    <text className="map-label" textAnchor="middle" y="24">{hardwareTugId}{run && ` · ${run.flight}`}</text>
  </g></g>;
}

export function RouteMap({ route, rows, task, tasks = [], selectedTaskId, outOfOperation, hardware, focusHardware }: MapProps) {
  const mapRef = useRef<SVGSVGElement>(null);
  useSeparateTugs(mapRef);
  const focus = track(route, task ? rows.filter(({ row }) => row.task_id === task.task_id) : rows, task);
  const { state, tug, loading, unloading, carrying, delivered, position } = focus;
  const displayState = focus.missingReturn ? 'RETURNING' : state || task?.status;
  const destination = focusHardware ? hardware?.stand : task?.stand;
  const hardwareRoute = focusHardware ? hardware?.route : undefined;
  const unit = tug?.tug_id || task?.tug_id || 'T01';
  const stateLabel = focus.returningAvailable ? state === 'RETURNING' ? 'Available · returning to tug stand' : 'Available after delivery'
    : displayState ? taskStatusLabel(displayState) : 'Awaiting telemetry';
  const wrongUld = state === 'SCANNING' && Boolean(tug?.rfid_uid) && tug?.uld_match === false;
  const activity = displayState === 'TO_STAND' && destination ? `heading to ${focus.arrival ? 'baggage handling' : destination}`
    : stateLabel.charAt(0).toLowerCase() + stateLabel.slice(1);
  const vehicles = tugIds.map((id, i) => {
    const samples = rows.filter(({ row }) => row.tug_id === id);
    const assignment = tasks.find(item => item.task_id === samples[0]?.row.task_id);
    const motionState = String(samples[0]?.row.state ?? '');
    const taskId = assignment?.tug_id === id && !['DONE', 'FAULT', 'RETURNING', 'CANCELED'].includes(assignment.status)
      && ['TO_PICKUP', 'SCANNING', 'TO_STAND', 'TO_BHS', 'BLOCKED', 'UNLOADING'].includes(motionState)
      ? assignment.task_id : undefined;
    return { id, taskId, movement: track(route, samples, assignment ?? (id === unit ? task : undefined),
      { ...home, x: home.x + (i - 1) * 36 }) };
  });
  const blocked = !focusHardware && state === 'BLOCKED';
  const obstacle = advance(position, Number(tug?.obstacle_mm ?? 0));
  return <section className="route-card" id="tug-route" aria-labelledby="route-title">
    <header className="route-header">
      <div><h2 id="route-title">Airside route</h2>
        <p className="route-activity" data-state={displayState} data-available={focus.returningAvailable}
          data-mismatch={wrongUld} aria-live="polite">
          {focusHardware && hardware ? `${hardwareTugId} · ${hardware.status} · ${hardware.flight}` :
            `${unit} ${activity}${task?.flight_id ? ` · ${task.flight_id}` : ''}`}
        </p>
      </div>
      <span className="route-view-mode" data-selected={Boolean(selectedTaskId)}>
        {selectedTaskId ? `Selected task · ${selectedTaskId}` : 'Following live tug'}
      </span>
    </header>
    <svg ref={mapRef} viewBox="0 0 690 410" className="airside-map" data-selected={Boolean(selectedTaskId)} role="img"
      aria-label={`Tug routes between the parking area, baggage handling and stands A1, A2 and A3${destination
        ? focus.arrival ? `. Pickup at ${destination}, destination baggage handling` : `. Destination ${destination}` : ''}`}>
      <defs>
        <pattern id="apron-grid" width="26" height="26" patternUnits="userSpaceOnUse">
          <path className="apron-grid-line" d="M26 0H0v26" />
        </pattern>
      </defs>
      <rect className="apron-surface" width="690" height="410"/>
      <rect width="690" height="410" fill="url(#apron-grid)"/>
      <rect className="apron-boundary" x="9" y="9" width="672" height="392" rx="13"/>
      {route && <>
        {['A1','A2','A3'].sort((a, b) => Number(a === destination) - Number(b === destination)).map(id => {
          const layout = routeLayout(route, id, focus.pickup);
          const line = layout.outbound.map(layout.project).map(point => `${point.x},${point.y}`).join(' ');
          return <g key={id}><polyline className="apron-lane" points={line} />
            <polyline className={id === destination ? 'airside-route' : 'alternate-route'}
              data-destination={id === destination ? id : undefined} points={line} /></g>;
        })}
        <polyline className="alternate-route" points={`${home.x},${home.y} ${home.x},${charger.y} ${charger.x},${charger.y}`} />
      </>}
      <rect className="apron-zone baggage-zone" data-destination={Boolean(destination && focus.arrival)}
        x="72" y="36" width="62" height="122" rx="9"/>
      {rackSlots.map(y => <g key={y}><rect className="apron-rack" x="83" y={y - 13} width="40" height="25" rx="4"/>
        {!(!focus.arrival && focus.scan?.uld_match === true && y === focus.rackSlot) && <Container x={103} y={y}/>}</g>)}
      <text x="72" y="24" className="map-label">Baggage handling</text>
      <text x="72" y="178" className="map-caption">BHS01 · ULD racks</text>
      <rect className="apron-zone" x="96" y="252" width="116" height="54" rx="8"/>
      <path className="apron-bays" d="M135 258v35m37-35v35" />
      <text x="200" y="309" className="map-label">Tug stand area</text>
      <text x="200" y="324" className="map-caption">Start and return</text>
      {Object.entries(standRows).map(([id, y]) =>
        <Stand key={id} id={id} x={470} y={y} active={destination === id} arrival={focus.arrival} />)}
      <rect className="charger-pad" x="230" y="332" width="70" height="48" rx="9" />
      <text x="24" y="362" className="map-label">Charging station</text>

      <path d="M217 280H146V93H450L470 82" className={focusHardware ? 'airside-route' : 'alternate-route'}
        data-destination={focusHardware ? 'A1' : undefined}/>
      <HardwareMarker run={hardware} />
      {vehicles.filter(({id}) => !outOfOperation?.has(id)).map(({id,movement,taskId}) =>
        <TugVehicle key={id} id={id} movement={movement} taskId={taskId}/>)}
      {vehicles.filter(({id,movement}) => movement.delivered && (!selectedTaskId || id === unit)).map(({id,movement}) =>
        <Container key={id} x={movement.drop.x} y={movement.drop.y}/>)}
      {blocked && <g transform={`translate(${obstacle.x} ${obstacle.y})`} aria-label="Obstacle">
        <circle r="13" fill="#ffe8c8" stroke="#ac5719"/><path d="M0-5v6m0 3v1" stroke="#ac5719" strokeWidth="2"/>
      </g>}
    </svg>
    <footer className="route-legend">
      <span><i/> {hardwareRoute ? `${hardwareRoute.pickup_mm / 1000} m to ${hardware?.collection} · ${hardwareRoute.pause_ms / 1000} s pickup · ${hardwareRoute.delivery_mm / 1000} m to ${destination}`
        : task?.operation === 'ARRIVAL' ? `Route from ${destination} to baggage handling` : destination ? `Route to ${destination}` : 'Predefined routes'}</span>
      <strong aria-live="polite">{focusHardware ? hardware?.progress === 'AT_STAND' ? 'At aircraft stand' : hardware?.progress === 'AT_COLLECTION' ? 'At collection area' : ''
        : wrongUld ? 'Wrong ULD · skipping platform' : loading ? 'Loading ULD'
        : unloading ? 'Unloading ULD' : carrying ? 'ULD onboard' : delivered ? 'ULD delivered' : ''}</strong>
    </footer>
  </section>;
}
