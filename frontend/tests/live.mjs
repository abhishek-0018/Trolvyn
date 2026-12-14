import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { createServer } from 'node:net';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

const root = fileURLToPath(new URL('../../', import.meta.url));
const frontend = fileURLToPath(new URL('../', import.meta.url));
async function unusedPort() {
  const server = createServer();
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  await new Promise(resolve => server.close(resolve));
  return String(port);
}

const [httpPort, wsPort, uiPort] = await Promise.all([unusedPort(), unusedPort(), unusedPort()]);
const receiver = `http://127.0.0.1:${httpPort}`;
const dashboard = `http://127.0.0.1:${uiPort}`;
const browser = await chromium.launch({ executablePath: process.env.BROWSER_PATH });
const children = [];

async function waitForServer(url) {
  for (let attempt = 0; attempt < 15; attempt++) {
    const response = await fetch(url, { signal: AbortSignal.timeout(1500) }).catch(() => null);
    if (response?.ok) return;
    await new Promise(resolve => setTimeout(resolve, 200));
  }
  throw new Error(`Server did not start at ${url}`);
}

function fixture(name) {
  const [header, ...rows] = readFileSync(new URL(`../../data/${name}.csv`, import.meta.url), 'utf8')
    .trim().split(/\r?\n/).map(line => line.split(','));
  return { header, rows };
}

async function post(path, header, row) {
  const response = await fetch(receiver + path, {
    method: 'POST', headers: { 'Content-Type': 'text/csv' }, body: `${header}\n${row}\n`,
  });
  assert.equal(response.status, 200, await response.text());
}

try {
  children.push(spawn(process.env.PYTHON ?? 'python',
    ['-B', '-m', 'backend.http_server', '--port', httpPort, '--ws-port', wsPort],
    { cwd: root, stdio: ['ignore', 'ignore', 'inherit'] }));
  children.push(spawn(process.execPath, ['node_modules/vite/bin/vite.js', '--port', uiPort, '--host', '127.0.0.1'],
    { cwd: frontend, stdio: ['ignore', 'ignore', 'inherit'],
      env: { ...process.env, TROLVYN_HTTP_PORT: httpPort, TROLVYN_WS_PORT: wsPort } }));
  await waitForServer(receiver + '/api/traces');
  await waitForServer(dashboard);
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(dashboard);
  await page.getByRole('status').getByText('Live', { exact: true }).waitFor();
  assert.equal(await page.locator('input[type="file"], button').count(), 0);
  assert.equal(await page.evaluate(() => getComputedStyle(document.documentElement).colorScheme), 'light');
  const map = page.getByRole('img', { name: /tug charging station through baggage handling to aircraft stand/ });
  await map.waitFor();
  for (const area of ['Tug charging station', 'Baggage handling', 'Aircraft stand']) {
    await map.getByText(area, { exact: true }).waitFor();
  }
  assert.equal(await map.locator('.map-tug').count(), 0);
  const flights = fixture('flights');
  const sensors = fixture('tug');
  const flightTable = page.getByRole('table', { name: 'Flight data' });
  const sensorTable = page.getByRole('table', { name: 'Tug sensors' });
  const distance = sensors.header.indexOf('dist_mm');
  const state = sensors.header.indexOf('state');
  sensors.rows[0][distance] = '0';
  sensors.rows[1][distance] = '734';
  let positionBeforeFault;

  for (let index = 0; index < flights.rows.length; index++) {
    await post('/api/flights', flights.header, flights.rows[index]);
    if (index === 0) {
      const planned = page.getByRole('table', { name: 'Flight tasks' });
      await planned.getByText('Awaiting telemetry', { exact: true }).waitFor();
      assert.match(await planned.locator('tbody').textContent(), /TASK001.*FL101.*ULD01/);
    }
    await post('/api/telemetry', sensors.header, sensors.rows[index]);
    await sensorTable.locator('tbody tr').nth(index).waitFor({ state: 'attached' });
    await map.locator('.map-tug').waitFor();
    assert.equal(await page.locator('.route-header .tug-status').getAttribute('data-state'), sensors.rows[index][state]);
    if (index < 2) {
      assert.equal(await map.locator('.map-tug').getAttribute('data-distance'), sensors.rows[index][distance]);
    }
    const phase = { 1: 'loading', 2: 'carrying', 3: 'unloading', 6: 'travel', 8: 'loading' }[index];
    if (phase) assert.equal(await map.locator('.map-tug').getAttribute('data-phase'), phase);
    if (index === 4) assert.equal(await map.locator('.map-tug .uld-unloading').count(), 0);
    if (index === 17) positionBeforeFault = await map.locator('.map-tug').getAttribute('style');
    if (index === 18) {
      await page.locator('.reading-alert').getByText('ENCODER_L_FAULT', { exact: true }).waitFor();
      assert.equal(await map.locator('.map-tug').getAttribute('style'), positionBeforeFault);
    }
    if (index === 21) await map.getByLabel('Obstacle', { exact: true }).waitFor();
    if (index === 23) assert.equal(await map.getByLabel('Obstacle', { exact: true }).count(), 0);
  }
  for (const [table, expected] of [[flightTable, flights], [sensorTable, sensors]]) {
    await table.locator('tbody tr').nth(24).waitFor({ state: 'attached' });
    assert.deepEqual(await table.locator('th').allTextContents(), expected.header);
    assert.deepEqual(await table.locator('tbody tr').evaluateAll(rows =>
      rows.map(row => Array.from(row.cells, cell => cell.textContent))),
    [...expected.rows].reverse().map(row => row.map(value => value === '' ? '—' : value)));
  }
  if (process.env.SCREENSHOT_PATH) await page.screenshot({ path: process.env.SCREENSHOT_PATH, animations: 'disabled' });
  await page.setViewportSize({ width: 390, height: 844 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);
  await page.getByRole('link', { name: 'Task analysis', exact: true }).click();
  await page.getByRole('heading', { name: 'Task analysis', exact: true }).waitFor();
  const completed = page.getByRole('table', { name: 'Completed tasks', exact: true }).locator('tbody');
  const open = page.getByRole('table', { name: 'Not completed tasks', exact: true }).locator('tbody');
  await completed.getByText('TASK005', { exact: true }).waitFor();
  assert.deepEqual(await completed.locator('.task-id').allTextContents(), ['TASK001', 'TASK005']);
  assert.deepEqual(await open.locator('.task-id').allTextContents(), ['TASK002', 'TASK003', 'TASK004']);
  assert.match(await open.textContent(), /Returning without delivery/);
  assert.match(await open.textContent(), /ENCODER_L_FAULT/);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);
  if (process.env.ANALYSIS_SCREENSHOT_PATH) {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.screenshot({ path: process.env.ANALYSIS_SCREENSHOT_PATH });
  }
  assert.deepEqual(errors, []);
  console.log('Verified live flight and tug rows, route animation, five stored tasks, and analysis totals (2 completed, 3 not completed).');
} finally {
  for (const child of children) if (child.exitCode === null) child.kill();
  await browser.close();
}
