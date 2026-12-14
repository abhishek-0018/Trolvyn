import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

const { TROLVYN_SITE: site, TROLVYN_TEST_USER: username, TROLVYN_TEST_PASSWORD: password } = process.env;
const browser = await chromium.launch({ executablePath: process.env.BROWSER_PATH });
let child;
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  const frames = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('websocket', socket => {
    if (socket.url().endsWith('/live')) {
      socket.on('framereceived', event => frames.push(...JSON.parse(event.payload.toString()).traces));
    }
  });
  await page.goto(site);
  const userField = page.locator('input[name="username"]:visible, input[type="email"]:visible').first();
  const passwordField = page.locator('input[type="password"]:visible').first();
  await userField.fill(username);
  if (!await passwordField.isVisible()) {
    await page.getByRole('button', { name: /continue|next/i }).click();
  }
  await passwordField.fill(password);
  await passwordField.press('Enter');
  await page.getByRole('status').getByText('Live', { exact: true }).waitFor({ timeout: 30000 });
  await page.evaluate(() => {
    window.trolvynObserved = new Set();
    new MutationObserver(() => {
      const status = document.querySelector('.tug-status')?.dataset.state;
      const phase = document.querySelector('.map-tug')?.dataset.phase;
      if (status) window.trolvynObserved.add(status);
      if (phase) window.trolvynObserved.add(phase);
    }).observe(document.body, { childList: true, subtree: true, attributes: true,
                                attributeFilter: ['data-state', 'data-phase'] });
  });
  const root = fileURLToPath(new URL('../../', import.meta.url));
  const env = { ...process.env };
  delete env.TROLVYN_TEST_USER;
  delete env.TROLVYN_TEST_PASSWORD;
  child = spawn(process.env.PYTHON ?? 'python', ['-B', '-m', 'scripts.replay_aws',
    '--stack', env.TROLVYN_STACK, '--profile', env.TROLVYN_PROFILE, '--region', env.TROLVYN_REGION],
                { cwd: root, env, stdio: ['ignore', 'inherit', 'inherit'] });
  const done = new Promise((resolve, reject) => {
    child.once('error', reject);
    child.once('exit', code => code === 0 ? resolve() : reject(new Error('AWS replay exited with ' + code)));
  });
  const verify = async () => {
    const map = page.getByRole('img', { name: /tug charging station/ });
    await map.waitFor();
    for (const name of ['Flight data', 'Tug sensors']) {
      const rows = page.getByRole('table', { name }).locator('tbody tr');
      await rows.nth(24).waitFor({ state: 'attached', timeout: 145000 });
      assert.equal(await rows.count(), 25);
    }
    await page.locator('.route-header .tug-status[data-state="DONE"]').waitFor({ timeout: 10000 });
    const stored = new Map(frames.filter(trace => trace.to === 'Telemetry').map(trace => [trace.seq, trace]));
    assert.equal(stored.size, 25);
    assert.equal(new Set([...stored.values()].map(trace => trace.payload.case_id)).size, 5);
    const sample = [...stored.values()].sort((a, b) => a.seq - b.seq)
      .find(trace => trace.payload.alert_code === 'OBSTACLE');
    assert.ok(sample, 'the obstacle alert is present in a live WebSocket frame');
    const tile = page.getByRole('table', { name: 'Tug sensors' })
      .getByRole('row').filter({ hasText: sample.payload.ts });
    await tile.getByText('OBSTACLE', { exact: true }).last().waitFor();
    const observed = await page.evaluate(() => [...window.trolvynObserved]);
    if (process.env.TROLVYN_BROWSER_REPORT) await writeFile(process.env.TROLVYN_BROWSER_REPORT, JSON.stringify({
      feed: 'WebSocket', telemetryRows: stored.size, observedMapStates: observed,
      sample: { trace_id: sample.trace_id, seq: sample.seq, ts: sample.payload.ts },
    }, null, 2));
    console.log('Map states observed live: ' + observed.join(', '));
    assert.deepEqual(errors, []);
    if (process.env.SCREENSHOT_PATH) await page.screenshot({ path: process.env.SCREENSHOT_PATH, animations: 'disabled' });
    console.log('CloudFront dashboard received 25 stored telemetry rows across all five cases over WebSocket.');
  };
  await Promise.all([done, verify()]);
} finally {
  if (child && child.exitCode === null) child.kill();
  await browser.close();
}
