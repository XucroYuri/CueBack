const form = document.getElementById('team');
const address = document.getElementById('address');
const status = document.getElementById('team-status');
const connectButton = form.querySelector('button[type="submit"]');
const previousAddress = 'cueback.team.last-origin';

try { address.value = localStorage.getItem(previousAddress) || ''; } catch { /* Storage is optional. */ }

function setStatus(message, error = false) {
  status.textContent = message;
  status.classList.toggle('error', error);
  status.setAttribute('aria-live', error ? 'assertive' : 'polite');
}

function clearStatus() {
  status.textContent = '';
  status.classList.remove('error');
  status.setAttribute('aria-live', 'polite');
}

async function connectTeam(event) {
  event.preventDefault();
  const value = address.value.trim();
  if (!value) {
    address.setAttribute('aria-invalid', 'true');
    setStatus('请输入团队服务地址。', true);
    address.focus();
    return;
  }

  if (/^(?:smb:|file:|\/|\\\\)/i.test(value)) {
    address.setAttribute('aria-invalid', 'true');
    setStatus('这里填写 CueBack 工作台的网址。NAS 文件夹路径可在登录后通过「添加片库」选择。', true);
    address.focus();
    return;
  }
  address.removeAttribute('aria-invalid');
  connectButton.disabled = true;
  connectButton.setAttribute('aria-busy', 'true');
  setStatus('正在打开团队窗口…');
  try {
    await window.__TAURI_INTERNALS__.invoke('connect_team', { address: value });
    try { localStorage.setItem(previousAddress, new URL(value).origin); } catch { /* Continue without saving. */ }
    setStatus('团队媒体库已打开。请在服务页面登录。');
  } catch (error) {
    address.setAttribute('aria-invalid', 'true');
    setStatus(String(error), true);
    address.focus();
  } finally {
    connectButton.removeAttribute('aria-busy');
    connectButton.disabled = false;
  }
}

const agentCLI = document.getElementById('agent-cli');
const userAgent = navigator.userAgent;
if (userAgent.includes('Macintosh') || userAgent.includes('Linux')) {
  const cliPath = userAgent.includes('Macintosh')
    ? '"/Applications/CueBack Team.app/Contents/MacOS/cueback"'
    : '/usr/bin/cueback';
  document.getElementById('agent-command').textContent = `${cliPath} --help`;
  agentCLI.hidden = false;
}

form.addEventListener('submit', connectTeam);
address.addEventListener('input', () => {
  address.removeAttribute('aria-invalid');
  if (status.classList.contains('error')) clearStatus();
});
