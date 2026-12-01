// Real browser smoke test, no npm dependencies. Requires Chrome, FFmpeg and Python.
import assert from 'node:assert/strict';
import {spawn, spawnSync} from 'node:child_process';
import {mkdtempSync, mkdirSync, writeFileSync, rmSync, realpathSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join, dirname, basename} from 'node:path';
import {createInterface} from 'node:readline';
import {setTimeout as delay} from 'node:timers/promises';

const root = realpathSync(mkdtempSync(join(tmpdir(), 'cueback-ui-smoke-')));
const tempRoot = realpathSync(tmpdir());
assert.equal(dirname(root), tempRoot);
assert.ok(basename(root).startsWith('cueback-ui-smoke-'));
const media = join(root, 'media'); mkdirSync(media);
const made = spawnSync('ffmpeg', ['-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
  'testsrc2=size=320x180:rate=24:duration=5', '-c:v', 'libx264', '-threads', '1',
  '-pix_fmt', 'yuv420p', join(media, '站台.mp4')], {encoding:'utf8'});
assert.equal(made.status, 0, made.stderr);
writeFileSync(join(media, '站台.srt'), '1\n00:00:01,000 --> 00:00:03,000\n两人慢慢靠近\n', 'utf8');
const python = process.env.CUEBACK_PYTHON || 'python3';
const chromePath = process.env.CUEBACK_CHROME || 'google-chrome';
const service = spawn(python, ['-m', 'cueback', 'serve', '--data-dir', join(root, 'data')], {stdio:['ignore','pipe','pipe']});
let chrome, stderr = '', buffer = Buffer.alloc(0), nextId = 0, session;
service.stderr.on('data', bytes => { stderr = (stderr + bytes).slice(-2000); });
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
async function shutdown(process) {
  if (!process || process.exitCode!==null || process.signalCode!==null) return;
  const done = new Promise(resolve => process.once('exit', resolve));
  process.kill('SIGTERM');
  await Promise.race([done, delay(3000)]);
  if (process.exitCode===null && process.signalCode===null) { process.kill('SIGKILL'); await done; }
}
try {
  const first = createInterface({input:service.stdout});
  const start = await Promise.race([
    new Promise((resolve,reject) => {first.once('line',resolve);service.once('error',reject);service.once('exit',()=>reject(Error(`Service exited: ${stderr}`)));}),
    new Promise((_,reject) => { const timer=setTimeout(()=>reject(Error(`Service failed to start: ${stderr}`)),12000); timer.unref(); })
  ]);
  const launch = JSON.parse(start).url;
  assert.equal(new URL(launch).hostname,'127.0.0.1');
  const flags=['--headless','--remote-debugging-pipe',`--user-data-dir=${join(root,'profile')}`,
    '--disable-background-networking','--disable-extensions','--no-first-run','--mute-audio','about:blank'];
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
  await waitFor("document.querySelectorAll('.candidate').length === 1",20000);
  await js("document.getElementById('query').value='慢慢靠近';document.getElementById('search-form').requestSubmit()");
  await waitFor("document.querySelector('.candidate .evidence')?.textContent.includes('慢慢靠近')",20000);
  await waitFor("document.querySelector('.candidate img')?.naturalWidth > 0",20000);
  await click('#play-toggle');
  await waitFor("document.querySelector('video')?.currentTime > 0.1");
  await waitFor("document.querySelector('video')?.ended && !document.getElementById('continue').hidden",10000);
  const position = await js("document.getElementById('play-state').textContent");
  assert.ok(position.includes('03.000'), position);
  await click('#continue');
  await waitFor("document.getElementById('play-state').textContent.includes('续看原片')",10000);
  await js("document.getElementById('query').value='';document.getElementById('search-form').requestSubmit()");
  await waitFor("document.querySelectorAll('.candidate').length === 1 && !document.getElementById('result-count').textContent.includes('命中')");
  await call('Emulation.setDeviceMetricsOverride',{width:375,height:820,deviceScaleFactor:1,mobile:true});
  assert.ok(await js('document.documentElement.scrollWidth <= 375'));
  console.log('Workbench passed: real library import, initial browsing, subtitle search, start preview, automatic out-point pause, same-file continuation, clear-search browsing and narrow viewport.');
} finally {
  if (chrome) {
    try { await call('Browser.close'); } catch {}
    await shutdown(chrome);
    // Chrome can leave child processes briefly writing into its private profile.
    if (process.platform !== 'win32' && Number.isInteger(chrome.pid) && chrome.pid > 1) {
      try { process.kill(-chrome.pid, 'SIGTERM'); } catch (error) { if (error.code !== 'ESRCH') throw error; }
    }
  }
  await shutdown(service);
  // Only remove the exact directory this process created under the system temp root.
  assert.equal(dirname(realpathSync(root)),tempRoot);
  assert.ok(basename(root).startsWith('cueback-ui-smoke-'));
  rmSync(root,{recursive:true,force:true,maxRetries:12,retryDelay:250});
}
