// Real Chrome and a loopback CueBack service. Uses temporary lightweight media and no npm dependencies.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {mkdtempSync, realpathSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {basename, dirname, join} from 'node:path';
import {createInterface} from 'node:readline';
import {setTimeout as delay} from 'node:timers/promises';

const serverCode = String.raw`
import json
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from cueback.access import digest
from cueback.catalog import Catalog
from cueback.server import Application, Server

root = Path(sys.argv[1])
media = root / 'media'
data = root / 'data'
config = root / 'team.json'
catalog = Catalog(data)


def library(name, paths):
    directory = media / name
    for relative in paths:
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(relative.encode())
    key = catalog.add_library(str(directory))['id']
    with patch('cueback.catalog._duration_ms', return_value=9000):
        catalog.scan(key)
    return key


main = library('主片库', [f'影片 {n:03d}.mp4' for n in range(1, 66)] + [f'cut-{n}/同名.mp4' for n in range(4)] + ['已移除.mp4'])
other = library('参考片库', [f'影片 {n:03d}.mp4' for n in range(66, 127)] + [f'cut-{n}/同名.mp4' for n in range(2)])
private = library('私有片库', ['专属影片.mp4'])
(media / '主片库' / '已移除.mp4').unlink()
config.write_text(json.dumps({'roots': [str(media)], 'users': [
    {'name': 'editor', 'libraries': [main, other], 'token_sha256': digest('browse-editor')},
    {'name': 'reviewer', 'libraries': [private], 'token_sha256': digest('browse-reviewer')},
]}), encoding='utf-8')
with closing(Application(data, config)) as app, Server(('127.0.0.1', 0), app) as server:
    # The fixtures are sufficient for file identity checks. Skip FFmpeg previews in this UI test.
    with patch.object(app.previews, 'prepare', return_value={'state': 'error'}):
        print(json.dumps({'url': server.public_url, 'main': main, 'other': other}), flush=True)
        server.serve_forever()
`;

// Delay replies independently of fetch's AbortSignal to exercise stale-response guards.
const slowReplies = `
  const nativeFetch = window.fetch.bind(window);
  window.browseRequests = [];
  window.heldBrowses = [];
  window.holdBrowse = false;
  window.failBrowse = false;
  window.fetch = async (path, options = {}) => {
    if (path !== '/api/browse') return nativeFetch(path, options);
    const body = JSON.parse(options.body);
    browseRequests.push({ body, sameOrigin: new URL(path, location.href).origin === location.origin });
    if (body.cursor && failBrowse) {
      failBrowse = false;
      return new Response(JSON.stringify({error:'暂时无法读取。'}), {status:503});
    }
    if (!body.cursor || !holdBrowse) return nativeFetch(path, options);
    holdBrowse = false;
    const response = await nativeFetch(path, {...options, signal: undefined});
    return new Promise(resolve => heldBrowses.push(() => resolve(response)));
  };
`;

const temp = realpathSync(tmpdir());
const root = realpathSync(mkdtempSync(join(temp, 'cueback-browse-ui-')));
const pageErrors = [];
const pending = new Map();
let service, chrome, session, sequence = 0, serviceLog = '';

function cdp(method, params = {}, sessionId = session) {
  const id = ++sequence;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pending.delete(id); reject(new Error(`Chrome timed out: ${method}`)); }, 8000);
    pending.set(id, {resolve, reject, timer});
    chrome.stdio[3].write(JSON.stringify({id, method, params, sessionId}) + '\0');
  });
}

