// Real browser smoke test, no npm dependencies. Requires Chrome, FFmpeg and Python.
import assert from 'node:assert/strict';
import {spawn, spawnSync} from 'node:child_process';
import {appendFileSync, mkdtempSync, mkdirSync, readFileSync, writeFileSync, rmSync, realpathSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join, dirname, basename} from 'node:path';
import {createInterface} from 'node:readline';
import {setTimeout as delay} from 'node:timers/promises';

const root = realpathSync(mkdtempSync(join(tmpdir(), 'cueback-ui-smoke-')));
const tempRoot = realpathSync(tmpdir());
assert.equal(dirname(root), tempRoot);
assert.ok(basename(root).startsWith('cueback-ui-smoke-'));
const media = join(root, 'media'); mkdirSync(media);
const model = process.env.CUEBACK_TEST_MODEL;
const sceneQuery = '男主与女主深情对视，慢慢靠近对方，脸越凑越近，即将吻在一起';
function makeVideo(args) {
  const result = spawnSync('ffmpeg', ['-nostdin', '-v', 'error', ...args], {encoding:'utf8'});
  assert.equal(result.status, 0, result.stderr);
}
function makeFixtures() {
  if (!model) {
    makeVideo(['-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=24:duration=5',
      '-c:v', 'libx264', '-threads', '1', '-pix_fmt', 'yuv420p', join(media, '站台.mp4')]);
    writeFileSync(join(media, '站台.srt'), '1\n00:00:01,000 --> 00:00:03,000\n两人慢慢靠近\n');
    return;
  }
  const page = readFileSync(new URL('../CueBack-片段播放示例.html', import.meta.url), 'utf8');
  const match = page.match(/<script type="application\/json" id="media-library">(.*?)<\/script>/s);
  assert.ok(match, 'Missing committed storyboard media');
  const clips = JSON.parse(match[1]);
  for (const [key, preroll] of [['a', 2], ['b', 0]]) {
    const prefix = 'data:video/mp4;base64,';
    const inputs = ['clip', 'tail'].map(part => {
      const data = clips[key][part];
      assert.ok(data.startsWith(prefix));
      const path = join(root, `${key}-${part}.mp4`);
      writeFileSync(path, Buffer.from(data.slice(prefix.length), 'base64'));
      return path;
    });
    // Rejoin the storyboard and its continuation, then extend it to test resuming after out-point.
    makeVideo(['-i', inputs[0], '-i', inputs[1], '-f', 'lavfi', '-i', 'smptebars=s=384x216:r=24:d=8',
      '-filter_complex', `[0:v]tpad=start_mode=clone:start_duration=${preroll},scale=384:216,setsar=1[scene];`
        + '[1:v]scale=384:216,setsar=1[tail];[scene][tail][2:v]concat=n=3:v=1:a=0',
      '-an', '-c:v', 'libx264', '-threads', '1', '-pix_fmt', 'yuv420p', join(media, `asset-${key}.mp4`)]);
  }
  makeVideo(['-f', 'lavfi', '-i', 'color=blue:s=320x180:r=24:d=3', '-c:v', 'libx264',
    '-threads', '1', '-pix_fmt', 'yuv420p', join(media, 'asset-c.mp4')]);
}
const python = process.env.CUEBACK_PYTHON || 'python3';
const chromePath = process.env.CUEBACK_CHROME || 'google-chrome';
let service;
let chrome, stderr = '', buffer = Buffer.alloc(0), nextId = 0, session;
const pending = new Map();
function call(method, params={}, sessionId=session) {
  const id = ++nextId;
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => { pending.delete(id); reject(Error(`CDP ${method} timed out`)); }, 12000);
    pending.set(id, {resolve, reject, timeout});
    chrome.stdio[3].write(JSON.stringify({id,method,params,sessionId})+'\0');
  });
}
async function js(expression) {
  const response = await call('Runtime.evaluate', {expression, returnByValue:true, awaitPromise:true, userGesture:true});
  if (response.exceptionDetails) throw Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
  return response.result.value;
}
async function waitFor(expression, milliseconds=15000) {
  const end=Date.now()+milliseconds;
  while(Date.now()<end) { if(await js(expression)) return; await delay(100); }
  throw Error(`Timed out waiting for ${expression}`);
}
async function click(selector) {
  const {x,y}=await js(`(()=>{const e=document.querySelector(${JSON.stringify(selector)}); if(!e)throw Error('missing element'); e.scrollIntoView({block:'center'}); const r=e.getBoundingClientRect(); return {x:r.x+r.width/2,y:r.y+r.height/2}})()`);
  await call('Input.dispatchMouseEvent',{type:'mousePressed',x,y,button:'left',clickCount:1});
  await call('Input.dispatchMouseEvent',{type:'mouseReleased',x,y,button:'left',clickCount:1});
}
async function holdResultRequest(path) {
  await js(`(() => {
    const fetch = window.fetch;
    window.fetch = (url, options) => {
      if (url !== ${JSON.stringify(path)}) return fetch(url, options);
      window.fetch = fetch;
      return new Promise(resolve => { window.heldResult = {resolve, signal: options.signal}; });
    };
  })()`);
}
async function deliverSupersededResult(status, body) {
  assert.ok(await js('window.heldResult.signal.aborted'));
  await js(`(() => {
    window.heldResult.resolve(new Response(JSON.stringify(${JSON.stringify(body)}), {status: ${status}}));
    delete window.heldResult;
    return new Promise(resolve => setTimeout(resolve, 0));
  })()`);
}
async function shutdown(process) {
  if (!process || process.exitCode!==null || process.signalCode!==null) return;
  const done = new Promise(resolve => process.once('exit', resolve));
  process.kill('SIGTERM');
  await Promise.race([done, delay(3000)]);
  if (process.exitCode===null && process.signalCode===null) { process.kill('SIGKILL'); await done; }
}
try {
  makeFixtures();
  const args = ['-m', 'cueback', 'serve', '--data-dir', join(root, 'data')];
  if (model) args.push('--model', model);
  const env = {...process.env};
  delete env.CUEBACK_MODEL;
  service = spawn(python, args, {env, stdio:['ignore','pipe','pipe']});
  service.stderr.on('data', bytes => { stderr = (stderr + bytes).slice(-2000); });
  const first = createInterface({input:service.stdout});
  const start = await Promise.race([
    new Promise((resolve,reject) => {first.once('line',resolve);service.once('error',reject);service.once('exit',()=>reject(Error(`Service exited: ${stderr}`)));}),
    new Promise((_,reject) => { const timer=setTimeout(()=>reject(Error(`Service failed to start: ${stderr}`)), model ? 90000 : 12000); timer.unref(); })
  ]);
  const launch = JSON.parse(start).url;
  assert.equal(new URL(launch).hostname,'127.0.0.1');
  const flags=['--headless','--remote-debugging-pipe',`--user-data-dir=${join(root,'profile')}`,
    '--disable-background-networking','--disable-extensions','--no-first-run','--mute-audio',
    '--no-proxy-server','--password-store=basic','--disable-gpu','about:blank'];
  if (process.getuid?.()===0) flags.unshift('--no-sandbox');
  chrome=spawn(chromePath,flags,{stdio:['ignore','ignore','pipe','pipe','pipe'], detached:process.platform!=='win32'});
  chrome.once('exit', () => {
    for (const p of pending.values()) { clearTimeout(p.timeout); p.reject(Error('Chrome exited')); }
    pending.clear();
  });
  chrome.stdio[4].on('data',chunk=>{
    buffer=Buffer.concat([buffer,chunk]);
    for(let n;(n=buffer.indexOf(0))!==-1;){
      const message=JSON.parse(buffer.subarray(0,n).toString()); buffer=buffer.subarray(n+1);
      if(!pending.has(message.id))continue;
      const p=pending.get(message.id);pending.delete(message.id);clearTimeout(p.timeout);
      if(message.error)p.reject(Error(message.error.message));else p.resolve(message.result);
    }
  });
  const targets=await call('Target.getTargets');
  const target=targets.targetInfos.find(item=>item.type==='page'); assert.ok(target);
  session=(await call('Target.attachToTarget',{targetId:target.targetId,flatten:true})).sessionId;
  await call('Runtime.enable');await call('Page.enable');
  await call('Emulation.setDeviceMetricsOverride',{width:1280,height:850,deviceScaleFactor:1,mobile:false});
  await call('Page.navigate',{url:launch});
  await waitFor("document.querySelector('#service')?.textContent.includes('个人')");
  await click('#add-library');
  await js(`document.getElementById('library-path').value=${JSON.stringify(media)}; document.getElementById('library-form').requestSubmit()`);
  const count = model ? 3 : 1;
  await waitFor(`document.querySelectorAll('.candidate').length === ${count}`, model ? 300000 : 20000);
  if (model) await waitFor("document.querySelector('#library-list .library-select small')?.textContent.startsWith('可检索')",300000);
  await js(`document.getElementById('query').value=${JSON.stringify(model ? sceneQuery : '慢慢靠近')};document.getElementById('search-form').requestSubmit()`);
  const evidence = model ? '余弦' : '慢慢靠近';
  await waitFor(`document.querySelector('.candidate .evidence')?.textContent.includes(${JSON.stringify(evidence)})`,30000);
  await waitFor(`document.querySelectorAll('.candidate[data-state="ready"] img:not([hidden])').length === ${count}`,30000);
  await waitFor("!document.getElementById('screen-poster').hidden");
  assert.ok(await js("!document.querySelector('video') || document.querySelector('video').paused"));
  assert.equal(await js("document.getElementById('clock').textContent"), '00:00.000');
  if (model) {
    const titles = await js("Array.from(document.querySelectorAll('.candidate-title'), e => e.textContent)");
    assert.deepEqual(titles.slice(0, 2).sort(), ['asset-a', 'asset-b']);
    console.log('Natural-language candidate order:', titles.join(', '));
  }
  await click('.candidate');
  await waitFor("document.querySelector('video')?.currentTime > 0.1");
  await waitFor("document.querySelector('video')?.ended && !document.getElementById('end-actions').hidden",25000);
  const position = await js("document.getElementById('play-state').textContent");
  assert.ok(position.includes(model ? '16.000' : '03.000'), position);
  assert.ok(await js("document.querySelector('video').paused && !document.getElementById('continue').hidden"));
  const previewPath = await js("new URL(document.querySelector('video').currentSrc).pathname");
  await click('#continue');
  await waitFor("document.getElementById('play-state').textContent.includes('续看原片')",10000);
  assert.equal(await js("new URL(document.querySelector('video').currentSrc).pathname"), previewPath.replace(/\/preview$/, '/continue'));

  const selectedTitle = await js("document.getElementById('film-title').textContent");
  assert.ok((model ? ['asset-a', 'asset-b'] : ['站台']).includes(selectedTitle));
  await click('#trim-open');
  assert.ok(await js("document.getElementById('trim-dialog').open"));
  assert.equal(await js('document.activeElement.id'), 'trim-start');
  const manualStart = model ? '00:05.000' : '00:01.250';
  const manualEnd = model ? '00:11.500' : '00:02.500';
  await js("document.getElementById('trim-end').value='00:00.000'");
  await click('#trim-submit');
  await waitFor("document.getElementById('trim-dialog').open && document.getElementById('trim-end').getAttribute('aria-invalid') === 'true'");
  await js(`document.getElementById('trim-start').value=${JSON.stringify(manualStart)};`
    + `document.getElementById('trim-end').value=${JSON.stringify(manualEnd)}`);
  await click('#trim-submit');
  await waitFor(`!document.getElementById('trim-dialog').open && document.getElementById('clock').textContent === ${JSON.stringify(manualStart)}`);
  await waitFor("!document.getElementById('play-toggle').disabled");
  assert.ok(await js("!document.querySelector('video') || document.querySelector('video').paused"));
  const manualId = await js("document.querySelector('#hit-list [aria-current=true]').dataset.clip");
  assert.notEqual(manualId, previewPath.split('/').at(-2));
  assert.ok(await js(`(() => {
    const rows = [...document.querySelectorAll('#hit-list button')];
    const manual = rows.findIndex(row => row.dataset.clip === ${JSON.stringify(manualId)});
    const [nextKey, returnKey, adjacent] = manual > 0
      ? ['ArrowUp', 'ArrowDown', rows[manual - 1]] : ['ArrowDown', 'ArrowUp', rows[1]];
    const watch = new MutationObserver(() => {});
    watch.observe(document.getElementById('hit-list'), {subtree: true, attributes: true, childList: true});
    const select = (row, key) => row.dispatchEvent(new KeyboardEvent('keydown', {key, bubbles: true, cancelable: true}));
    select(rows[manual], nextKey);
    const moved = document.activeElement === adjacent && adjacent.getAttribute('aria-current') === 'true';
    select(adjacent, returnKey);
    const returned = document.activeElement === rows[manual] && rows[manual].getAttribute('aria-current') === 'true';
    const changes = watch.takeRecords().filter(change => change.attributeName === 'aria-current');
    select(rows[manual], 'Home');
    watch.takeRecords();
    select(rows[0], 'ArrowUp');
    const edgeStayed = document.activeElement === rows[0] && watch.takeRecords().every(change => change.attributeName !== 'aria-current');
    select(rows[0], 'End');
    const reachedEnd = document.activeElement === rows.at(-1) && rows.at(-1).getAttribute('aria-current') === 'true';
    watch.disconnect();
    select(adjacent, returnKey);
    return moved && returned && changes.length === 4 && edgeStayed && reachedEnd
      && document.activeElement === rows[manual];
  })()`), 'Keyboard selection should repaint only the two selected hit states');
  await click('#save');
  await waitFor("document.getElementById('save').getAttribute('aria-pressed') === 'true'");
  await click('#favorite-filter');
  await waitFor("document.getElementById('favorite-filter').getAttribute('aria-pressed') === 'true'");
  assert.deepEqual(await js("Array.from(document.querySelectorAll('#hit-list [data-clip]'), row => row.dataset.clip)"), [manualId]);
  assert.equal(await js("document.getElementById('hit-count').textContent"), '1 段');
  await js(`(() => {
    const original = window.fetch;
    window.fetch = async (url, options) => {
      if (url !== '/api/libraries') return original(url, options);
      window.fetch = original;
      const response = await original(url, options), data = await response.json();
      data.libraries[0].name = 'Updated fixture name';
      return new Response(JSON.stringify(data), {status: response.status});
    };
    document.getElementById('refresh-libraries').click();
  })()`);
  await waitFor("document.querySelector('.candidate-meta')?.textContent.includes('Updated fixture name')");
  assert.equal(await js("document.querySelector('#hit-list [aria-current=true]').dataset.clip"), manualId);
  await js(`(() => {
    const list = document.getElementById('hit-list');
    window.focusedHitBeforeRefresh = list.firstElementChild;
    window.focusedHitBeforeRefresh.focus();
    document.getElementById('favorite-retry').click();
  })()`);
  await waitFor("document.querySelector('#hit-list [data-clip]') !== window.focusedHitBeforeRefresh");
  assert.equal(await js("document.activeElement?.dataset.clip"), manualId);
  assert.equal(await js("document.activeElement?.parentElement?.id"), 'hit-list');
  await click('#save');
  await waitFor("document.querySelectorAll('#result-list [data-clip]').length === 0 && document.getElementById('empty-title').textContent === '本次结果中没有收藏'");
  assert.equal(await js("document.querySelectorAll('#hit-list [data-clip]').length"), 0);
  await click('#favorite-filter');
  await waitFor("document.querySelectorAll('#hit-list [data-clip]').length >= 2");
  assert.equal(await js("document.querySelector('#hit-list [aria-current=true]').dataset.clip"), manualId);
  await click('#save');
  await waitFor("document.getElementById('save').getAttribute('aria-pressed') === 'true'");
  await click('#play-toggle');
  await waitFor("document.querySelector('video')?.currentTime > 0.1");
  await waitFor("document.querySelector('video')?.ended && !document.getElementById('end-actions').hidden",15000);
  assert.ok((await js("document.getElementById('play-state').textContent")).includes(manualEnd));
  const manualPath = await js("new URL(document.querySelector('video').currentSrc).pathname");
  assert.equal(manualPath.split('/').at(-2), manualId);
  await click('#continue');
  await waitFor("document.getElementById('play-state').textContent.includes('续看原片')");
  assert.equal(await js("new URL(document.querySelector('video').currentSrc).pathname"), manualPath.replace(/\/preview$/, '/continue'));
  console.log(`Manual preview confirmed from ${manualStart} to ${manualEnd}, with favorite and matching continuation.`);

  if (model) {
    await click('.candidate:nth-of-type(2)');
    await waitFor("document.querySelector('video')?.currentTime > 0.1");
    assert.equal(await js("document.querySelectorAll('video').length"), 1);
    const switched = await js("new URL(document.querySelector('video').currentSrc).pathname");
    assert.ok(switched.endsWith('/preview') && switched !== previewPath);
    console.log(`Storyboard preview held at ${position} and continued the same clip. Switching selected a separate clip.`);
  }
  await js("document.getElementById('query').value='';document.getElementById('search-form').requestSubmit()");
  await waitFor(`document.querySelectorAll('.candidate').length === ${count} && !document.getElementById('result-count').textContent.includes('命中')`);
  await click('#all-favorites');
  await waitFor("document.querySelectorAll('.candidate').length === 1 && document.querySelector('#film-title')?.textContent");
  assert.equal(await js("document.querySelector('#hit-list [aria-current=true]').dataset.clip"), manualId);
  assert.equal(await js("document.getElementById('clock').textContent"), manualStart);
  await click('#play-toggle');
  await waitFor("document.querySelector('video')?.currentTime > 0.1");
  await waitFor("document.querySelector('video')?.ended",15000);
  assert.ok((await js("document.getElementById('play-state').textContent")).includes(manualEnd));
  await call('Page.reload');
  await waitFor("document.querySelector('#service')?.textContent.includes('个人') && !document.getElementById('all-favorites').disabled");
  await click('#all-favorites');
  await waitFor("document.querySelectorAll('.candidate').length === 1 && document.querySelector('#hit-list [aria-current=true]')");
  assert.equal(await js("document.querySelector('#hit-list [aria-current=true]').dataset.clip"), manualId);
  assert.equal(await js("document.getElementById('clock').textContent"), manualStart);

  const browse = "document.getElementById('query').value='';document.getElementById('search-form').requestSubmit()";
  const openFavorites = "document.getElementById('all-favorites').click()";
  await holdResultRequest('/api/search');
  await js(browse);
  await waitFor('Boolean(window.heldResult)');
  await js(openFavorites);
  await waitFor("document.querySelector('#hit-list [aria-current=true]')");
  await deliverSupersededResult(200, {results: []});
  assert.equal(await js("document.querySelector('#hit-list [aria-current=true]')?.dataset.clip"), manualId);
  assert.equal(await js("document.getElementById('all-favorites').getAttribute('aria-pressed')"), 'true');

  await holdResultRequest('/api/favorites/clips');
  await js(openFavorites);
  await waitFor('Boolean(window.heldResult)');
  await js(browse);
  await waitFor(`document.querySelectorAll('.candidate').length === ${count}`);
  await deliverSupersededResult(401, {error: 'expired response from the previous request'});
  assert.equal(await js("document.querySelectorAll('.candidate').length"), count);
  assert.equal(await js("document.getElementById('all-favorites').getAttribute('aria-pressed')"), 'false');

  // Use the real workbench controls with generated long-duration metadata and a local API stub.
  await js(`(() => {
    const original = window.fetch;
    window.fetch = async (url, options = {}) => {
      if (url === '/api/search') {
        const response = await original(url, options);
        const data = await response.json();
        const hit = data.results[0];
        if (hit) window.longFixture = Object.assign(hit, {
          id: 'long-source-fixture', start_ms: 360123456, play_start_ms: 360123456,
          end_ms: 360128456, duration_ms: 360130000
        });
        return new Response(JSON.stringify(data), {status: response.status, headers: {'Content-Type': 'application/json'}});
      }
      if (url === '/api/favorites' && options.method === 'POST' && JSON.parse(options.body).id === 'long-source-fixture') {
        return new Response('{"saved":true}', {status: 200});
      }
      if (String(url).endsWith('/trim')) {
        window.longTrimRequest = JSON.parse(options.body);
        const clip = {...window.longFixture, id: 'long-trim-fixture', kind: 'manual',
          start_ms: window.longTrimRequest.start_ms, play_start_ms: window.longTrimRequest.start_ms,
          end_ms: window.longTrimRequest.end_ms};
        return new Response(JSON.stringify({clip}), {status: 201, headers: {'Content-Type': 'application/json'}});
      }
      return original(url, options);
    };
    window.restoreFixtureFetch = () => { window.fetch = original; };
    document.getElementById('query').value = ${JSON.stringify(model ? sceneQuery : '慢慢靠近')};
    document.getElementById('search-form').requestSubmit();
  })()`);
  await waitFor("document.getElementById('clock').textContent === '100:02:03.456'");
  await click('#save');
  await waitFor("document.getElementById('save').getAttribute('aria-pressed') === 'true'");
  await click('#favorite-filter');
  await waitFor("document.getElementById('favorite-filter').getAttribute('aria-pressed') === 'true'");
  await click('#trim-open');
  assert.equal(await js("document.getElementById('trim-start').value"), '100:02:03.456');
  assert.equal(await js("document.getElementById('trim-end').value"), '100:02:08.456');
  await click('#trim-submit');
  await waitFor("!document.getElementById('trim-dialog').open && Boolean(window.longTrimRequest)");
  assert.deepEqual(await js('window.longTrimRequest'), {start_ms: 360123456, end_ms: 360128456});
  assert.equal(await js("document.getElementById('favorite-filter').getAttribute('aria-pressed')"), 'false');
  assert.equal(await js("document.querySelector('#hit-list [aria-current=true]').dataset.clip"), 'long-trim-fixture');
  await js('window.restoreFixtureFetch()');

  await call('Emulation.setDeviceMetricsOverride',{width:375,height:820,deviceScaleFactor:1,mobile:true});
  assert.ok(await js('document.documentElement.scrollWidth <= 375'));
  // Only mutate the generated fixture inside this test's private temporary root.
  appendFileSync(join(media, `${selectedTitle}.mp4`), 'changed');
  await js("document.getElementById('all-favorites').click()");
  await waitFor("document.getElementById('empty-detail').textContent.includes('1 段收藏的原片或版本暂不可用')");
  console.log(`Workbench passed: library import, browsing, ${model ? 'real-model semantic search' : 'subtitle search'}, preview, out-point pause, same-file continuation, persisted favorites and stale-source feedback.`);
} finally {
  if (chrome) {
    try { await call('Browser.close'); } catch {}
    await shutdown(chrome);
    // Chrome can leave child processes briefly writing into its private profile.
    if (process.platform === 'linux' && Number.isInteger(chrome.pid) && chrome.pid > 1) {
      try { process.kill(-chrome.pid, 'SIGTERM'); } catch (error) { if (error.code !== 'ESRCH') throw error; }
    }
  }
  await shutdown(service);
  // Only remove the exact directory this process created under the system temp root.
  assert.equal(dirname(realpathSync(root)),tempRoot);
  assert.ok(basename(root).startsWith('cueback-ui-smoke-'));
  rmSync(root,{recursive:true,force:true,maxRetries:12,retryDelay:250});
}
