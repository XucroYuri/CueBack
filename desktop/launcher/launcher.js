const personal = document.getElementById('personal');
const team = document.getElementById('team');
const address = document.getElementById('address');
const modelPanel = document.getElementById('model-panel');
const modelBadge = document.getElementById('model-badge');
const modelStatus = document.getElementById('model-status');
const modelPath = document.getElementById('model-path');
const chooseModel = document.getElementById('choose-model');
const clearModel = document.getElementById('clear-model');

let model = null;
let modelBusy = false;
let personalBusy = false;

const modelLabels = {
  unset: '未绑定',
  ready: '已绑定',
  missing: '文件缺失',
  invalid: '不可用',
  error: '配置错误',
  loading: '读取中'
};

function syncControls() {
  personal.disabled = personalBusy || modelBusy;
  chooseModel.disabled = personalBusy || modelBusy || !model;
  clearModel.disabled = personalBusy || modelBusy || !model || model.state === 'unset';
}

function setModelMessage(message, error = false) {
  modelStatus.textContent = message;
  modelStatus.classList.toggle('error', error);
}

function renderModel(next, notice) {
  model = next;
  modelPanel.dataset.state = next.state;
  modelBadge.textContent = modelLabels[next.state] || '不可用';
  chooseModel.textContent = next.state === 'unset' ? '选择 .litertlm 模型' : '更换模型';
  setModelMessage(notice || next.message);
  modelPath.hidden = !next.path;
  modelPath.textContent = next.path || '';
  syncControls();
}

function renderModelFailure(error) {
  const message = String(error);
  if (!model) {
    model = { state: 'error', path: null, fileName: null, message };
    modelPanel.dataset.state = 'error';
    modelBadge.textContent = modelLabels.error;
    modelPath.hidden = true;
    chooseModel.textContent = '选择 .litertlm 模型';
  }
  setModelMessage(message, true);
  syncControls();
}

async function invokePersonal(action) {
  return window.__TAURI_INTERNALS__.invoke('start_personal', { action });
}

async function updateModel(action, pending, button, successMessage) {
  modelBusy = true;
  button?.setAttribute('aria-busy', 'true');
  setModelMessage(pending);
  syncControls();
  try {
    const response = await invokePersonal(action);
    renderModel(response.model, successMessage?.(response));
  } catch (error) {
    renderModelFailure(error);
  } finally {
    button?.removeAttribute('aria-busy');
    modelBusy = false;
    syncControls();
  }
}

async function openLibrary(button, status, command, args, pending, success) {
  button.disabled = true;
  button.setAttribute('aria-busy', 'true');
  status.classList.remove('error');
  status.textContent = pending;
  try {
    const result = await window.__TAURI_INTERNALS__.invoke(command, args);
    status.textContent = success;
    return result;
  } catch (error) {
    status.classList.add('error');
    status.textContent = String(error);
    return null;
  } finally {
    button.removeAttribute('aria-busy');
    if (button === personal) syncControls();
    else button.disabled = false;
  }
}

personal.addEventListener('click', async () => {
  personalBusy = true;
  syncControls();
  const result = await openLibrary(
    personal, document.getElementById('personal-status'), 'start_personal', { action: 'start' },
    '正在启动本机媒体库…', '个人媒体库已在独立窗口打开。'
  );
  if (result && result.model) renderModel(result.model);
  if (!result) {
    try {
      const response = await invokePersonal('modelStatus');
      renderModel(response.model);
    } catch {}
  }
  personalBusy = false;
  syncControls();
});

chooseModel.addEventListener('click', () => updateModel('chooseModel',
  '请在系统文件选择器中选择本地 .litertlm 模型…', chooseModel, response => {
    if (response.canceled) return '已取消选择，模型绑定未更改。';
    if (response.model.state === 'ready') return '模型已保存。重新打开个人媒体库时加载。';
  }));

clearModel.addEventListener('click', () => updateModel('clearModel', '正在清除模型绑定…', clearModel,
  () => '模型绑定已清除。个人媒体库将只检索片名与字幕。'));

team.addEventListener('submit', (event) => {
  event.preventDefault();
  openLibrary(team.querySelector('button'), document.getElementById('team-status'),
    'connect_team', { address: address.value.trim() }, '正在打开团队窗口…', '请在团队窗口中登录。');
});

modelPanel.dataset.state = 'loading';
modelBadge.textContent = modelLabels.loading;
updateModel('modelStatus', '正在读取模型绑定…');
