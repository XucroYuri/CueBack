// Runs the real team workbench against generated localhost fixtures in headless Chrome.
import assert from 'node:assert/strict';
import {spawn, spawnSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {copyFileSync, mkdtempSync, mkdirSync, realpathSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {basename, dirname, join} from 'node:path';
import {createInterface} from 'node:readline';
import {setTimeout as delay} from 'node:timers/promises';

const temp = realpathSync(tmpdir());
const root = realpathSync(mkdtempSync(join(temp, 'cueback-team-ui-')));
const media = join(root, '团队媒体');
const manual = join(media, '额外片库');
const full = 'team-onboarding-admin-fixture';
const viewer = 'team-onboarding-viewer-fixture';
const marker = join(root, 'continue-scan');
let service, chrome, session;
let serviceError = '', sequence = 0;
const pending = new Map();

function cdp(method, params = {}, sessionId = session) {
  const id = ++sequence;
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => {
      pending.delete(id);
      reject(new Error(`Chrome timed out: ${method}`));
    }, 8000);
    pending.set(id, {resolve, reject, timeout});
    chrome.stdio[3].write(JSON.stringify({id, method, params, sessionId}) + '\0');
  });
}

async function js(expression) {
  const response = await cdp('Runtime.evaluate', {expression, awaitPromise: true, returnByValue: true, userGesture: true});
  if (response.exceptionDetails) throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
  return response.result.value;
}

async function waitFor(expression) {
  const stop = Date.now() + 15000;
  while (Date.now() < stop) {
    if (await js(expression)) return;
    await delay(100);
  }
  throw new Error(`Timed out waiting for ${expression}; service log: ${serviceError}`);
}

async function click(selector) {
  const {x, y} = await js(`(() => {
    const node = document.querySelector(${JSON.stringify(selector)});
    if (!node || !node.getClientRects().length || node.disabled) throw new Error('Unavailable: ${selector}');
    node.scrollIntoView({block: 'center'});
    const rect = node.getBoundingClientRect();
    return {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2};
  })()`);
  await cdp('Input.dispatchMouseEvent', {type: 'mousePressed', x, y, button: 'left', clickCount: 1});
  await cdp('Input.dispatchMouseEvent', {type: 'mouseReleased', x, y, button: 'left', clickCount: 1});
}

async function input(selector, value) {
  await js(`document.querySelector(${JSON.stringify(selector)}).value = ${JSON.stringify(value)}`);
}

async function shutdown(child) {
  if (!child || child.exitCode !== null || child.signalCode !== null) return;
  const done = new Promise(resolve => child.once('exit', resolve));
  child.kill('SIGTERM');
  await Promise.race([done, delay(2000)]);
  if (child.exitCode === null && child.signalCode === null) { child.kill('SIGKILL'); await done; }
}

function makeFixtures(config) {
  mkdirSync(manual, {recursive: true});
  for (let index = 0; index < 63; index++) mkdirSync(join(media, `片库-${index}`));
  const movie = join(root, '样片.mp4');
  const ffmpeg = spawnSync('ffmpeg', ['-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=16:d=4',
    '-c:v', 'libx264', '-threads', '1', '-pix_fmt', 'yuv420p', movie], {encoding: 'utf8'});
  assert.equal(ffmpeg.status, 0, ffmpeg.stderr);
  writeFileSync(config, JSON.stringify({roots: [media], users: [
    {name: 'admin', token_sha256: createHash('sha256').update(full).digest('hex'), libraries: ['*'], manage: true},
    {name: 'viewer', token_sha256: createHash('sha256').update(viewer).digest('hex'), libraries: []},
  ]}));
  return movie;
}

const serverCode = `
import sys
import time
from pathlib import Path
from cueback.server import Application, Server

app = Application(Path(sys.argv[1]), Path(sys.argv[2]))
marker = Path(sys.argv[3])
scan = app.catalog.scan

def fail_first_scan(library_id, **kwargs):
    if not marker.exists():
        deadline = time.monotonic() + 20
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        raise RuntimeError('intentional first-scan failure')
    return scan(library_id, **kwargs)

app.catalog.scan = fail_first_scan
with Server(('127.0.0.1', 0), app) as server:
    print(server.public_url, flush=True)
    server.serve_forever()
`;

