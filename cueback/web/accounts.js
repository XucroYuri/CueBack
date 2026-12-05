(() => {
  'use strict';

  const byId = (id) => document.getElementById(id);
  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }
  function button(text, className = 'plain-btn', onClick) {
    const node = element('button', className, text);
    node.type = 'button';
    if (onClick) node.addEventListener('click', onClick);
    return node;
  }
  function field(id, caption, type = 'text', autocomplete = 'off') {
    const wrap = element('div', 'acct-field');
    const label = element('label', '', caption);
    label.htmlFor = id;
    const input = element('input');
    input.id = id;
    input.type = type;
    input.autocomplete = autocomplete;
    input.spellcheck = false;
    input.autocapitalize = 'none';
    wrap.append(label, input);
    return { wrap, input };
  }
  function optionalPassword(id) {
    const details = element('details', 'acct-optional');
    const password = field(id, '指定密码（至少 8 个字符）', 'password', 'new-password');
    password.input.minLength = 8;
    details.append(element('summary', '', '自行指定密码（可选）'), password.wrap);
    details.addEventListener('toggle', () => { if (!details.open) password.input.value = ''; });
    return { details, input: password.input };
  }
  function submitButton(text) {
    const node = button(text, 'primary-btn');
    node.type = 'submit';
    return node;
  }
  function feedback() {
    const node = element('p', 'acct-status');
    node.setAttribute('role', 'status');
    node.setAttribute('aria-atomic', 'true');
    return node;
  }
  function tell(node, message = '', error = false) {
    node.dataset.tone = error ? 'error' : '';
    node.textContent = message;
  }
  function failure(error, fallback) {
    const guidance = {
      '用户名已存在。': '用户名已存在，请换一个用户名。',
      '每个账号最多可保留 32 把有效密钥。': '已达到 32 把密钥的上限，请先撤销不用的密钥。',
      '名称须为 1 到 64 个可显示字符。': '名称须为 1 到 64 个可显示字符。',
      '密码至少需要 8 个字符，UTF-8 编码不能超过 1024 字节。': '密码至少需要 8 个字符，UTF-8 编码不能超过 1024 字节。',
      '团队权限已更新，请重试。': '团队权限已更新，请重新打开窗口再试。',
    };
    if (Object.hasOwn(guidance, error?.message)) return guidance[error.message];
    if (error?.status === 429) return '尝试过于频繁，请稍后再试。';
    if (error?.status === 403) return '当前账号没有执行此操作的权限。';
    if (error?.status === 404) return '这项记录已不存在。请重新打开窗口后再试。';
    return fallback;
  }
  function wipe(root) {
    for (const input of root.querySelectorAll('input')) input.value = '';
  }
  function section(title) {
    const box = element('section', 'acct-section');
    box.append(element('h3', '', title));
    return box;
  }
  function validItem(item) {
    return item != null && ['string', 'number'].includes(typeof item.id) && String(item.id) !== '' && typeof item.name === 'string';
  }
  function dateLabel(value) {
    if (value == null || value === '') return '';
    const date = new Date(typeof value === 'number' && value < 1e11 ? value * 1000 : value);
    return Number.isNaN(date.getTime()) ? '' : `创建于 ${date.toLocaleDateString('zh-CN')}`;
  }
  function row(name, metadata) {
    const item = element('li', 'acct-row');
    const identity = element('div', 'acct-row-name');
    const actions = element('div', 'acct-actions');
    identity.append(element('bdi', '', name));
    if (metadata) identity.append(element('small', '', metadata));
    item.append(identity, actions);
    return { item, actions };
  }
  function dialogShell(id, text) {
    const dialog = element('dialog', 'acct-dialog');
    dialog.id = id;
    const head = element('div', 'dialog-head');
    const title = element('h2', '', text);
    title.id = `${id}-title`;
    title.tabIndex = -1;
    title.autofocus = true;
    dialog.setAttribute('aria-labelledby', title.id);
    const close = button('关闭');
    close.setAttribute('aria-label', `关闭${text}`);
    const pane = element('div', 'acct-pane');
    head.append(title, close);
    dialog.append(head, pane);
    document.body.append(dialog);
    return { dialog, title, close, pane };
  }

  let instance;
  function init({ api, state, lockSession, reconnectAccount, announceAccountChange, refreshCapabilities }) {
    if (instance) return instance;
    const login = byId('login-dialog');
    const loginForm = byId('login-form');
    const loginError = byId('login-error');
    const loginSubmit = loginForm.querySelector('[type="submit"]');
    const token = byId('token');
    const tokenLabel = loginForm.querySelector('label[for="token"]');
    const name = field('login-name', '用户名', 'text', 'username');
    const password = field('login-password', '密码', 'password', 'current-password');
    const credentialFields = element('div', 'acct-login-fields');
    const legacyFields = element('div');
    legacyFields.id = 'login-legacy-fields';
    const toggle = button('使用旧访问令牌', 'text-btn acct-login-toggle');
    toggle.id = 'login-legacy-toggle';
    toggle.setAttribute('aria-controls', legacyFields.id);
    tokenLabel.before(credentialFields, toggle, legacyFields);
    credentialFields.append(name.wrap, password.wrap);
    legacyFields.append(tokenLabel, token);
    loginForm.noValidate = true; // A prefilled legacy token takes precedence over empty password fields.
    loginForm.method = 'post';
    token.autofocus = false;
    token.autocomplete = 'off';
    name.input.autofocus = true;
    for (const input of [name.input, password.input, token]) input.setAttribute('aria-describedby', loginError.id);

    const nav = element('div', 'acct-nav');
    const ownButton = button('我的账号', 'plain-btn', () => openView('own'));
    const teamButton = button('管理成员', 'plain-btn', () => openView('team'));
    ownButton.id = 'account-open';
    teamButton.id = 'team-accounts-open';
    for (const node of [ownButton, teamButton]) node.setAttribute('aria-haspopup', 'dialog');
    nav.append(ownButton, teamButton);
    byId('connection-open').before(nav);
    const own = dialogShell('account-dialog', '我的账号');
    const team = dialogShell('team-accounts-dialog', '管理成员');
    let active = null, loginRequest = null, logoutRequest = null, deniedCaps = null;
    const signedIn = () => !state.locked && state.caps?.mode === 'team';
    const canManage = () => signedIn() && state.caps.can_manage === true && state.caps !== deniedCaps;
    const current = (view) => active === view && view.shell.dialog.open && !view.ctrl.signal.aborted && signedIn() && (view.kind !== 'team' || canManage());

    function loginMode(legacy) {
      legacyFields.hidden = !legacy;
      credentialFields.hidden = legacy;
      toggle.textContent = legacy ? '使用用户名和密码' : '使用旧访问令牌';
      toggle.setAttribute('aria-expanded', String(legacy));
      name.input.required = password.input.required = !legacy;
      name.input.disabled = password.input.disabled = legacy;
      token.required = legacy;
      token.disabled = !legacy;
    }
    function clearLogin() {
      loginRequest?.abort();
      loginRequest = null;
      wipe(loginForm);
      loginError.textContent = '';
      loginSubmit.disabled = toggle.disabled = false;
      loginForm.removeAttribute('aria-busy');
      for (const input of [name.input, password.input, token]) {
        input.readOnly = false;
        input.removeAttribute('aria-invalid');
      }
      loginMode(false);
    }
    function prepareLogin(switching = false) {
      if (active) closeView(false);
      clearLogin();
      byId('login-copy').textContent = switching ? '输入要切换到的团队账号。' : '使用团队用户名和密码登录。个人工作区请从桌面助手重新打开。';
      if (login.open) name.input.focus();
    }
    toggle.addEventListener('click', () => {
      const legacy = legacyFields.hidden;
      password.input.value = token.value = '';
      for (const input of [name.input, password.input, token]) input.removeAttribute('aria-invalid');
      loginError.textContent = '';
      loginMode(legacy);
      (legacy ? token : name.input).focus();
    });
    loginForm.addEventListener('input', (event) => {
      event.target.removeAttribute('aria-invalid');
      if (!loginRequest) loginError.textContent = '';
    });
    login.addEventListener('cancel', clearLogin);
    login.addEventListener('close', () => { if (!login.open) clearLogin(); });
    function invalidLogin(input, text) {
      loginError.textContent = text;
      input.setAttribute('aria-invalid', 'true');
      input.focus();
    }
    async function submitLogin(event) {
      event.preventDefault();
      if (!login.open || loginRequest) return;
      const legacy = Boolean(token.value.trim()) || !legacyFields.hidden;
      if (legacy && !token.value.trim()) return invalidLogin(token, '请输入访问令牌。');
      if (!legacy && !name.input.value.trim()) return invalidLogin(name.input, '请输入用户名。');
      if (!legacy && !password.input.value) return invalidLogin(password.input, '请输入密码。');
      const request = new AbortController();
      loginRequest = request;
      loginSubmit.disabled = toggle.disabled = true;
      for (const input of [name.input, password.input, token]) input.readOnly = true;
      loginForm.setAttribute('aria-busy', 'true');
      loginError.textContent = '正在登录…';
      try {
        await api('/api/session', { method: 'POST', login: true, signal: request.signal,
          body: legacy ? { token: token.value.trim() } : { name: name.input.value.trim(), password: password.input.value } });
        if (loginRequest !== request || !login.open) return;
        wipe(loginForm);
        announceAccountChange?.();
        await reconnectAccount();
      } catch (error) {
        if (loginRequest !== request || !login.open) return;
        const input = legacy ? token : password.input;
        loginMode(legacy);
        input.value = '';
        const denied = [400, 401, 403].includes(error?.status);
        if (denied) invalidLogin(input, legacy ? '访问令牌无效，请重新输入。' : '用户名或密码无效，请重新输入。');
        else { loginError.textContent = failure(error, '登录失败，请检查连接后重试。'); input.focus(); }
      } finally {
        if (loginRequest === request) {
          loginRequest = null;
          loginSubmit.disabled = toggle.disabled = false;
          for (const input of [name.input, password.input, token]) input.readOnly = false;
          loginForm.removeAttribute('aria-busy');
        }
      }
    }

    function clearSecret(view) {
      if (!view.secret) return;
      wipe(view.secret);
      view.secret.remove();
      view.secret = null;
    }
    function showSecret(view, heading, value, origin) {
      clearSecret(view);
      const box = element('section', 'acct-secret');
      const title = element('h4', '', heading);
      title.tabIndex = -1;
      const secret = field(`${view.shell.dialog.id}-secret`, '仅显示这一次，请立即保存');
      secret.input.readOnly = true;
      secret.input.dir = 'ltr';
      secret.input.value = value;
      const note = feedback();
      const copy = button('复制', 'outline-btn', async () => {
        if (!current(view) || view.secret !== box) return;
        try {
          await navigator.clipboard.writeText(secret.input.value);
          if (current(view) && view.secret === box) tell(note, '已复制。');
        } catch {
          if (!current(view) || view.secret !== box) return;
          secret.input.focus();
          secret.input.select();
          tell(note, '已选中，请按 Ctrl+C、⌘C 或使用系统的“复制”。');
        }
      });
      const dismiss = button('我已保存', 'plain-btn', () => { clearSecret(view); origin.focus(); });
      const actions = element('div', 'acct-actions');
      actions.append(copy, dismiss);
      box.append(title, secret.wrap, actions, note);
      view.secretSlot.replaceChildren(box);
      view.secret = box;
      title.focus();
    }
    function clearConfirm(view, restore = false) {
      if (!view.confirm) return;
      const { form, origin } = view.confirm;
      view.confirm = null;
      wipe(form);
      form.remove();
      if (restore) origin.focus();
    }
    function confirmAction(view, parent, origin, description, label, onConfirm, allowPassword = false) {
      if (!current(view) || view.busy) return;
      clearConfirm(view);
      const form = element('form', 'acct-confirm');
      form.method = 'post';
      const message = element('p', '', description);
      message.id = `${view.shell.dialog.id}-confirm`;
      form.setAttribute('aria-labelledby', message.id);
      const custom = allowPassword ? optionalPassword('member-reset-password') : null;
      const cancel = button('取消', 'outline-btn', () => clearConfirm(view, true));
      const submit = submitButton(label);
      const actions = element('div', 'acct-actions');
      actions.append(cancel, submit);
      form.append(message);
      if (custom) form.append(custom.details);
      form.append(actions);
      form.addEventListener('submit', (event) => {
        event.preventDefault();
        if (view.confirm?.form === form) onConfirm(custom?.details.open ? custom.input.value : '');
      });
      view.confirm = { form, origin };
      parent.append(form);
      cancel.focus();
    }
    function scrubView(view) {
      view.ctrl.abort();
      clearSecret(view);
      clearConfirm(view);
      wipe(view.shell.pane);
      view.shell.pane.replaceChildren();
    }
    function closeView(restore = true) {
      if (!active) return;
      const view = active;
      active = null;
      scrubView(view);
      if (view.shell.dialog.open) view.shell.dialog.close();
      if (restore && signedIn() && !document.querySelector('dialog[open]')) {
        (view.kind === 'team' && canManage() ? teamButton : ownButton).focus({ preventScroll: true });
      }
    }
    for (const shell of [own, team]) {
      shell.close.addEventListener('click', () => closeView());
      shell.dialog.addEventListener('cancel', (event) => {
        if (active?.shell !== shell) return;
        event.preventDefault();
        if (active.confirm && !active.busy) clearConfirm(active, true);
        else closeView();
      });
      shell.dialog.addEventListener('close', () => { if (active?.shell === shell && !shell.dialog.open) closeView(); });
    }
    function lostManagement(view, refresh) {
      if (view.ctrl.signal.aborted) return;
      deniedCaps = state.caps;
      scrubView(view);
      const note = feedback();
      view.shell.pane.append(note);
      tell(note, '当前账号已失去管理成员的权限。请联系全库管理员。', true);
      teamButton.hidden = true;
      view.shell.title.focus();
      if (refresh && refreshCapabilities) Promise.resolve(refreshCapabilities()).catch(() => {});
    }
    function sync() {
      nav.hidden = ownButton.hidden = !signedIn();
      teamButton.hidden = !canManage();
      if (active && !signedIn()) closeView(false);
      else if (active?.kind === 'team' && !canManage()) lostManagement(active, false);
    }
    function resetSession() {
      logoutRequest?.abort();
      logoutRequest = null;
      deniedCaps = null;
      closeView(false);
      clearLogin();
      nav.hidden = ownButton.hidden = teamButton.hidden = true;
    }
    function handleError(view, error, node, text) {
      if (!current(view)) return;
      if (error?.status === 401) return lockSession();
      if (error?.status === 403 && view.kind === 'team') return lostManagement(view, true);
      tell(node, failure(error, text), true);
    }
    async function change(view, node, path, body, pending, rejected, done, currentPassword) {
      if (!current(view) || view.busy) return;
      view.busy = view.fields.disabled = true;
      clearSecret(view);
      tell(node, pending);
      try {
        const result = await api(path, { method: 'POST', body, signal: view.ctrl.signal, login: Boolean(currentPassword) });
        if (!current(view)) return;
        view.busy = view.fields.disabled = false;
        clearConfirm(view);
        done(result);
      } catch (error) {
        if (!current(view)) return;
        if (currentPassword && error?.status === 401) {
          // A rejected current password and an expired session can both be HTTP 401.
          try { await api('/api/account', { signal: view.ctrl.signal }); }
          catch (probeError) { handleError(view, probeError, node, '无法确认登录状态，请检查连接。'); return; }
          if (!current(view)) return;
          tell(node, body.current_password ? '当前密码不正确，请重新输入。' : '请输入当前密码。', true);
          view.fields.disabled = false;
          currentPassword.value = '';
          currentPassword.setAttribute('aria-invalid', 'true');
          currentPassword.focus();
        } else handleError(view, error, node, rejected);
      } finally { if (current(view)) view.busy = view.fields.disabled = false; }
    }
    async function logout(view) {
      if (!current(view) || logoutRequest) return;
      const request = new AbortController();
      logoutRequest = request;
      clearSecret(view);
      wipe(view.shell.pane);
      view.fields.disabled = true;
      tell(view.notice, '正在退出登录…');
      try {
        await api('/api/logout', { method: 'POST', body: {}, signal: request.signal });
        if (logoutRequest !== request) return;
        announceAccountChange?.();
        lockSession();
      } catch (error) {
        if (logoutRequest === request) handleError(view, error, view.notice, '退出失败，请检查连接后重试。');
      } finally {
        if (logoutRequest === request) logoutRequest = null;
        if (current(view)) view.fields.disabled = false;
      }
    }

    function renderKeys(view) {
      view.keyList.replaceChildren();
      view.keyEmpty.hidden = view.keys.length > 0;
      for (const key of view.keys) {
        const entry = row(key.name, dateLabel(key.created_at));
        const revoke = button('撤销', 'text-btn', () => {
          confirmAction(view, entry.item, revoke, `撤销「${key.name}」后，使用这把密钥的 Agent 将失去访问权限。`, '确认撤销', () => {
            change(view, view.keyNote, `/api/account/keys/${encodeURIComponent(key.id)}/revoke`, {}, '正在撤销…', '撤销失败，请重试。', () => {
              view.keys = view.keys.filter((item) => item.id !== key.id);
              renderKeys(view);
              tell(view.keyNote, '密钥已撤销。');
              view.keyName.focus();
            });
          });
        });
        revoke.setAttribute('aria-label', `撤销 ${key.name}`);
        entry.actions.append(revoke);
        view.keyList.append(entry.item);
      }
    }
    async function loadKeys(view, group, retry) {
      group.disabled = true;
      retry.hidden = true;
      tell(view.keyNote, '正在读取密钥…');
      try {
        const data = await api('/api/account/keys', { signal: view.ctrl.signal });
        if (!current(view)) return;
        if (!Array.isArray(data?.keys) || !data.keys.every(validItem)) throw new Error();
        view.keys = data.keys;
        renderKeys(view);
        tell(view.keyNote);
        group.disabled = false;
      } catch (error) {
        if (!current(view)) return;
        handleError(view, error, view.keyNote, '密钥列表读取失败，请重试。');
        retry.hidden = false;
      }
    }
    function keySection(view) {
      const box = section('Agent 密钥');
      box.append(element('p', 'acct-help', '为每个 Agent 单独创建密钥，方便按名称撤销访问。'));
      const group = element('fieldset', 'acct-fields');
      const form = element('form');
      form.method = 'post';
      const keyName = field('account-key-name', '密钥名称');
      view.keyName = keyName.input;
      keyName.input.required = true;
      keyName.input.placeholder = '例如：剪辑工作站';
      const create = submitButton('生成密钥');
      const line = element('div', 'acct-form-line');
      line.append(keyName.wrap, create);
      form.append(line);
      view.keyNote = feedback();
      view.secretSlot = element('div');
      view.keyList = element('ul', 'acct-list');
      view.keyList.setAttribute('aria-label', '有效的 Agent 密钥');
      view.keyEmpty = element('p', 'acct-empty', '还没有 Agent 密钥。');
      view.keyEmpty.hidden = true;
      const retry = button('重新读取密钥', 'outline-btn', () => loadKeys(view, group, retry));
      form.addEventListener('submit', (event) => {
        event.preventDefault();
        const value = keyName.input.value.trim();
        if (!value) { tell(view.keyNote, '请输入密钥名称。', true); keyName.input.focus(); return; }
        change(view, view.keyNote, '/api/account/keys', { name: value }, '正在生成密钥…', '生成失败，请检查名称后重试。', (data) => {
          keyName.input.value = '';
          if (validItem(data?.key)) {
            view.keys = [data.key, ...view.keys.filter((key) => key.id !== data.key.id)];
            renderKeys(view);
          }
          if (typeof data?.secret === 'string' && data.secret) {
            tell(view.keyNote);
            showSecret(view, `「${value}」的 Agent 密钥`, data.secret, keyName.input);
          } else tell(view.keyNote, '服务未返回密钥原文。请检查名单，撤销这把密钥后再生成。', true);
        });
      });
      group.append(form, view.secretSlot, view.keyList, view.keyEmpty);
      box.append(group, view.keyNote, retry);
      view.fields.append(box);
      loadKeys(view, group, retry);
    }
    function renderOwn(view, account) {
      const identity = element('div', 'acct-identity');
      identity.append(element('bdi', '', account.name), element('span', '', account.can_manage ? '全库管理员' : '团队成员'));
      const box = section('登录密码');
      const hint = element('p', 'acct-help');
      const form = element('form');
      form.method = 'post';
      const old = field('account-current-password', '当前密码', 'password', 'current-password');
      const next = field('account-new-password', '新密码（至少 8 个字符）', 'password', 'new-password');
      next.input.minLength = 8;
      next.input.required = true;
      const submit = submitButton('修改密码');
      const note = feedback();
      note.id = 'account-password-status';
      for (const input of [old.input, next.input]) input.setAttribute('aria-describedby', note.id);
      old.input.addEventListener('input', () => old.input.removeAttribute('aria-invalid'));
      const actions = element('div', 'acct-actions');
      actions.append(submit);
      const inputs = element('div', 'acct-passwords');
      inputs.append(old.wrap, next.wrap);
      function passwordState() {
        old.wrap.hidden = !account.has_password;
        old.input.disabled = !account.has_password;
        old.input.required = account.has_password && account.source === 'local';
        if (account.password_change_recommended) hint.textContent = '请将临时密码改为自己的登录密码。';
        else if (!account.has_password) hint.textContent = '设置后即可使用用户名和密码登录。';
        else hint.textContent = account.source === 'config' ? '使用旧访问令牌登录时，可以留空当前密码。' : '';
        hint.classList.toggle('acct-recommended', Boolean(account.password_change_recommended));
        submit.textContent = account.has_password ? '修改密码' : '设置密码';
      }
      passwordState();
      form.append(inputs, actions, note);
      box.append(hint, form);
      view.fields.append(identity, box);
      form.addEventListener('submit', (event) => {
        event.preventDefault();
        const body = { password: next.input.value };
        if (account.has_password && old.input.value) body.current_password = old.input.value;
        change(view, note, '/api/account/password', body, '正在保存密码…', '保存失败，请检查当前密码与新密码是否符合要求。', (data) => {
          account = validItem(data?.account) ? data.account : { ...account, has_password: true, password_change_recommended: false };
          wipe(form);
          passwordState();
          tell(note, '登录密码已更新。');
          announceAccountChange?.();
          submit.focus();
        }, old.input);
      });
      keySection(view);
      const accountActions = element('div', 'acct-actions acct-session-actions');
      accountActions.append(button('切换账号', 'outline-btn', () => {
        prepareLogin(true);
        byId('login-title').textContent = '切换登录账号';
        if (!login.open) login.showModal();
      }), button('退出登录', 'plain-btn', () => logout(view)));
      view.fields.append(accountActions);
    }

    function renderMembers(view, selectedId) {
      let selected;
      view.memberList.replaceChildren();
      view.memberEmpty.hidden = view.accounts.length > 0;
      for (const account of view.accounts) {
        const labels = [account.enabled ? '已启用' : '已停用'];
        if (account.can_manage) labels.push('全库管理员');
        if (account.source !== 'local') labels.push('配置账号（只读）');
        const entry = row(account.name, labels.join(' / '));
        if (account.source === 'local') {
          const reset = button('重置密码', 'text-btn', () => memberAction(view, entry.item, reset, account, 'reset'));
          const action = account.enabled ? 'disable' : 'enable';
          const toggleMember = button(account.enabled ? '停用' : '启用', 'plain-btn', () => memberAction(view, entry.item, toggleMember, account, action));
          for (const node of [reset, toggleMember]) node.setAttribute('aria-label', `${node.textContent} ${account.name}`);
          entry.actions.append(reset, toggleMember);
          if (account.id === selectedId) selected = { reset, toggle: toggleMember };
        }
        view.memberList.append(entry.item);
      }
      return selected;
    }
    function saveMember(view, updated) {
      const index = view.accounts.findIndex((account) => String(account.id) === String(updated.id));
      if (index < 0) view.accounts.unshift(updated);
      else view.accounts[index] = updated;
      return renderMembers(view, updated.id);
    }
    function memberAction(view, item, origin, member, action) {
      if (!current(view) || member.source !== 'local') return;
      const label = { reset: '重置密码', disable: '停用', enable: '启用' }[action];
      const submit = (password) => {
        if (!current(view) || member.source !== 'local') return;
        change(view, view.memberNote, `/api/team/accounts/${encodeURIComponent(member.id)}/${action}`, password ? { password } : {}, `正在${label}…`, `${label}失败，请重新读取名单后重试。`, (data) => {
          const updated = validItem(data?.account) ? data.account : { ...member, enabled: action === 'reset' ? member.enabled : action === 'enable' };
          const controls = saveMember(view, updated);
          const returnFocus = (action === 'reset' ? controls?.reset : controls?.toggle) || view.listTitle;
          tell(view.memberNote, action === 'reset' ? '密码已重置。' : action === 'enable' ? '成员已启用。' : '成员已停用。');
          if (action === 'reset' && data?.temporary_password) showSecret(view, `「${updated.name}」的临时密码`, data.temporary_password, returnFocus);
          else returnFocus.focus();
        });
      };
      if (action === 'enable') { submit(''); return; }
      const description = action === 'reset' ? `为「${member.name}」重置密码？原密码、已登录的会话和 Agent 密钥将失效。` : `停用「${member.name}」？成员将退出登录，其 Agent 密钥也会被撤销。`;
      confirmAction(view, item, origin, description, `确认${label}`, submit, action === 'reset');
    }
    function renderTeam(view) {
      const create = section('创建成员');
      const form = element('form');
      form.method = 'post';
      const member = field('team-account-name', '成员用户名');
      member.input.required = true;
      const line = element('div', 'acct-form-line');
      line.append(member.wrap, submitButton('创建成员'));
      const custom = optionalPassword('team-account-password');
      form.append(line, element('p', 'acct-help', '默认生成临时密码，创建后可复制给成员。'), custom.details);
      const createNote = feedback();
      view.secretSlot = element('div');
      create.append(form, createNote, view.secretSlot);
      const list = section('成员名单');
      view.listTitle = list.firstElementChild;
      view.listTitle.tabIndex = -1;
      view.memberList = element('ul', 'acct-list');
      view.memberList.setAttribute('aria-label', '成员名单');
      view.memberEmpty = element('p', 'acct-empty', '还没有团队成员。');
      view.memberNote = feedback();
      list.append(view.memberNote, view.memberList, view.memberEmpty);
      view.fields.append(create, list);
      renderMembers(view);
      form.addEventListener('submit', (event) => {
        event.preventDefault();
        const name = member.input.value.trim();
        if (!name) { tell(createNote, '请输入成员用户名。', true); member.input.focus(); return; }
        const body = { name };
        if (custom.details.open && custom.input.value) body.password = custom.input.value;
        change(view, createNote, '/api/team/accounts', body, '正在创建成员…', '创建失败，请检查用户名是否可用、密码是否符合要求。', (data) => {
          wipe(form);
          custom.details.open = false;
          if (validItem(data?.account)) saveMember(view, data.account);
          tell(createNote, '成员已创建。');
          if (data?.temporary_password) showSecret(view, `「${name}」的临时密码`, data.temporary_password, member.input);
          else member.input.focus();
        });
      });
    }
    async function openView(kind) {
      if (!signedIn() || (kind === 'team' && !canManage()) || logoutRequest) return;
      closeView(false);
      const shell = kind === 'team' ? team : own;
      const view = { kind, shell, ctrl: new AbortController(), fields: element('fieldset', 'acct-fields'), notice: feedback(), busy: false };
      active = view;
      shell.pane.replaceChildren(view.notice, view.fields);
      tell(view.notice, kind === 'team' ? '正在读取成员名单…' : '正在读取账号…');
      shell.dialog.showModal();
      try {
        const data = await api(kind === 'team' ? '/api/team/accounts' : '/api/account', { signal: view.ctrl.signal });
        if (!current(view)) return;
        tell(view.notice);
        if (kind === 'team') {
          if (!Array.isArray(data?.accounts) || !data.accounts.every(validItem)) throw new Error();
          view.accounts = data.accounts.slice();
          renderTeam(view);
        } else {
          if (!validItem(data?.account)) throw new Error();
          if (data.account.can_manage === false && state.caps.can_manage) { deniedCaps = state.caps; sync(); }
          renderOwn(view, data.account);
        }
      } catch (error) {
        if (!current(view)) return;
        handleError(view, error, view.notice, '读取失败，请检查连接后重试。');
        if (current(view)) view.fields.append(button('重新读取', 'outline-btn', () => openView(kind)));
      }
    }
    window.addEventListener('pagehide', resetSession);
    window.addEventListener('pageshow', sync);
    clearLogin();
    sync();
    instance = Object.freeze({ submitLogin, prepareLogin, resetSession, sync });
    return instance;
  }
  window.CueBackAccounts = Object.freeze({ init });
})();
