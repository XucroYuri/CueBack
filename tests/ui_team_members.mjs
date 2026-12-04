// Runs the team workbench and members API locally in real Chrome. No npm dependencies.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {createHash} from 'node:crypto';
import {mkdtempSync, readFileSync, realpathSync, renameSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {basename, dirname, join} from 'node:path';
import {createInterface} from 'node:readline';
import {setTimeout as delay} from 'node:timers/promises';

const temp = realpathSync(tmpdir());
const root = realpathSync(mkdtempSync(join(temp, 'cueback-members-ui-')));
const config = join(root, 'team.json');
const reviewerName = `复核成员 ${'abcdefghijklmnopqrstuvwxyz'.repeat(4)}`;
const admin = '成员管理测试管理员';
const fixed = '固定配置测试成员';
const blocked = '禁止工作台管理测试成员';
const viewer = '剪辑测试成员';
const tokens = Object.fromEntries([admin, fixed, blocked, viewer, reviewerName].map((name, index) => [name, `cueback-members-test-${index}`]));
const users = Object.entries(tokens).map(([name, token]) => ({
  name, token_sha256: createHash('sha256').update(token).digest('hex'), libraries: name === admin ? ['*'] : [],
  workspace_grants: name !== blocked, manage: name === admin || name === fixed,
}));
const serverCode = `
import json
from pathlib import Path
import sys
from cueback.catalog import Catalog
from cueback.server import Application, Server

root = Path(sys.argv[1])
media = root / 'media'
data = root / 'data'
catalog = Catalog(data)
libraries = {}
for label, name in [('main', '主片库'), ('other', '参考片库')]:
    path = media / name
    path.mkdir(parents=True)
    libraries[label] = catalog.add_library(str(path))['id']
users = json.loads(sys.argv[2])
users[1]['libraries'] = [libraries['main']]
config = root / 'team.json'
config.write_text(json.dumps({'roots': [str(media)], 'users': users}), encoding='utf-8')
app = Application(data, config)
with Server(('127.0.0.1', 0), app) as server:
    print(json.dumps({'url': server.public_url, **libraries}), flush=True)
    server.serve_forever()
`;

let service, chrome, sequence = 0, serviceLog = '';
const pending = new Map();
const memberRequests = [];
const pageErrors = [];
function cdp(method, params = {}, sessionId) {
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

function readChrome() {
  function stop(error) {
    for (const call of pending.values()) { clearTimeout(call.timeout); call.reject(error); }
    pending.clear();
  }
  chrome.on('error', stop);
  chrome.on('exit', () => stop(new Error('Chrome exited')));
  let buffer = Buffer.alloc(0);
  chrome.stdio[4].on('data', chunk => {
    buffer = Buffer.concat([buffer, chunk]);
    for (let end; (end = buffer.indexOf(0)) >= 0;) {
      const item = JSON.parse(buffer.subarray(0, end).toString());
      buffer = buffer.subarray(end + 1);
      if (item.method === 'Runtime.exceptionThrown') pageErrors.push(item.params.exceptionDetails.exception?.description || item.params.exceptionDetails.text);
      const request = item.params?.request;
      if (item.method === 'Network.requestWillBeSent' && /\/api\/libraries\/[^/]+\/members$/.test(request.url)) {
        memberRequests.push({page: item.sessionId, ...request});
      }
      const call = pending.get(item.id);
      if (!call) continue;
      clearTimeout(call.timeout);
      pending.delete(item.id);
      if (item.error) call.reject(new Error(item.error.message));
      else call.resolve(item.result);
    }
  });
}

async function js(page, expression) {
  const response = await cdp('Runtime.evaluate', {expression, returnByValue: true, awaitPromise: true, userGesture: true}, page);
  if (response.exceptionDetails) throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
  return response.result.value;
}
async function waitFor(page, expression) {
  const stop = Date.now() + 12000;
  while (Date.now() < stop) {
    if (await js(page, expression)) return;
    await delay(75);
  }
  const state = await js(page, `({dialog: document.querySelector('dialog[open]')?.id, focus: document.activeElement?.id || document.activeElement?.tagName,
    members: document.querySelector('#members-status')?.textContent, libraries: document.querySelector('#library-note')?.textContent})`);
  throw new Error(`Timed out waiting for ${expression}; page: ${JSON.stringify(state)}; service log: ${serviceLog}`);
}
async function openPage(url, browserContextId, targetId) {
  targetId ??= (await cdp('Target.createTarget', {url: 'about:blank', browserContextId})).targetId;
  const page = (await cdp('Target.attachToTarget', {targetId, flatten: true})).sessionId;
  await cdp('Runtime.enable', {}, page);
  await cdp('Network.enable', {maxPostDataSize: 4096}, page);
  await cdp('Page.enable', {}, page);
  await resize(page, 1280, 780, false);
  await cdp('Page.navigate', {url}, page);
  return page;
}
async function resize(page, width, height, mobile) {
  await cdp('Emulation.setDeviceMetricsOverride', {width, height, deviceScaleFactor: 1, mobile}, page);
  await cdp('Emulation.setTouchEmulationEnabled', {enabled: mobile}, page);
}
async function click(page, selector) {
  const point = await js(page, `(() => {
    const node = document.querySelector(${JSON.stringify(selector)});
    if (!node?.getClientRects().length || node.matches(':disabled')) throw new Error('Control unavailable: ' + ${JSON.stringify(selector)});
    node.scrollIntoView({block: 'center'});
    const rect = node.getBoundingClientRect();
    return {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2};
  })()`);
  await cdp('Page.bringToFront', {}, page);
  await cdp('Input.dispatchMouseEvent', {type: 'mousePressed', ...point, button: 'left', clickCount: 1}, page);
  await cdp('Input.dispatchMouseEvent', {type: 'mouseReleased', ...point, button: 'left', clickCount: 1}, page);
}
async function key(page, key, code = key) {
  const windowsVirtualKeyCode = {Tab: 9, Enter: 13, Escape: 27, Space: 32}[code];
  const params = {key, code, windowsVirtualKeyCode};
  const text = code === 'Enter' ? '\r' : code === 'Space' ? ' ' : undefined;
  await cdp('Input.dispatchKeyEvent', {type: 'keyDown', text, ...params}, page);
  await cdp('Input.dispatchKeyEvent', {type: 'keyUp', ...params}, page);
}
async function login(page, name) {
  await waitFor(page, "document.querySelector('#login-dialog')?.open");
  await js(page, `document.querySelector('#token').value = ${JSON.stringify(tokens[name])}`);
  await click(page, '#login-form button[type=submit]');
  await waitFor(page, "!document.querySelector('#login-dialog').open && !document.querySelector('#refresh-libraries').disabled");
}
async function snapshot(page) {
  return js(page, `Array.from(document.querySelectorAll('.member-option'), row => {
    const checkbox = row.querySelector('input');
    return [row.querySelector('bdi').textContent, checkbox.checked, checkbox.matches(':disabled'), row.querySelector('small')?.textContent ?? ''];
  })`);
}
async function holdResponse(page, method, replacement) {
  // Keep the real server response in flight, including where the caller abandons its signal.
  await js(page, `(() => {
    const original = window.fetch;
    window.heldMembers = null;
    window.fetch = async (path, options) => {
      if (!String(path).endsWith('/members') || options?.method !== ${JSON.stringify(method)}) return original(path, options);
      window.fetch = original;
      const response = await original(path, {...options, signal: undefined});
      const replacement = ${JSON.stringify(replacement ?? null)};
      return new Promise(resolve => {
        window.heldMembers = {
          signal: options.signal,
          release: () => resolve(replacement ? new Response(JSON.stringify(replacement.body), {status: replacement.status}) : response),
        };
      });
    };
  })()`);
}
async function releaseResponse(page) {
  await js(page, "(async () => { window.heldMembers.release(); await new Promise(requestAnimationFrame); })()");
}
async function shutdown(child) {
  if (!child?.pid || child.exitCode !== null || child.signalCode !== null) return;
  const done = new Promise(resolve => child.once('exit', resolve));
  child.kill('SIGTERM');
  await Promise.race([done, delay(2000, undefined, {ref: false})]);
  if (child.exitCode === null && child.signalCode === null) { child.kill('SIGKILL'); await done; }
}

const dialogOpen = "document.querySelector('#members-dialog').open";
const cleared = `!${dialogOpen} && !document.querySelector('#members-list').children.length && !document.querySelector('#members-library').textContent`;
const memberCount = count => `document.querySelectorAll('.member-option').length === ${count}`;
const mainEntry = id => `.member-access[data-lib="${id}"]`;
const editorEntry = '#members-list .member-option:nth-child(4)';
const reviewerEntry = '#members-list .member-option:nth-child(5)';

try {
  service = spawn(process.env.CUEBACK_PYTHON || 'python3', ['-c', serverCode, root, JSON.stringify(users)], {
    cwd: new URL('..', import.meta.url), env: {...process.env, PYTHONDONTWRITEBYTECODE: '1'}, stdio: ['ignore', 'pipe', 'pipe'],
  });
  service.stderr.on('data', bytes => { serviceLog = (serviceLog + bytes).slice(-1400); });
  const stdout = createInterface({input: service.stdout});
  const {url, main, other} = JSON.parse(await Promise.race([
    new Promise((resolve, reject) => { stdout.once('line', resolve); service.once('error', reject); service.once('exit', () => reject(new Error(serviceLog))); }),
    delay(8000, undefined, {ref: false}).then(() => { throw new Error(`Test server did not start: ${serviceLog}`); }),
  ]));
  assert.equal(new URL(url).hostname, '127.0.0.1');
  const flags = ['--headless', '--remote-debugging-pipe', `--user-data-dir=${join(root, 'profile')}`, '--disable-background-networking',
    '--disable-extensions', '--no-first-run', '--no-proxy-server', '--password-store=basic', '--disable-gpu', 'about:blank'];
  if (process.getuid?.() === 0) flags.unshift('--no-sandbox');
  chrome = spawn(process.env.CUEBACK_CHROME || 'google-chrome', flags, {stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe']});
  readChrome();
  const targets = await cdp('Target.getTargets');
  const page = await openPage(url, undefined, targets.targetInfos.find(item => item.type === 'page').targetId);
  await login(page, admin);
  await waitFor(page, "document.querySelectorAll('.member-access').length === 2");
  assert.equal(memberRequests.length, 0);
  assert.ok(await js(page, `!document.body.textContent.includes(${JSON.stringify(admin)})`));

  await click(page, '#connection-open');
  await waitFor(page, "document.querySelector('#connection-dialog').open");
  assert.equal(await js(page, "document.querySelector('#connection-url').value"), url);
  assert.equal(await js(page, "document.querySelector('#connection-command').value"), `cueback login --url '${url}'`);
  assert.ok(await js(page, "document.querySelector('#connection-hint').textContent.includes('仅在服务器本机')"));
  await key(page, 'Escape');

  const apiPath = `/api/libraries/${main}/members`;
  const entry = mainEntry(main);
  await js(page, `document.querySelector(${JSON.stringify(entry)}).focus()`);
  await key(page, 'Enter');
  await waitFor(page, memberCount(5));
  assert.equal(await js(page, 'document.activeElement.id'), 'members-title');
  assert.equal(await js(page, "document.querySelector('#members-library').textContent"), '主片库');
  assert.deepEqual(await snapshot(page), [
    [admin, true, true, '固定配置（只读）'], [fixed, true, true, '固定配置（只读）'],
    [blocked, false, true, '不允许工作台管理'], [viewer, false, false, ''], [reviewerName, false, false, ''],
  ]);
  assert.ok(await js(page, "document.querySelector('#members-save').disabled && document.querySelector('#all-libraries').getAttribute('aria-pressed') === 'true'"));
  await key(page, 'Tab');
  assert.equal(await js(page, 'document.activeElement.getAttribute("aria-label")'), '关闭成员访问');
  await key(page, 'Tab');
  assert.ok(await js(page, `document.activeElement.matches('${editorEntry} input') && document.activeElement.matches(':focus-visible')`));
  await key(page, ' ', 'Space');
  assert.ok((await snapshot(page))[3][1]);
  // The periodic library refresh can replace the original button while the dialog is open.
  await js(page, "window.memberTrigger = document.querySelector('.member-access'); document.querySelector('#refresh-libraries').click()");
  await waitFor(page, '!window.memberTrigger.isConnected');
  await key(page, 'Escape');
  await waitFor(page, cleared);
  assert.ok(await js(page, `document.activeElement.matches(${JSON.stringify(entry)})`));
  assert.equal(memberRequests.filter(request => request.method === 'POST').length, 0);

  const context = await cdp('Target.createBrowserContext');
  const viewerPage = await openPage(url, context.browserContextId);
  await login(viewerPage, viewer);
  await waitFor(viewerPage, "document.querySelector('#empty-title').textContent.includes('没有可访问的片库')");
  assert.equal(memberRequests.filter(request => request.page === viewerPage).length, 0);
  assert.equal(await js(viewerPage, `fetch(${JSON.stringify(apiPath)}).then(r => r.status)`), 403);

  await click(page, entry);
  await waitFor(page, memberCount(5));
  assert.equal((await snapshot(page))[3][1], false);
  await click(page, editorEntry);
  await click(page, '#members-save');
  await waitFor(page, `${cleared} && document.querySelector('#library-note').textContent.includes('已保存')`);
  const posts = () => memberRequests.filter(request => request.page === page && request.method === 'POST').map(request => JSON.parse(request.postData));
  const firstSave = posts();
  assert.equal(firstSave.length, 1);
  assert.deepEqual(Object.keys(firstSave[0]).sort(), ['granted', 'revision']);
  assert.deepEqual(firstSave[0].granted, [viewer]);
  assert.equal(typeof firstSave[0].revision, 'string');
  await click(viewerPage, '#refresh-libraries');
  await waitFor(viewerPage, "document.querySelector('#library-list .library-select strong')?.textContent === '主片库'");
  assert.ok(await js(viewerPage, "!document.querySelector('.member-access') && !document.querySelector('#members-list').children.length"));
  assert.ok(await js(viewerPage, `!document.body.textContent.includes(${JSON.stringify(admin)}) && !document.body.textContent.includes(${JSON.stringify(blocked)})`));

  await click(page, entry);
  await waitFor(page, memberCount(5));
  await click(page, reviewerEntry);
  const headers = {Authorization: `Bearer ${tokens[admin]}`, 'Content-Type': 'application/json'};
  const current = await fetch(url + apiPath, {headers}).then(response => response.json());
  const written = await fetch(url + apiPath, {headers, method: 'POST', body: JSON.stringify({revision: current.revision, granted: [viewer, reviewerName]})});
  assert.equal(written.status, 200);
  await click(page, '#members-save');
  await waitFor(page, `${dialogOpen} && document.querySelector('#members-status').textContent.includes('重新选择')`);
  assert.ok(await js(page, "document.querySelector('#members-save').disabled && document.activeElement.id === 'members-reload' && !document.querySelector('#members-list').children.length"));
  await click(page, '#members-reload');
  await waitFor(page, memberCount(5));
  assert.deepEqual((await snapshot(page)).slice(3).map(row => row[1]), [true, true]);
  await click(page, editorEntry);
  await click(page, '#members-save');
  await waitFor(page, cleared);
  assert.deepEqual(posts().at(-1).granted, [reviewerName]);
  await click(viewerPage, '#refresh-libraries');
  await waitFor(viewerPage, "!document.querySelector('#library-list .library-select')");

  await holdResponse(page, 'GET', {status: 401});
  await click(page, entry);
  await waitFor(page, 'window.heldMembers?.release');
  assert.ok(await js(page, "document.querySelector('#members-status').textContent.includes('读取') && document.querySelector('#members-save').disabled"));
  await key(page, 'Escape');
  await waitFor(page, cleared);
  assert.ok(await js(page, 'window.heldMembers.signal.aborted'));
  await click(page, mainEntry(other));
  await waitFor(page, memberCount(5));
  await releaseResponse(page);
  assert.ok(await js(page, `${dialogOpen} && !document.querySelector('#login-dialog').open && document.querySelector('#members-library').textContent === '参考片库'`));
  assert.deepEqual((await snapshot(page))[1], [fixed, false, false, '']);
  await click(page, '#members-cancel');

  await holdResponse(page, 'GET', {status: 500});
  await click(page, entry);
  await waitFor(page, 'window.heldMembers?.release');
  await releaseResponse(page);
  await waitFor(page, "document.querySelector('#members-status').textContent.includes('读取失败') && !document.querySelector('#members-reload').hidden");
  await click(page, '#members-reload');
  await waitFor(page, memberCount(5));
  await click(page, editorEntry);
  await holdResponse(page, 'POST', {status: 503});
  await click(page, '#members-save');
  await waitFor(page, 'window.heldMembers?.release');
  assert.ok(await js(page, "document.querySelector('#members-save').disabled && document.querySelector('#members-fields').disabled"));
  await releaseResponse(page);
  await waitFor(page, "document.querySelector('#members-status').textContent.includes('保存失败') && !document.querySelector('#members-save').disabled");
  assert.ok((await snapshot(page))[3][1]);
  await click(page, '#members-save');
  await waitFor(page, "!document.querySelector('#members-reload').hidden && document.querySelector('#members-status').textContent.includes('重新选择')");
  await click(page, '#members-reload');
  await waitFor(page, memberCount(5));
  await click(page, editorEntry);
  await click(page, '#members-save');
  await waitFor(page, cleared);

  await resize(page, 375, 780, true);
  await click(page, '[data-view=libraries]');
  await click(page, entry);
  await waitFor(page, memberCount(5));
  const fits = (width, height) => `(() => {
    const dialog = document.querySelector('#members-dialog');
    const content = document.querySelector('.members-content');
    const bounds = dialog.getBoundingClientRect();
    return document.documentElement.scrollWidth <= ${width} && dialog.scrollWidth <= dialog.clientWidth &&
      bounds.height <= ${height} && content.scrollWidth <= content.clientWidth &&
      document.querySelector('#members-save').getBoundingClientRect().bottom < bounds.bottom;
  })()`;
  assert.ok(await js(page, fits(375, 780)));
  await resize(page, 780, 375, true);
  await cdp('Emulation.setEmulatedMedia', {features: [{name: 'prefers-reduced-motion', value: 'reduce'}]}, page);
  assert.ok(await js(page, fits(780, 375)));
  await click(page, reviewerEntry);
  await click(page, '#members-save');
  await waitFor(page, cleared);
  assert.deepEqual(posts().at(-1).granted, []);

  await holdResponse(page, 'GET', {status: 200, body: {revision: 'empty-test-snapshot', members: []}});
  await click(page, entry);
  await waitFor(page, 'window.heldMembers?.release');
  await releaseResponse(page);
  await waitFor(page, "document.querySelector('#members-status').textContent === '暂无团队成员。'");
  assert.ok(await js(page, "document.querySelector('#members-save').disabled && document.querySelector('#members-fields').hidden"));
  await click(page, '#members-cancel');

  await holdResponse(page, 'GET', {status: 200, body: {revision: 'read-only-snapshot', members: [
    {name: fixed, access: 'fixed', editable: true}, {name: blocked, access: 'granted', editable: false},
  ]}});
  await click(page, entry);
  await waitFor(page, 'window.heldMembers?.release');
  await releaseResponse(page);
  await waitFor(page, memberCount(2));
  assert.deepEqual((await snapshot(page)).map(row => row.slice(1, 3)), [[true, true], [true, true]]);
  assert.ok(await js(page, "document.querySelector('#members-save').disabled && document.querySelector('#members-status').textContent.includes('没有可在工作台编辑的成员')"));
  await click(page, '#members-cancel');

  await click(page, entry);
  await waitFor(page, memberCount(5));
  await click(page, editorEntry);
  const settings = JSON.parse(readFileSync(config, 'utf8'));
  function setManager(manage) {
    settings.users[0].manage = manage;
    const replacement = join(root, 'team-replacement.json');
    writeFileSync(replacement, JSON.stringify(settings));
    assert.equal(realpathSync(replacement), replacement);
    assert.equal(realpathSync(config), config);
    renameSync(replacement, config);
  }
  setManager(false);
  await click(page, '#members-save');
  await waitFor(page, `${cleared} && !document.querySelector('.member-access') && document.querySelector('#library-note').textContent.includes('没有管理')`);
  assert.ok(await js(page, `!document.body.textContent.includes(${JSON.stringify(admin)})`));
  setManager(true);
  await click(page, '#refresh-libraries');
  await waitFor(page, "document.querySelectorAll('.member-access').length === 2");

  await holdResponse(page, 'POST');
  await click(page, entry);
  await waitFor(page, memberCount(5));
  await click(page, editorEntry);
  await click(page, '#members-save');
  await waitFor(page, 'window.heldMembers?.release');
  const sameAccountPage = await openPage(url);
  await waitFor(sameAccountPage, "!document.querySelector('#library-access')?.hidden && document.querySelectorAll('.member-access').length === 2");
  await click(sameAccountPage, '#library-access');
  await click(sameAccountPage, '#switch-account');
  await login(sameAccountPage, fixed);
  await waitFor(page, `${cleared} && !document.querySelector('.member-access') && document.querySelectorAll('#library-list .scan').length === 1`);
  assert.ok(await js(page, 'window.heldMembers.signal.aborted'));
  await cdp('Page.bringToFront', {}, page);
  await releaseResponse(page);
  assert.ok(await js(page, `!document.body.textContent.includes(${JSON.stringify(admin)}) && !document.querySelector('#library-note').textContent.includes('已保存')`));
  await click(sameAccountPage, '#library-access');
  await click(sameAccountPage, '#switch-account');
  await login(sameAccountPage, admin);
  await waitFor(page, "document.querySelectorAll('.member-access').length === 2");
  await click(page, '[data-view=libraries]');
  await click(page, entry);
  await waitFor(page, memberCount(5));
  assert.equal(await js(page, "fetch('/api/logout', {method:'POST'}).then(response => response.status)"), 200);
  await click(page, editorEntry);
  await click(page, '#members-save');
  await waitFor(page, `${cleared} && document.querySelector('#login-dialog').open && !document.querySelector('.member-access')`);
  assert.deepEqual(pageErrors, []);
  console.log('Team members passed: browser keyboard and phone layouts, grant and revoke, revision conflict, request recovery, permission loss, account switching and session expiry.');
} finally {
  if (chrome?.pid) {
    try { await cdp('Browser.close'); } catch {}
  }
  await shutdown(chrome);
  await shutdown(service);
  assert.equal(dirname(realpathSync(root)), temp);
  assert.ok(basename(root).startsWith('cueback-members-ui-'));
  rmSync(root, {recursive: true, force: true, maxRetries: 12, retryDelay: 200});
}
