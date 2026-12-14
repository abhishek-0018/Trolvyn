# TROLVYN local dashboard

From the project root, install the Python and Node dependencies.

```powershell
python -m pip install -r backend/requirements.txt
npm ci --prefix frontend
```

Run the backend and the React development server in separate terminals.

```powershell
python -m backend.http_server
npm run dev --prefix frontend
```

Open http://127.0.0.1:5173. The development server proxies HTTP requests to port 8000 and the live WebSocket to port 8001.

To drive the dashboard from a separate process, run the following from the project root.

```powershell
python -m scripts.replay_demo --url http://127.0.0.1:8000
```

The sender posts the first flight row at 1 second and the first tug row at 3 seconds, then alternates every 2 seconds. On the airside map, incoming telemetry moves the tug along its predefined route, shows loading on a matching scan, and unloads when the tug reports `UNLOADING`. The dashboard shows all received flight and tug columns, newest rows first. Restart the backend for a fresh ingestion run.

The dashboard has no upload or ingestion controls. Its planned cloud flow shows flight records coming from an external application and tug telemetry passing through AWS IoT Core before processing and storage. The local demo uses the in-memory backend and HTTP sender.

## Local verification

```powershell
python -B -m unittest discover -s tests -v
npm run build --prefix frontend
$env:BROWSER_PATH = 'C:/Program Files/Google/Chrome/Application/chrome.exe'
node frontend/tests/live.mjs
```

The browser test starts its own backend and Vite processes and posts the demo rows over HTTP. It verifies both tables, movement, ULD loading and unloading, obstacle and fault states, and the mobile layout.