try {
  const config = join(root, 'team.json');
  const movie = makeFixtures(config);
  service = spawn(process.env.CUEBACK_PYTHON || 'python3', ['-c', serverCode, join(root, 'data'), config, marker], {stdio: ['ignore', 'pipe', 'pipe']});
  service.stderr.on('data', bytes => { serviceError = (serviceError + bytes).slice(-1500); });
  const stdout = createInterface({input: service.stdout});
  const url = await Promise.race([
    new Promise((resolve, reject) => { stdout.once('line', resolve); service.once('error', reject); service.once('exit', () => reject(new Error(serviceError))); }),
    new Promise((_, reject) => { setTimeout(() => reject(new Error(`Test server failed to start: ${serviceError}`)), 8000).unref(); }),
  ]);
  assert.equal(new URL(url).hostname, '127.0.0.1');
  const flags = ['--headless', '--remote-debugging-pipe', `--user-data-dir=${join(root, 'profile')}`, '--disable-background-networking',
    '--disable-extensions', '--no-first-run', '--no-proxy-server', '--password-store=basic', '--disable-gpu', 'about:blank'];
  if (process.getuid?.() === 0) flags.unshift('--no-sandbox');
  chrome = spawn(process.env.CUEBACK_CHROME || 'google-chrome', flags, {stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe']});
  chrome.on('error', error => { for (const p of pending.values()) { clearTimeout(p.timeout); p.reject(error); } pending.clear(); });
  let buffer = Buffer.alloc(0);
  chrome.stdio[4].on('data', chunk => {
    buffer = Buffer.concat([buffer, chunk]);
    for (let end; (end = buffer.indexOf(0)) >= 0;) {
      const item = JSON.parse(buffer.subarray(0, end).toString());
      buffer = buffer.subarray(end + 1);
      const result = pending.get(item.id);
      if (!result) continue;
      clearTimeout(result.timeout);
      pending.delete(item.id);
      if (item.error) result.reject(new Error(item.error.message));
      else result.resolve(item.result);
    }
  });
  const targets = await cdp('Target.getTargets');
  const page = targets.targetInfos.find(item => item.type === 'page');
  session = (await cdp('Target.attachToTarget', {targetId: page.targetId, flatten: true})).sessionId;
  await cdp('Runtime.enable');
  await cdp('Page.enable');
  await cdp('Emulation.setDeviceMetricsOverride', {width: 375, height: 780, deviceScaleFactor: 1, mobile: true});
  await cdp('Emulation.setTouchEmulationEnabled', {enabled: true});
  await cdp('Page.navigate', {url});
  await waitFor("document.getElementById('login-dialog')?.open");
  await input('#token', viewer);
  await click('#login-form button[type=submit]');
  await waitFor("document.getElementById('empty-action')?.textContent === '查看片库权限'");
  await click('[data-view=libraries]');
  await waitFor("document.body.dataset.panel === 'libraries' && !document.getElementById('library-access').hidden");
  assert.ok(await js("document.getElementById('add-library').hidden && !document.querySelector('#library-list .scan')"));
  assert.ok(await js(`!document.body.textContent.includes(${JSON.stringify(media)})`));
  assert.equal(await js("fetch('/api/library-folders', {method:'POST'}).then(response => response.status)"), 403);
  await click('#library-access');
  assert.ok(await js("document.getElementById('access-dialog').open && document.getElementById('access-role').textContent.includes('只读')"));
  await click('#switch-account');
  await waitFor("document.getElementById('login-dialog').open && document.getElementById('login-title').textContent === '切换管理员登录'");
  await input('#token', 'invalid-fixture-token');
  await click('#login-form button[type=submit]');
  await waitFor("document.getElementById('login-error').textContent.includes('无效')");
  assert.ok(await js("document.getElementById('add-library').hidden"));
  await input('#token', full);
  await click('#login-form button[type=submit]');
  await waitFor("document.getElementById('empty-title').textContent === '添加第一个片库'");
  await click('#empty-action');
  await waitFor("document.querySelectorAll('#folder-list button').length === 1");
  await click('#folder-list button');
  await waitFor("document.querySelectorAll('#folder-list button').length === 60 && document.getElementById('folder-status').textContent.includes('仅显示部分')");
  assert.ok(await js("document.documentElement.scrollWidth <= 375 && document.getElementById('library-dialog').scrollWidth <= document.getElementById('library-dialog').clientWidth"));
  const omitted = await js("Array.from({length:63}, (_, i) => `片库-${i}`).find(name => !Array.from(document.querySelectorAll('.folder-row span')).some(el => el.textContent === name))");
  assert.ok(omitted);
  const chosen = join(media, omitted);
  // Fill the generated fixture before selecting it so the saved directory identity stays valid.
  copyFileSync(movie, join(chosen, '站台.mp4'));
  writeFileSync(join(chosen, '站台.srt'), '1\n00:00:01,000 --> 00:00:03,000\n等一趟列车\n');
  await input('#folder-name', omitted);
  await click('#open-folder-name');
  await waitFor(`document.getElementById('folder-current').textContent === ${JSON.stringify(chosen)} && !document.getElementById('library-submit').disabled`);
  assert.equal(await js('document.activeElement.id'), 'folder-location');
  await click('#library-submit');
  await waitFor("!document.getElementById('library-dialog').open && document.getElementById('empty-title').textContent === '片库正在扫描'");
  assert.ok(await js("document.getElementById('empty-detail').textContent.includes('大库')"));
  writeFileSync(marker, 'continue');
  await waitFor("document.getElementById('empty-title').textContent === '片库扫描未完成'");
  await click('#empty-action');
  await waitFor("document.body.dataset.panel === 'libraries' && document.querySelector('#library-list small')?.textContent.startsWith('扫描失败')");
  await click('#library-list .scan');
  await waitFor("document.querySelector('#library-list small')?.textContent.startsWith('可检索')");
  await click('[data-view=results]');
  await input('#query', '等一趟列车');
  await click('#search-button');
  await waitFor("document.querySelector('.candidate .evidence')?.textContent.includes('等一趟列车')");
  await click('[data-view=libraries]');
  await click('#add-library');
  await click('#path-mode');
  await input('#library-path', manual);
  await click('#library-submit');
  await waitFor("!document.getElementById('library-dialog').open && document.querySelectorAll('#library-list .library-row').length === 2");
  const sameName = join(manual, basename(chosen));
  mkdirSync(sameName);
  await click('#add-library');
  await click('#path-mode');
  await input('#library-path', sameName);
  await click('#library-submit');
  await waitFor("document.querySelectorAll('#library-list .library-row').length === 3");
  const labels = await js("[...document.querySelectorAll('.library-select strong')].map(el => el.textContent)");
  assert.equal(new Set(labels).size, 3);
  assert.equal(labels.filter(label => label.startsWith(omitted + ' · ')).length, 2);
  assert.ok(labels.includes(basename(manual)));
  await click('#library-list .member-access');
  assert.ok(labels.includes(await js("document.getElementById('members-library').textContent")));
  await click('#members-dialog [data-close]');
  await cdp('Emulation.setDeviceMetricsOverride', {width: 780, height: 375, deviceScaleFactor: 1, mobile: true});
  await cdp('Emulation.setEmulatedMedia', {features: [{name: 'prefers-reduced-motion', value: 'reduce'}]});
  await click('#add-library');
  await waitFor("document.querySelectorAll('#folder-list button').length === 1");
  assert.ok(await js("document.documentElement.scrollWidth <= 780 && document.getElementById('library-dialog').getBoundingClientRect().height <= 375"));
  await click('#library-dialog [data-close]');
  await click('#library-access');
  await click('#switch-account');
  await input('#token', viewer);
  await click('#login-form button[type=submit]');
  await waitFor("document.getElementById('empty-action').textContent === '查看片库权限' && document.getElementById('add-library').hidden");
  assert.ok(await js(`!document.body.textContent.includes(${JSON.stringify(media)}) && document.getElementById('query').value === ''`));
  assert.ok(await js("!document.querySelector('.candidate') && !document.querySelector('#library-list button')"));
  console.log('Team onboarding passed: phone portrait and landscape, role switching and data isolation, bounded directory lookup, scan recovery, search, and direct path.');
} finally {
  if (chrome) {
    try { await cdp('Browser.close'); } catch {}
  }
  await shutdown(chrome);
  await shutdown(service);
  assert.equal(dirname(realpathSync(root)), temp);
  assert.ok(basename(root).startsWith('cueback-team-ui-'));
  rmSync(root, {recursive: true, force: true, maxRetries: 12, retryDelay: 250});
}
