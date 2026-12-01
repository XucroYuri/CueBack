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

async function refreshModel() {
  modelBusy = true;
  modelPanel.dataset.state = 'loading';
  modelBadge.textContent = modelLabels.loading;
  setModelMessage('正在读取模型绑定…');
  syncControls();
  try {
    const response = await invokePersonal('modelStatus');
    renderModel(response.model);
  } catch (error) {
    renderModelFailure(error);
  } finally {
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
    button.disabled = false;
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

chooseModel.addEventListener('click', async () => {
  modelBusy = true;
  chooseModel.setAttribute('aria-busy', 'true');
  setModelMessage('请在系统文件选择器中选择本地 .litertlm 模型…');
  syncControls();
  try {
    const response = await invokePersonal('chooseModel');
    if (response.canceled) {
      renderModel(response.model, '已取消选择，模型绑定未更改。');
    } else {
      const notice = response.model.state === 'ready'
        ? '模型已保存。重新打开个人媒体库时加载。'
        : undefined;
      renderModel(response.model, notice);
    }
  } catch (error) {
    renderModelFailure(error);
  } finally {
    chooseModel.removeAttribute('aria-busy');
    modelBusy = false;
    syncControls();
  }
});

clearModel.addEventListener('click', async () => {
  modelBusy = true;
  clearModel.setAttribute('aria-busy', 'true');
  setModelMessage('正在清除模型绑定…');
  syncControls();
  try {
    const response = await invokePersonal('clearModel');
    renderModel(response.model, '模型绑定已清除。个人媒体库将只检索片名与字幕。');
  } catch (error) {
    renderModelFailure(error);
  } finally {
    clearModel.removeAttribute('aria-busy');
    modelBusy = false;
    syncControls();
  }
});

team.addEventListener('submit', (event) => {
  event.preventDefault();
  openLibrary(team.querySelector('button'), document.getElementById('team-status'),
    'connect_team', { address: address.value.trim() }, '正在打开团队窗口…', '请在团队窗口中登录。');
});

refreshModel();