function readChrome() {
  function stop(error) {
    for (const call of pending.values()) { clearTimeout(call.timer); call.reject(error); }
    pending.clear();
  }
  chrome.on('error', stop);
  chrome.on('exit', () => stop(new Error('Chrome exited')));
  let buffer = Buffer.alloc(0);
  chrome.stdio[4].on('data', (chunk) => {
    buffer = Buffer.concat([buffer, chunk]);
    for (let end; (end = buffer.indexOf(0)) >= 0;) {
      const item = JSON.parse(buffer.subarray(0, end).toString());
      buffer = buffer.subarray(end + 1);
      if (item.method === 'Runtime.exceptionThrown') pageErrors.push(item.params.exceptionDetails.exception?.description || item.params.exceptionDetails.text);
      const call = pending.get(item.id);
      if (!call) continue;
      pending.delete(item.id);
      clearTimeout(call.timer);
      if (item.error) call.reject(new Error(item.error.message));
      else call.resolve(item.result);
    }
  });
}

async function js(expression) {
  const result = await cdp('Runtime.evaluate', {expression, returnByValue:true, awaitPromise:true, userGesture:true});
  if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
  return result.result.value;
}

async function waitFor(expression) {
  const end = Date.now() + 12000;
  while (Date.now() < end) { if (await js(expression)) return; await delay(55); }
  const state = await js(`({count:document.querySelector('#result-count')?.textContent,
    browse:document.querySelector('#browse-note')?.textContent, empty:document.querySelector('#empty-title')?.textContent,
    login:document.querySelector('#login-dialog')?.open})`);
  throw new Error(`Timed out waiting for ${expression}. Page: ${JSON.stringify(state)}. Service: ${serviceLog}`);
}

async function click(selector) {
  const {x, y} = await js(`(() => {
    const element = document.querySelector(${JSON.stringify(selector)});
    if (!element?.getClientRects().length) throw new Error('Control not visible');
    element.scrollIntoView({block:'center'});
    const box = element.getBoundingClientRect();
    return {x:box.x + box.width / 2, y:box.y + box.height / 2};
  })()`);
  await cdp('Input.dispatchMouseEvent', {type:'mousePressed', x, y, button:'left', clickCount:1});
  await cdp('Input.dispatchMouseEvent', {type:'mouseReleased', x, y, button:'left', clickCount:1});
}

const countIs = (count) => `document.querySelectorAll('#result-list .candidate').length === ${count}`;
const titles = () => js("Array.from(document.querySelectorAll('.candidate-title'), node => node.textContent)");
async function submitQuery(query) {
  await js(`document.getElementById('query').value=${JSON.stringify(query)};document.getElementById('search-form').requestSubmit()`);
}
async function login(token) {
  await waitFor("document.getElementById('login-dialog').open");
  await js(`document.getElementById('token').value=${JSON.stringify(token)};document.getElementById('login-form').requestSubmit()`);
}
async function holdNextPage() {
  await js("window.rowsBeforePage = [...document.querySelector('#result-list').children]; window.holdBrowse = true");
  await click('#browse-more');
  await waitFor('window.heldBrowses.length === 1');
  assert.ok(await js("document.getElementById('browse-more').getAttribute('aria-disabled') === 'true' && document.getElementById('result-list').getAttribute('aria-busy') === 'true'"));
}
async function releasePage() {
  await js('heldBrowses.shift()()');
  // Fulfil the old response, including its JSON body, before checking the rendered state.
  await delay(100);
}

async function shutdown(child) {
  if (!child || child.exitCode !== null || child.signalCode !== null) return;
  const done = new Promise(resolve => child.once('exit', resolve));
  child.kill('SIGTERM');
  await Promise.race([done, delay(2000)]);
  if (child.exitCode === null && child.signalCode === null) { child.kill('SIGKILL'); await done; }
}

