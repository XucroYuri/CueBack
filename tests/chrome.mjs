// CDP pipe used by the three local workbench regressions. Each run owns its browser and profile.
import { spawn } from 'node:child_process';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';

export async function shutdown(child) {
  if (!child?.pid || child.exitCode !== null || child.signalCode !== null) return;
  const done = new Promise(resolve => child.once('exit', resolve));
  child.kill('SIGTERM');
  await Promise.race([done, delay(3000, undefined, {ref: false})]);
  if (child.exitCode === null && child.signalCode === null) {
    child.kill('SIGKILL');
    await done;
  }
}

export function startChrome(root, {onEvent, timeout = 8000} = {}) {
  const flags = ['--headless', '--remote-debugging-pipe', `--user-data-dir=${join(root, 'profile')}`,
    '--disable-background-networking', '--disable-extensions', '--no-first-run', '--mute-audio',
    '--no-proxy-server', '--password-store=basic', '--disable-gpu', 'about:blank'];
  if (process.getuid?.() === 0) flags.unshift('--no-sandbox');
  const group = process.platform === 'linux';
  const child = spawn(process.env.CUEBACK_CHROME || 'google-chrome', flags, {
    detached: group, stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe'],
  });
  const pending = new Map();
  let sequence = 0, buffer = Buffer.alloc(0), stopped;
  function stop(error) {
    stopped = error;
    for (const request of pending.values()) {
      clearTimeout(request.timer);
      request.reject(error);
    }
    pending.clear();
  }
  child.once('error', stop);
  child.once('exit', () => stop(new Error('Chrome exited')));
  child.stdio[3].on('error', stop);
  child.stdio[4].on('data', chunk => {
    buffer = Buffer.concat([buffer, chunk]);
    for (let end; (end = buffer.indexOf(0)) >= 0;) {
      const item = JSON.parse(buffer.subarray(0, end).toString());
      buffer = buffer.subarray(end + 1);
      if (item.method) onEvent?.(item);
      const request = pending.get(item.id);
      if (!request) continue;
      pending.delete(item.id);
      clearTimeout(request.timer);
      if (item.error) request.reject(new Error(item.error.message));
      else request.resolve(item.result);
    }
  });
  function call(method, params = {}, sessionId) {
    if (stopped) return Promise.reject(stopped);
    const id = ++sequence;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(new Error(`Chrome timed out: ${method}`));
      }, timeout);
      pending.set(id, {resolve, reject, timer});
      child.stdio[3].write(JSON.stringify({id, method, params, sessionId}) + '\0');
    });
  }
  async function evaluate(page, expression) {
    const response = await call('Runtime.evaluate', {expression, returnByValue: true, awaitPromise: true, userGesture: true}, page);
    if (response.exceptionDetails) throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
    return response.result.value;
  }
  async function click(page, selector) {
    await call('Page.bringToFront', {}, page);
    const point = await evaluate(page, `(async () => {
      const selector = ${JSON.stringify(selector)};
      for (let frame = 0; frame < 30; frame++) {
        await new Promise(requestAnimationFrame);
        const node = document.querySelector(selector);
        if (!node?.getClientRects().length || node.matches(':disabled')) continue;
        node.scrollIntoView({block: 'center', behavior: 'instant'});
        const rect = node.getBoundingClientRect();
        const x = rect.x + rect.width / 2, y = rect.y + rect.height / 2;
        if (node.contains(document.elementFromPoint(x, y))) return {x, y};
      }
      throw new Error('Control was not hittable: ' + selector);
    })()`);
    await call('Input.dispatchMouseEvent', {type: 'mousePressed', ...point, button: 'left', clickCount: 1}, page);
    await call('Input.dispatchMouseEvent', {type: 'mouseReleased', ...point, button: 'left', clickCount: 1}, page);
  }
  async function close() {
    try { await call('Browser.close'); } catch { /* Chrome can close the pipe before replying. */ }
    await shutdown(child);
    if (group && child.pid > 1) {
      try { process.kill(-child.pid, 'SIGTERM'); } catch (error) { if (error.code !== 'ESRCH') throw error; }
    }
  }
  return {call, evaluate, click, close};
}
