'use strict';

// Runs the actual launcher code with a small DOM and controllable Tauri promises.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../desktop/launcher/launcher.js'), 'utf8');
const ids = ['personal', 'team', 'address', 'model-panel', 'model-badge', 'model-status', 'model-path',
  'choose-model', 'clear-model', 'personal-status', 'team-status'];
const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };

function setup() {
  const pending = [], calls = [], elements = {};
  for (const id of [...ids, 'team-button']) {
    const attrs = {}, classes = new Set(), listeners = {};
    elements[id] = {
      id, attrs, classes, listeners, dataset: {}, textContent: '', hidden: false, disabled: false, value: '',
      classList: {
        add: name => classes.add(name),
        remove: name => classes.delete(name),
        toggle: (name, enabled) => enabled ? classes.add(name) : classes.delete(name),
        contains: name => classes.has(name)
      },
      setAttribute: (name, value) => { attrs[name] = value; },
      removeAttribute: name => { delete attrs[name]; },
      addEventListener: (event, fn) => { listeners[event] = fn; },
      querySelector: () => elements['team-button']
    };
  }
  const invoke = (command, args) => {
    calls.push(JSON.parse(JSON.stringify({command, args})));
    return new Promise((resolve, reject) => pending.push({resolve, reject}));
  };
  vm.runInNewContext(source, {document: {getElementById: id => elements[id]},
    window: {__TAURI_INTERNALS__: {invoke}}}, {filename: 'launcher.js'});
  return {elements, calls, pending};
}

function state(model, message = `message ${model}`) {
  return {state: model, path: model === 'unset' ? null : '/fixture/model.litertlm', message};
}

test('initial model status keeps controls synchronized through ready and error states', async () => {
  for (const model of ['unset', 'ready', 'missing', 'invalid', 'error', 'unknown']) {
    const ui = setup(), e = ui.elements;
    assert.deepEqual(ui.calls, [{command: 'start_personal', args: {action: 'modelStatus'}}]);
    assert.equal(e.personal.disabled, true);
    assert.equal(e['model-panel'].dataset.state, 'loading');
    ui.pending.shift().resolve({model: state(model)});
    await flush();
    assert.equal(e.personal.disabled, false);
    assert.equal(e['choose-model'].disabled, false);
    assert.equal(e['clear-model'].disabled, model === 'unset');
    assert.equal(e['model-badge'].textContent, ({unset:'未绑定', ready:'已绑定', missing:'文件缺失',
      invalid:'不可用', error:'配置错误'})[model] || '不可用');
    assert.equal(e['model-path'].hidden, model === 'unset');
  }
  const failed = setup();
  failed.pending.shift().reject('fixture error');
  await flush();
  assert.equal(failed.elements['model-panel'].dataset.state, 'error');
  assert.equal(failed.elements['model-status'].textContent, 'fixture error');
  assert.equal(failed.elements['model-status'].classList.contains('error'), true);
  assert.equal(failed.elements['clear-model'].disabled, false);
});

test('model actions preserve busy states, cancellation, retry and selected path', async () => {
  const ui = setup(), e = ui.elements;
  ui.pending.shift().resolve({model: state('ready')});
  await flush();
  for (const [action, result, expected] of [
    ['chooseModel', {canceled: true, model: state('ready')}, '已取消选择，模型绑定未更改。'],
    ['chooseModel', {canceled: false, model: state('ready')}, '模型已保存。重新打开个人媒体库时加载。'],
    ['chooseModel', {canceled: false, model: state('missing')}, 'message missing'],
    ['clearModel', {model: state('unset')}, '模型绑定已清除。个人媒体库将只检索片名与字幕。']
  ]) {
    const button = action === 'chooseModel' ? e['choose-model'] : e['clear-model'];
    button.listeners.click();
    assert.equal(ui.calls.at(-1).args.action, action);
    assert.equal(button.attrs['aria-busy'], 'true');
    assert.equal(e.personal.disabled && e['choose-model'].disabled && e['clear-model'].disabled, true);
    ui.pending.shift().resolve(result);
    await flush();
    assert.equal(button.attrs['aria-busy'], undefined);
    assert.equal(e['model-status'].textContent, expected);
  }
  e['choose-model'].listeners.click();
  ui.pending.shift().reject('selection failed');
  await flush();
  assert.equal(e['model-status'].textContent, 'selection failed');
  assert.equal(e['model-status'].classList.contains('error'), true);
  assert.equal(e['model-panel'].dataset.state, 'unset');
  assert.equal(e['clear-model'].disabled, true);
});

test('a personal launch stays disabled while its follow-up model refresh is pending', async () => {
  const ui = setup(), e = ui.elements;
  ui.pending.shift().resolve({model: state('ready')});
  await flush();
  e.personal.listeners.click();
  assert.equal(e.personal.disabled, true);
  ui.pending.shift().reject('launch failed');
  await flush();
  assert.equal(ui.calls.at(-1).args.action, 'modelStatus');
  assert.equal(e.personal.disabled, true);
  assert.equal(e['choose-model'].disabled, true);
  assert.equal(e['personal-status'].textContent, 'launch failed');
  ui.pending.shift().resolve({model: state('ready', 'refreshed')});
  await flush();
  assert.equal(e.personal.disabled, false);
  assert.equal(e['model-status'].textContent, 'refreshed');
  e.address.value = '  https://media.example  ';
  let prevented = false;
  e.team.listeners.submit({preventDefault() { prevented = true; }});
  assert.equal(prevented, true);
  assert.deepEqual(ui.calls.at(-1), {command: 'connect_team', args: {address: 'https://media.example'}});
  assert.equal(e['team-button'].disabled, true);
  ui.pending.shift().resolve({});
  await flush();
  assert.equal(e['team-button'].disabled, false);
  assert.equal(e['team-status'].textContent, '请在团队窗口中登录。');
});