try {
  service = spawn(process.env.CUEBACK_PYTHON || 'python3', ['-c', serverCode, root], {
    env:{...process.env, PYTHONDONTWRITEBYTECODE:'1'}, stdio:['ignore','pipe','pipe'],
  });
  service.stderr.on('data', bytes => { serviceLog = (serviceLog + bytes).slice(-2000); });
  const lines = createInterface({input:service.stdout});
  const {url, main} = JSON.parse(await Promise.race([
    new Promise((resolve, reject) => {
      lines.once('line', resolve);
      service.once('error', reject);
      service.once('exit', () => reject(new Error(`Service exited: ${serviceLog}`)));
    }),
    delay(12000, null, {ref:false}).then(() => { throw new Error(`Service did not start: ${serviceLog}`); }),
  ]));
  assert.equal(new URL(url).hostname, '127.0.0.1');
  const flags = ['--headless', '--remote-debugging-pipe', `--user-data-dir=${join(root, 'profile')}`,
    '--disable-background-networking', '--disable-extensions', '--no-first-run', '--no-proxy-server',
    '--password-store=basic', '--disable-gpu', 'about:blank'];
  if (process.getuid?.() === 0) flags.unshift('--no-sandbox');
  chrome = spawn(process.env.CUEBACK_CHROME || 'google-chrome', flags, {
    stdio:['ignore','ignore','ignore','pipe','pipe'], detached:process.platform !== 'win32',
  });
  readChrome();
  const target = (await cdp('Target.getTargets')).targetInfos.find(item => item.type === 'page');
  session = (await cdp('Target.attachToTarget', {targetId:target.targetId, flatten:true})).sessionId;
  await cdp('Runtime.enable');
  await cdp('Page.enable');
  await cdp('Network.enable');
  await cdp('Page.addScriptToEvaluateOnNewDocument', {source:slowReplies});
  await cdp('Emulation.setDeviceMetricsOverride', {width:1280, height:850, deviceScaleFactor:1, mobile:false});
  const initial = await fetch(url, {signal:AbortSignal.timeout(4000)});
  assert.equal(initial.status, 200);
  await initial.arrayBuffer();
  await cdp('Page.navigate', {url:`${url}/`});
  await login('browse-editor');
  await waitFor(countIs(60));
  assert.equal(await js("document.getElementById('result-count').textContent"), '已加载 60 部影片');
  assert.equal(await js('browseRequests.length'), 1);
  await cdp('Network.emulateNetworkConditions', {
    offline:false, latency:180, downloadThroughput:128 * 1024, uploadThroughput:64 * 1024,
  });
  await holdNextPage();
  const selected = await js("document.getElementById('film-title').textContent");
  const requests = await js('browseRequests.length');
  await js("document.getElementById('browse-more').click();document.getElementById('browse-more').click()");
  assert.equal(await js('browseRequests.length'), requests);
  assert.ok(await js(countIs(60)));
  await releasePage();
  await waitFor(countIs(120));
  await cdp('Network.emulateNetworkConditions', {offline:false, latency:0, downloadThroughput:-1, uploadThroughput:-1});
  assert.ok(await js("rowsBeforePage.every((row, i) => row === document.getElementById('result-list').children[i])"));
  assert.equal(await js("document.getElementById('film-title').textContent"), selected);
  assert.equal(await js("document.activeElement.querySelector('.candidate-title').textContent"), (await titles())[60]);
  await js('window.failBrowse = true');
  await click('#browse-more');
  await waitFor("document.getElementById('browse-note').textContent.includes('暂时无法读取')");
  assert.ok(await js(countIs(120)));
  await click('#browse-more');
  await waitFor(countIs(132));
  assert.ok(await js("document.getElementById('browse-more').hidden && document.getElementById('browse-note').textContent === '已显示全部可用影片'"));
  const allTitles = await titles();
  assert.equal(allTitles.filter(title => title === '同名').length, 6);
  assert.equal(new Set(allTitles).size, 127);
  assert.ok(!allTitles.includes('专属影片') && !allTitles.includes('已移除'));
  assert.equal(await js("new Set([...document.querySelectorAll('#result-list .candidate')].map(row => row.dataset.film)).size"), 132);
  assert.ok(await js('browseRequests.every(request => request.sameOrigin)'));

  await click('#save');
  await waitFor("document.getElementById('save').getAttribute('aria-pressed') === 'true'");
  await click('#all-favorites');
  await waitFor(countIs(1));
  assert.deepEqual(await titles(), [selected]);
  assert.ok(await js("document.getElementById('browse-controls').hidden"));
  await submitQuery('126');
  await waitFor(`${countIs(1)} && document.querySelector('.candidate-title')?.textContent === '影片 126'`);
  assert.ok(await js("document.getElementById('browse-controls').hidden"));
  await submitQuery('');
  await waitFor(countIs(60));
  await holdNextPage();
  await click('#favorite-filter');
  await releasePage();
  assert.deepEqual(await titles(), [selected]);
  await click('#favorite-filter');
  assert.ok(await js(countIs(60)));
  await holdNextPage();
  await click('#all-favorites');
  await waitFor(countIs(1));
  await releasePage();
  assert.deepEqual(await titles(), [selected]);
  await submitQuery('');
  await waitFor(countIs(60));
  await holdNextPage();
  await submitQuery('126');
  await waitFor(`${countIs(1)} && document.querySelector('.candidate-title')?.textContent === '影片 126'`);
  await releasePage();
  assert.deepEqual(await titles(), ['影片 126']);
  await submitQuery('');
  await waitFor(countIs(60));
  await holdNextPage();
  await click(`.library-select[data-lib="${main}"]`);
  await waitFor(`${countIs(60)} && document.querySelectorAll('.candidate-meta')[0]?.textContent.includes('主片库') && document.querySelectorAll('.candidate-meta')[59]?.textContent.includes('主片库')`);
  await releasePage();
  assert.ok(await js(countIs(60)));
  await click('#browse-more');
  await waitFor(countIs(69));
  assert.ok(await js("Array.from(document.querySelectorAll('.candidate-meta')).every(node => node.textContent.includes('主片库'))"));

  await click('#all-libraries');
  await waitFor(countIs(60));
  await cdp('Emulation.setDeviceMetricsOverride', {width:375, height:820, deviceScaleFactor:1, mobile:true});
  await cdp('Emulation.setEmulatedMedia', {features:[{name:'prefers-reduced-motion', value:'reduce'}]});
  assert.ok(await js("document.documentElement.scrollWidth <= 375 && document.getElementById('browse-more').getBoundingClientRect().height >= 44"));
  await holdNextPage();
  await js(`(async () => {
    const result = await fetch('/api/logout', {method:'POST'});
    if (!result.ok) throw new Error('Failed to log out the test session');
    const channel = new BroadcastChannel('cueback-session');
    channel.postMessage('changed'); channel.close();
  })()`);
  await waitFor("document.getElementById('login-dialog').open && document.getElementById('browse-controls').hidden");
  await releasePage();
  assert.ok(await js(countIs(0)));
  await login('browse-reviewer');
  await waitFor(`${countIs(1)} && document.querySelector('.candidate-title')?.textContent === '专属影片'`);
  assert.ok(await js("document.getElementById('browse-more').hidden"));
  assert.deepEqual(pageErrors, []);
  console.log('Chrome browse passed: 60/60/12, same-title films, retry, scope and logout races, favorites, search, 375px reduced-motion layout.');
} finally {
  if (chrome) {
    if (chrome.exitCode === null && chrome.signalCode === null) { try { await cdp('Browser.close'); } catch {} }
    await shutdown(chrome);
    if (process.platform !== 'win32' && Number.isInteger(chrome.pid) && chrome.pid > 1) {
      try { process.kill(-chrome.pid, 'SIGTERM'); } catch (error) { if (error.code !== 'ESRCH') throw error; }
    }
  }
  await shutdown(service);
  assert.equal(dirname(realpathSync(root)), temp);
  assert.ok(basename(root).startsWith('cueback-browse-ui-'));
  rmSync(root, {recursive:true, force:true, maxRetries:12, retryDelay:250});
}
