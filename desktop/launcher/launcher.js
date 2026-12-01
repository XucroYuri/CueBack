const personal = document.getElementById('personal');
const team = document.getElementById('team');
const address = document.getElementById('address');

async function openLibrary(button, status, command, args, pending, success) {
  button.disabled = true;
  status.classList.remove('error');
  status.textContent = pending;
  try {
    await window.__TAURI_INTERNALS__.invoke(command, args);
    status.textContent = success;
  } catch (error) {
    status.classList.add('error');
    status.textContent = String(error);
  } finally {
    button.disabled = false;
  }
}

personal.addEventListener('click', () => openLibrary(
  personal, document.getElementById('personal-status'), 'start_personal', {},
  '正在启动本机媒体库…', '个人媒体库已在独立窗口打开。'
));

team.addEventListener('submit', (event) => {
  event.preventDefault();
  openLibrary(team.querySelector('button'), document.getElementById('team-status'),
    'connect_team', { address: address.value.trim() }, '正在打开团队窗口…', '请在团队窗口中登录。');
});
