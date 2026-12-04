// Run with `node tests/ui_accounts.mjs`. Real workbench, loopback API and isolated Chrome profile.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {createHash, randomBytes} from 'node:crypto';
import {mkdtempSync, realpathSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {basename, dirname, join} from 'node:path';
import {createInterface} from 'node:readline';
import {setTimeout as delay} from 'node:timers/promises';

const temp = realpathSync(tmpdir());
const prefix = 'cueback-accounts-ui-';
const root = realpathSync(mkdtempSync(join(temp, prefix)));
const config = join(root, 'team.json');
const token = randomBytes(32).toString('hex');
const fixture = {roots: [], users: [{name: '测试管理员', libraries: ['*'], manage: true,
  token_sha256: createHash('sha256').update(token).digest('hex')}]};
const server = `
from pathlib import Path
import sys
from cueback.server import Application, Server
root = Path(sys.argv[1])
with Server(('127.0.0.1', 0), Application(root / 'data', root / 'team.json')) as service:
    print(service.public_url, flush=True)
    service.serve_forever()
`;
let service, chrome, session, windowId, sequence = 0, pageErrors = 0;
const calls = new Map();
function cdp(method, params = {}, sessionId = session) {
  const id = ++sequence;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { calls.delete(id); reject(new Error(`Chrome timeout: ${method}`)); }, 45000);
    calls.set(id, {resolve, reject, timer});
    chrome.stdio[3].write(JSON.stringify({id, method, params, sessionId}) + '\0');
  });
}
function startChrome() {
  const args = ['--headless', '--disable-gpu', '--remote-debugging-pipe', '--no-first-run', '--no-proxy-server',
    '--disable-background-networking', '--disable-extensions', '--password-store=basic', `--user-data-dir=${join(root, 'profile')}`, 'about:blank'];
  if (process.getuid?.() === 0) args.unshift('--no-sandbox');
  chrome = spawn(process.env.CUEBACK_CHROME || 'google-chrome', args, {stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe']});
  function stop(error) {
    for (const call of calls.values()) { clearTimeout(call.timer); call.reject(error); }
    calls.clear();
  }
  chrome.on('error', stop);
  chrome.once('exit', () => stop(new Error('Chrome exited')));
  let buffer = Buffer.alloc(0);
  chrome.stdio[4].on('data', chunk => {
    buffer = Buffer.concat([buffer, chunk]);
    for (let end; (end = buffer.indexOf(0)) >= 0;) {
      const message = JSON.parse(buffer.subarray(0, end).toString());
      buffer = buffer.subarray(end + 1);
      if (message.method === 'Runtime.exceptionThrown') pageErrors++;
      const call = calls.get(message.id);
      if (!call) continue;
      clearTimeout(call.timer);
      calls.delete(message.id);
      if (message.error) call.reject(new Error(message.error.message));
      else call.resolve(message.result);
    }
  });
}
async function inPage(fn, ...values) {
  const result = await cdp('Runtime.callFunctionOn', {objectId: windowId, functionDeclaration: fn.toString(),
    arguments: values.map(value => ({value})), returnByValue: true, awaitPromise: true, userGesture: true});
  if (result.exceptionDetails) {
    const message = result.exceptionDetails.exception?.description || result.exceptionDetails.text;
    // Test assertions describe the failed interaction. Never serialize inputs, requests or the DOM.
    throw new Error(message.split('\n')[0]);
  }
  return result.result.value;
}
async function resize(width, height) {
  await cdp('Emulation.setDeviceMetricsOverride', {width, height, mobile: true, deviceScaleFactor: 1});
}
async function stop(child) {
  if (!child?.pid || child.exitCode !== null || child.signalCode !== null) return;
  const exited = new Promise(resolve => child.once('exit', resolve));
  child.kill('SIGTERM');
  await Promise.race([exited, delay(2000, undefined, {ref: false})]);
  if (child.exitCode === null && child.signalCode === null) { child.kill('SIGKILL'); await exited; }
}

try {
  writeFileSync(config, JSON.stringify(fixture), {mode: 0o600});
  service = spawn(process.env.CUEBACK_PYTHON || 'python3', ['-c', server, root], {
    cwd: new URL('..', import.meta.url), env: {...process.env, PYTHONDONTWRITEBYTECODE: '1'}, stdio: ['ignore', 'pipe', 'ignore'],
  });
  const lines = createInterface({input: service.stdout});
  const url = await Promise.race([
    new Promise((resolve, reject) => { lines.once('line', resolve); service.once('error', reject); service.once('exit', () => reject(new Error('Test service exited'))); }),
    delay(9000, undefined, {ref: false}).then(() => { throw new Error('Test service startup timed out'); }),
  ]);
  assert.equal(new URL(url).hostname, '127.0.0.1');
  startChrome();
  const {targetInfos} = await cdp('Target.getTargets');
  ({sessionId: session} = await cdp('Target.attachToTarget', {targetId: targetInfos.find(target => target.type === 'page').targetId, flatten: true}));
  await cdp('Runtime.enable');
  await resize(375, 780);
  await cdp('Emulation.setTouchEmulationEnabled', {enabled: true});
  await cdp('Emulation.setEmulatedMedia', {features: [{name: 'prefers-reduced-motion', value: 'reduce'}]});
  await cdp('Page.navigate', {url});
  await cdp('Runtime.evaluate', {expression: "new Promise(resolve => document.readyState === 'complete' ? resolve() : addEventListener('load', resolve, {once: true}))", awaitPromise: true});
  windowId = (await cdp('Runtime.evaluate', {expression: 'window'})).result.objectId;
  await inPage(function setup() {
    const $ = id => document.getElementById(id);
    const visible = node => Boolean(node?.getClientRects().length);
    const check = (value, label) => { if (!value) throw new Error(label); };
    function click(node) {
      check(visible(node) && !node.matches(':disabled'), 'Expected a visible, enabled control');
      node.scrollIntoView({block: 'center'});
      node.focus();
      node.click();
    }
    function fill(node, value) {
      node.value = value;
      node.dispatchEvent(new Event('input', {bubbles: true}));
    }
    const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
    async function wait(test, label) {
      const end = performance.now() + 8000;
      while (performance.now() < end) { if (test()) return; await pause(35); }
      throw new Error(label);
    }
    const btn = (root, text) => Array.from(root.querySelectorAll('button')).find(node => node.textContent.trim() === text && visible(node));
    const submit = input => click(input.form.querySelector('[type="submit"]'));
    const row = (root, name) => Array.from(root.querySelectorAll('li')).find(node => node.querySelector('bdi')?.textContent === name);
    const own = $('account-dialog'), team = $('team-accounts-dialog'), login = $('login-dialog');
    const secret = root => root.querySelector('input[readonly]');
    async function sidebar() {
      if (!visible($('account-open'))) click(document.querySelector('[data-view="libraries"]'));
      await wait(() => visible($('account-open')), 'Account sidebar did not open');
    }
    async function openOwn() {
      await sidebar();
      click($('account-open'));
      await wait(() => visible($('account-key-name')) && !$('account-key-name').matches(':disabled'), 'Account details or Agent keys failed to load');
    }
    async function openTeam() {
      await sidebar();
      click($('team-accounts-open'));
      await wait(() => visible($('team-account-name')), 'Member list did not load');
    }
    function hold(path, method) {
      const original = window.fetch;
      let release;
      const gate = new Promise(resolve => { release = resolve; });
      const held = {release, ready: false, signal: null};
      window.fetch = async (url, options) => {
        if (url !== path || options.method !== method) return original(url, options);
        window.fetch = original;
        held.signal = options.signal;
        const response = await original(url, {...options, signal: undefined});
        check(response.ok, 'Expected successful delayed fixture response');
        held.ready = true;
        await gate;
        return response;
      };
      return held;
    }
    function checkPrivate(...values) {
      const storage = [...Object.values(localStorage), ...Object.values(sessionStorage)];
      const urls = [location.href, ...performance.getEntriesByType('resource').map(entry => entry.name)];
      for (const value of values) {
        check(value && !storage.some(text => text.includes(value)), 'Credential persisted in browser storage');
        check(!urls.some(url => url.includes(value) || url.includes(encodeURIComponent(value))), 'Credential appeared in a URL');
      }
    }
    function fits(root) {
      const scrollers = Array.from(root.querySelectorAll('*')).filter(node => ['auto', 'scroll'].includes(getComputedStyle(node).overflowY));
      return document.documentElement.scrollWidth <= innerWidth && root.getBoundingClientRect().height <= innerHeight &&
        scrollers.every(node => node.scrollWidth <= node.clientWidth + 1) &&
        Array.from(root.querySelectorAll('input, button, summary')).filter(visible).every(node => {
          const rect = node.getBoundingClientRect();
          return rect.left >= 0 && rect.right <= innerWidth + 1 && rect.height >= 44;
        });
    }
    window.testUI = {$, visible, check, click, fill, pause, wait, btn, submit, row, own, team, login, secret, openOwn, openTeam, hold, fits, checkPrivate};
  });

  await inPage(async function accountsAndKeys(adminToken) {
    const {$, visible, check, click, fill, pause, wait, btn, submit, row, own, team, login, secret, openOwn, openTeam, hold, fits} = window.testUI;
    await wait(() => login?.open, 'Login dialog did not open');
    check(document.activeElement === $('login-name') && visible($('login-password')), 'Password-first login focus');
    check(btn(login, '使用旧访问令牌'), 'Discoverable legacy login');
    click($('login-legacy-toggle'));
    check(document.activeElement === $('token') && visible($('token')), 'Legacy field focus');
    click($('login-legacy-toggle'));
    // Existing workbench callers prefill #token without dispatching input or opening the token field.
    $('token').value = adminToken;
    submit($('login-name'));
    await wait(() => !login.open && !$('team-accounts-open').hidden, 'Legacy login compatibility');
    check(!$('token').value && !$('login-password').value, 'Login credentials were cleared');
    await openTeam();
    check(row(team, '测试管理员')?.textContent.includes('只读') && !row(team, '测试管理员').querySelector('button'), 'Configured members must be read-only');
    const member = '剪辑 <i data-account-test>甲</i>';
    fill($('team-account-name'), member);
    submit($('team-account-name'));
    await wait(() => secret(team)?.value && row(team, member), 'Created member with a temporary password');
    check(!team.querySelector('[data-account-test]') && fits(team), 'Safe member names and small-phone layout');
    const first = secret(team);
    Object.defineProperty(navigator, 'clipboard', {configurable: true, value: {writeText: async () => { throw new Error('unavailable'); }}});
    click(btn(team, '复制'));
    await wait(() => document.activeElement === first && first.selectionStart === 0 && first.selectionEnd === first.value.length, 'Selected the full secret when clipboard is unavailable');
    click(btn(team, '我已保存'));
    check(!first.value && !secret(team), 'Dismissed one-time password was erased');
    const memberRow = () => row(team, member);
    click(btn(memberRow(), '重置密码'));
    click(btn(memberRow(), '取消'));
    check(!secret(team) && document.activeElement === btn(memberRow(), '重置密码'), 'Cancel returns focus and does not reset');
    click(btn(memberRow(), '停用'));
    click(btn(memberRow(), '确认停用'));
    await wait(() => btn(memberRow(), '启用'), 'Member disabled');
    click(btn(memberRow(), '启用'));
    await wait(() => btn(memberRow(), '停用'), 'Member enabled');
    click(btn(memberRow(), '重置密码'));
    click(btn(memberRow(), '确认重置密码'));
    await wait(() => secret(team)?.value, 'Confirmed password reset returned its one-time value');
    const temporary = secret(team).value;
    click(btn(team, '关闭'));
    check(!secret(team) && document.activeElement === $('team-accounts-open'), 'Closed member dialog restores sidebar focus');
    await openOwn();
    check(!visible($('account-current-password')), 'Token-only owner can set a first password');
    const adminPass = '工作台-' + crypto.randomUUID();
    fill($('account-new-password'), adminPass);
    submit($('account-new-password'));
    await wait(() => own.textContent.includes('登录密码已更新'), 'Set first password');
    check(!$('account-new-password').value, 'Saved password erased');
    const keyName = 'Agent <em data-account-test>编辑台</em>';
    fill($('account-key-name'), keyName);
    submit($('account-key-name'));
    await wait(() => secret(own)?.value && row(own, keyName), 'Generated Agent key');
    let copied = false;
    Object.defineProperty(navigator, 'clipboard', {configurable: true, value: {writeText: async value => { copied = value === secret(own).value; }}});
    click(btn(own, '复制'));
    await wait(() => copied && own.textContent.includes('已复制'), 'Explicit clipboard copy');
    const firstKey = secret(own);
    window.testUI.checkPrivate(adminToken, temporary, adminPass, firstKey.value);
    click(btn(own, '关闭'));
    check(!firstKey.value, 'Closing erased the original key');
    await openOwn();
    check(!secret(own) && row(own, keyName) && !own.querySelector('[data-account-test]'), 'Key list never replays a secret or parses a name as HTML');
    click(btn(row(own, keyName), '撤销'));
    click(btn(own, '确认撤销'));
    await wait(() => !row(own, keyName), 'Revoked key disappeared');
    const previousPassword = $('account-new-password');
    fill(previousPassword, adminPass);
    const pending = hold('/api/account/keys', 'POST');
    fill($('account-key-name'), '延迟返回的旧账号密钥');
    submit($('account-key-name'));
    await wait(() => pending.ready, 'Delayed key request reached the real service');
    // Another tab of this origin authenticates and broadcasts the same cookie change as the workbench.
    const signed = await fetch('/api/session', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({name: member, password: temporary})});
    check(signed.ok, 'Created member can authenticate with reset password');
    const channel = new BroadcastChannel('cueback-session');
    channel.postMessage('changed');
    channel.close();
    await wait(() => !own.open && pending.signal.aborted && !$('account-open').hidden && $('team-accounts-open').hidden, 'Account switch cleared the previous editor and manager entry');
    await openOwn();
    pending.release();
    await pause(100);
    check(!previousPassword.value && !secret(own) && !own.textContent.includes('延迟返回的旧账号密钥'), 'Late successful key response never enters the new session');
    check(own.textContent.includes(member) && own.textContent.includes('临时密码'), 'New member identity and password-change recommendation');
    const newPassword = '新密码-' + crypto.randomUUID();
    fill($('account-current-password'), '错误密码');
    fill($('account-new-password'), newPassword);
    submit($('account-new-password'));
    await wait(() => own.textContent.includes('当前密码不正确'), 'Wrong current password stays in the signed-in account');
    fill($('account-current-password'), temporary);
    submit($('account-new-password'));
    await wait(() => own.textContent.includes('登录密码已更新'), 'Changed member password');
    check(!$('account-current-password').value && !$('account-new-password').value && !own.textContent.includes('请将临时密码'), 'Password fields and recommendation cleared');
    fill($('account-key-name'), '本地工作站');
    submit($('account-key-name'));
    await wait(() => secret(own)?.value, 'Own key generated before logout');
    const leavingKey = secret(own);
    window.testUI.checkPrivate(newPassword, leavingKey.value);
    click(btn(own, '退出登录'));
    await wait(() => login.open && !own.open && $('account-open').hidden, 'Logout locked the workbench');
    check(!leavingKey.value && !secret(own), 'Logging out wipes the revealed key');
    fill($('login-name'), member);
    fill($('login-password'), newPassword);
    const original = window.fetch;
    window.fetch = (url, options) => {
      if (url !== '/api/session') return original(url, options);
      window.fetch = original;
      return Promise.resolve(new Response('{}', {status: 429}));
    };
    submit($('login-name'));
    await wait(() => $('login-error').textContent.includes('频繁'), 'Rate-limit guidance');
    fill($('login-password'), newPassword);
    submit($('login-name'));
    await wait(() => !login.open && !$('account-open').hidden, 'Username/password login after rate limit');
    await openOwn();
    fill($('account-new-password'), '未提交的输入');
    const unfinished = $('account-new-password');
    click(btn(own, '切换账号'));
    check(login.open && !unfinished.value && !$('login-password').value, 'Opening account switch clears sensitive inputs');
    click($('login-legacy-toggle'));
    fill($('token'), adminToken);
    submit($('token'));
    await wait(() => !$('team-accounts-open').hidden && !login.open, 'Explicit legacy login as administrator');
    await openTeam();
    fill($('team-account-name'), '自定密码成员');
    click(team.querySelector('summary'));
    fill($('team-account-password'), '指定密码-' + crypto.randomUUID());
    submit($('team-account-name'));
    await wait(() => row(team, '自定密码成员'), 'Create with a specified password');
    check(!secret(team), 'No temporary value displayed for a specified password');
    click(btn(row(team, '自定密码成员'), '重置密码'));
  }, token);

  await resize(780, 375);
  await cdp('Input.dispatchKeyEvent', {type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27});
  await cdp('Input.dispatchKeyEvent', {type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27});
  await inPage(async function keyboardAndLayout() {
    const {team, check, wait, btn, fits} = window.testUI;
    await wait(() => !btn(team, '确认重置密码'), 'Escape dismissed the inline confirmation');
    check(team.open && document.activeElement.textContent === '重置密码' && fits(team), 'Landscape sizing and keyboard focus restoration');
  });
  fixture.users[0].manage = false;
  writeFileSync(config, JSON.stringify(fixture));
  await inPage(async function lostPermission() {
    const {$, team, click, check, wait, fill, submit, btn, openOwn} = window.testUI;
    const old = $('team-account-password');
    click(team.querySelector('summary'));
    fill($('team-account-name'), '失去权限后的操作');
    fill(old, '未发送到日志的测试值');
    submit($('team-account-name'));
    await wait(() => team.textContent.includes('已失去管理成员的权限') && $('team-accounts-open').hidden, 'Server revoked full-library management');
    check(!old.value && !team.querySelector('input, li'), 'Revocation cleared all member data and editable controls');
    click(btn(team, '关闭'));
    await openOwn();
  });
  assert.equal(pageErrors, 0, 'Unexpected uncaught browser exception');
  console.log('Account UI passed: password and legacy login, member lifecycle, one-time secrets, keys, stale replies, permission loss and mobile keyboard interaction.');
} finally {
  await stop(chrome);
  await stop(service);
  if (dirname(root) !== temp || !basename(root).startsWith(prefix) || realpathSync(root) !== root) throw new Error('Unexpected test directory');
  rmSync(root, {recursive: true, force: true});
}
