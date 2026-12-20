"""Loopback-only CFMS dashboard for one physical lab tug. Uses AWS IoT MQTT."""

import argparse
import csv
import json
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.physical_demo import PREFIX, HardwareRun


PAGE = """<!doctype html><meta charset=utf-8><title>TROLVYN Physical Demo</title>
<style>body{font:1.1rem system-ui;color:#112f49;max-width:46rem;margin:3rem auto;padding:0 1rem}
section{background:#edf6fa;padding:1.2rem;border-radius:.8rem}button{padding:.65rem;margin:.3rem}
#cancel{background:#a01829;color:white} #error{color:#a01829} li{padding:.25rem}</style>
<h1>TROLVYN · Physical tug</h1><p id=link></p>
<section><h2 id=status>No task assigned</h2><p id=route></p>
<button id=start>Assign first flight task</button><button id=cancel>Cancel task</button>
<button id=resume>Resume after clearing the obstacle</button>
<button id=reset>Confirm tug is back at the starting line</button><p id=error role=alert></p></section>
<h2>Task timeline</h2><ol id=events></ol>
<script>
const el = id => document.getElementById(id);
async function refresh() {
  const response = await fetch('/state', {cache:'no-store'});
  const {task,online,events} = await response.json();
  const phase = task?.event;
  el('link').textContent = online ? 'AWS MQTT connected' : 'AWS MQTT offline';
  el('status').textContent = task?.status ?? 'No task assigned';
  el('route').textContent = task ? [task.flight, task.uld, task.collection + ' → ' + task.stand].join(' · ') : '';
  el('start').disabled = !online || !!task && phase !== 'READY';
  el('cancel').disabled = !task || ['READY','COMPLETE','CANCELED'].includes(phase);
  el('resume').disabled = !online || task?.cancel_pending || !['OBSTACLE_STOP','SENSOR_STOP','LINK_STOP','OPERATOR_STOP'].includes(phase);
  el('reset').disabled = !online || !['COMPLETE','CANCELED','ENCODER_FAULT'].includes(phase);
  el('events').replaceChildren(...events.map(text => {
    const li=document.createElement('li'); li.textContent=text; return li;
  }));
}
for (const id of ['start','cancel','resume','reset']) {
  el(id).onclick = async () => {
    try {
      const response=await fetch('/'+id,{method:'POST'});
      const body=await response.json();
      el('error').textContent=body.error ?? '';
      await refresh();
    } catch { el('error').textContent='Dashboard disconnected. Use the physical motor cutoff if needed.'; }
  };
}
const poll = () => refresh().catch(() => { el('link').textContent='Dashboard disconnected'; });
poll();
setInterval(poll,500);
</script>"""


def flight_from_csv(path):
    with path.open(newline="", encoding="utf-8-sig") as file:
        for row in csv.DictReader(file):
            if (row["operation"], row["collection"], row["stand"], row["uld_ready"]) == (
                "DEPARTURE", "BHS01", "A1", "true"
            ):
                return row
    raise ValueError("No ready departure row for the BHS01 to A1 lab route.")


def main():
    import paho.mqtt.client as mqtt

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--ca", required=True)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--flights", type=Path, default=Path(__file__).resolve().parents[1] / "data/flights.csv")
    args = parser.parse_args()
    flight = flight_from_csv(args.flights)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="trolvyn-lab-cfms")
    client.tls_set(args.ca, args.cert, args.key, cert_reqs=ssl.CERT_REQUIRED)
    run = HardwareRun(lambda command: client.publish(PREFIX + "/commands", json.dumps(command),
                                                       qos=1, retain=False).rc == mqtt.MQTT_ERR_SUCCESS)

    def connect(client, userdata, flags, reason, properties):
        if not reason.is_failure:
            client.subscribe(PREFIX + "/events", qos=1)

    def subscribed(client, userdata, mid, reasons, properties):
        with run.lock:
            run.online = bool(reasons) and not any(reason.is_failure for reason in reasons)

    def disconnect(client, userdata, flags, reason, properties):
        with run.lock:
            run.online = False

    def message(client, userdata, event):
        try:
            payload = json.loads(event.payload)
        except (ValueError, UnicodeError):
            return
        if isinstance(payload, dict) and event.topic == PREFIX + "/events":
            run.receive(payload)

    client.on_connect, client.on_subscribe, client.on_disconnect, client.on_message = (
        connect, subscribed, disconnect, message
    )
    authority = f"127.0.0.1:{args.port}"

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, data, content_type="application/json"):
            body = (json.dumps(data) if content_type == "application/json" else data).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get("Host") != authority:
                return self.reply(403, {"error": "Open the loopback URL printed in the terminal."})
            if self.path == "/":
                return self.reply(200, PAGE, "text/html")
            if self.path == "/state":
                return self.reply(200, run.snapshot())
            self.reply(404, {"error": "Unknown page."})

        def do_POST(self):
            if self.headers.get("Host") != authority or self.headers.get("Origin") != "http://" + authority:
                return self.reply(403, {"error": "Use the local dashboard."})
            try:
                if self.path == "/start":
                    run.start(flight)
                else:
                    run.action(self.path.removeprefix("/").upper())
            except ValueError as error:
                return self.reply(409, {"error": str(error)})
            self.reply(200, {})

    with HTTPServer(("127.0.0.1", args.port), Handler) as server:
        client.connect_async(args.endpoint, 8883, 15)
        client.loop_start()
        print(f"Physical demo dashboard: http://{authority}", flush=True)
        try:
            server.serve_forever()
        finally:
            client.disconnect()
            client.loop_stop()


if __name__ == "__main__":
    main()
