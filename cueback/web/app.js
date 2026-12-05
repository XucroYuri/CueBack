(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const narrow = matchMedia('(max-width: 59.99rem)');
  const svgNS = 'http://www.w3.org/2000/svg';
  const state = {
    caps: null, libraries: [], scope: new Set(), librariesLoaded: false, libraryError: '',
    locked: false, query: '', stage: 'boot', problem: '', groups: [], clips: new Map(),
    group: null, clip: null, favorites: null, onlySaved: false, favoritesView: false, unavailableFavorites: 0, saving: new Set(),
    panel: 'results', focused: false,
  };
  const selectionByFilm = new Map();
  const inspectorPosition = new Map();
  const views = new Map();
  const scans = new Set();
  const accountChanges = typeof BroadcastChannel === 'function' ? new BroadcastChannel('cueback-session') : null;
  let currentView = '', session = 0, capabilityRequest = 0, libraryRequest = 0, queryRequest = null;
  let browsePage = null;
  let memberEditor = null;
  let scanTimer, preparation, pendingPlay = null, emptyAction, retryFavorite;
  let focusOrigin, previewOrigin, focusScroll, previewResultsY = 0;
  let trimContext = null, trimOrigin = null, trimRequest = 0, trimSubmitting = false, trimController = null;
  let folderMode = 'path', folderPage, folderRequest, folderStack = [], rootOffsets = [], libraryOpening = 0;
  const player = { video: null, mode: 'clip', phase: 'idle', muted: false, error: '' };
  const accountsUI = window.CueBackAccounts.init({ api, state, lockSession, reconnectAccount,
    announceAccountChange: () => accountChanges?.postMessage('changed'), refreshCapabilities: loadCapabilities });

  function text(id, value) {
    const node = $(id);
    if (node.textContent !== value) node.textContent = value;
  }
  function icon(name) {
    const svg = document.createElementNS(svgNS, 'svg');
    const use = document.createElementNS(svgNS, 'use');
    svg.setAttribute('aria-hidden', 'true');
    use.setAttribute('href', `#i-${name}`);
    svg.append(use);
    return svg;
  }
  function symbol(id, name) { $(id).setAttribute('href', `#i-${name}`); }
  function element(tag, className, content) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (content != null) node.textContent = content;
    return node;
  }
  function makeButton(className, label) {
    const button = element('button', className);
    button.type = 'button';
    button.setAttribute('aria-label', label);
    return button;
  }
  function dialogOpen(dialog) { if (!dialog.open) dialog.showModal(); }
  function message(error) { return error.message || '请求失败，请重试。'; }
  function code(ms) {
    const n = Math.max(0, Math.round(ms));
    const hours = Math.floor(n / 3600000);
    const minutes = String(Math.floor(n / 60000) % 60).padStart(2, '0');
    const seconds = String(Math.floor(n / 1000) % 60).padStart(2, '0');
    return `${hours ? `${hours}:` : ''}${minutes}:${seconds}.${String(n % 1000).padStart(3, '0')}`;
  }
  function inputCode(ms) {
    const n = Math.max(0, Math.round(ms));
    const hours = Math.floor(n / 3600000);
    const minutes = String(Math.floor(n / 60000) % 60).padStart(2, '0');
    const seconds = String(Math.floor(n / 1000) % 60).padStart(2, '0');
    return `${hours ? `${String(hours).padStart(2, '0')}:` : ''}${minutes}:${seconds}.${String(n % 1000).padStart(3, '0')}`;
  }
  function parseTimeInput(raw) {
    const value = String(raw).trim();
    if (!value) return { error: '请输入时间。' };
    const split = value.split('.');
    if (split.length > 2) return { error: '请使用 mm:ss[.fff] 或 hh:mm:ss[.fff] 输入时间。' };
    const clock = split[0].split(':');
    if (![2, 3].includes(clock.length) || clock.some((part) => !/^\d{1,2}$/.test(part))) {
      return { error: '请使用 mm:ss[.fff] 或 hh:mm:ss[.fff] 输入时间。' };
    }
    if (split[1] != null && !/^\d{1,3}$/.test(split[1])) return { error: '小数位最多三位，用于表示毫秒。' };
    const [hours, minutes, seconds] = clock.length === 3 ? clock.map(Number) : [0, ...clock.map(Number)];
    if (minutes > 59 || seconds > 59) return { error: '分钟和秒必须在 00–59 之间。' };
    const fraction = split[1] || '';
    return { ms: ((hours * 3600 + minutes * 60 + seconds) * 1000) + Number(fraction.padEnd(3, '0')) };
  }
  function evidence(clip) {
    const parts = Array.isArray(clip.evidence) ? clip.evidence : [clip.evidence];
    return parts.map((item) => typeof item === 'string' ? item : item?.text || item?.description || item?.quote).filter(Boolean).join('；') || '未提供命中依据';
  }
  const kinds = { subtitle: '字幕', subtitles: '字幕', dialogue: '台词', title: '片名', filename: '片名', visual: '画面', video: '画面', audio: '声音', speech: '语音', semantic: '语义候选', model: '模型', note: '笔记', metadata: '影片信息', window: '画面窗口', manual: '手动调整' };
  const libraryStates = { ready: '可检索', idle: '空闲', empty: '尚未入库', new: '待扫描', registered: '待扫描', unscanned: '待扫描', scanning: '扫描中', indexing: '索引中', queued: '已排队', pending: '等待处理', error: '扫描失败', failed: '扫描失败', missing: '目录缺失', offline: '离线' };
  function displayLibraryName(lib) {
    const duplicates = state.libraries.filter((item) => item.name === lib.name);
    if (duplicates.length < 2) return lib.name;
    const id = String(lib.id);
    let length = 6;
    while (length < id.length && duplicates.some((item) => item !== lib && String(item.id).startsWith(id.slice(0, length)))) length++;
    return `${lib.name} · ${id.slice(0, length)}`;
  }
  function libraryName(id) {
    const lib = state.libraries.find((item) => String(item.id) === String(id));
    return lib ? displayLibraryName(lib) : '片库';
  }
  function working(lib) { return ['scanning', 'indexing', 'queued', 'pending'].includes(lib.status); }
  function sourceUrl(raw) {
    if (typeof raw !== 'string' || !raw.trim()) return '';
    try {
      const url = new URL(raw, document.baseURI);
      return ['http:', 'https:'].includes(url.protocol) || url.protocol === location.protocol ? url.href : '';
    } catch { return ''; }
  }
  async function api(path, { method = 'GET', body, signal, login = false } = {}) {
    const ticket = session;
    let response;
    try {
      response = await fetch(path, {
        method, credentials: 'same-origin', cache: 'no-store', signal,
        headers: body === undefined ? { Accept: 'application/json' } : { Accept: 'application/json', 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch (error) {
      if (error.name === 'AbortError') throw error;
      throw new Error('连接服务失败，请检查服务地址和网络。');
    }
    if (response.status === 401 && !login && !signal?.aborted && ticket === session) lockSession();
    const raw = await response.text();
    let data = null;
    if (raw) {
      try { data = JSON.parse(raw); }
      catch { if (response.ok) throw new Error('服务返回了无法读取的数据。'); }
    }
    if (!response.ok) {
      if (response.status === 403 && ticket === session && state.caps?.can_manage && method === 'POST' && ['/api/library-folders', '/api/libraries'].includes(path)) {
        if (!signal?.aborted && await loadCapabilities() && !state.caps.can_manage) await loadLibraries();
      }
      const detail = data?.error?.message || data?.error || data?.detail || data?.message;
      const reason = { 401: login ? '令牌无效，请重新输入。' : '请登录团队服务。', 403: '当前账号没有访问权限。', 404: '服务找不到这项资源。', 409: '资源状态已改变，请刷新后重试。', 429: '服务繁忙，请稍后重试。' };
      const error = new Error(typeof detail === 'string' && detail ? detail : reason[response.status] || `服务请求失败（HTTP ${response.status}）。`);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function rememberView() {
    if (currentView && state.clip) {
      views.set(currentView, { id: state.clip.key, resultsY: $('results-scroll').scrollTop, inspectorY: $('inspect-scroll').scrollTop });
      if (views.size > 60) views.delete(views.keys().next().value);
    }
  }
  function viewKey() { return JSON.stringify([state.query, [...state.scope].sort(), state.onlySaved, state.favoritesView]); }
  function clearResults() {
    closeTrimDialog();
    releaseVideo();
    pendingPlay = null;
    browsePage = null;
    state.groups = [];
    state.clips = new Map();
    state.group = state.clip = null;
    currentView = '';
    resetPreparation();
    $('result-list').replaceChildren();
    $('hit-list').replaceChildren();
    renderInspector();
  }
  function lockSession() {
    if (state.locked) return;
    accountsUI.resetSession();
    rememberView();
    state.locked = true;
    session++;
    queryRequest?.abort();
    clearTimeout(scanTimer);
    scans.clear();
    state.caps = null;
    state.libraries = [];
    state.librariesLoaded = false;
    state.libraryError = '';
    state.favorites = null;
    state.favoritesView = state.onlySaved = false;
    state.scope.clear();
    state.query = '';
    $('query').value = '';
    selectionByFilm.clear();
    inspectorPosition.clear();
    views.clear();
    state.unavailableFavorites = 0;
    state.saving.clear();
    state.stage = 'locked';
    closeMembers();
    if ($('library-dialog').open) $('library-dialog').close();
    resetFolderBrowser();
    if ($('access-dialog').open) $('access-dialog').close();
    if ($('connection-dialog').open) $('connection-dialog').close();
    if ($('keys-dialog').open) $('keys-dialog').close();
    applyView('results', false);
    writeHistory('replaceState', false);
    clearResults();
    libraryNote('');
    favoriteNotice('');
    renderLibraries();
    renderWorkspace();
    showLogin();
  }
  async function loadCapabilities() {
    const ticket = session, request = ++capabilityRequest;
    let caps;
    try { caps = await api('/api/capabilities'); }
    catch (error) {
      if (ticket !== session || request !== capabilityRequest) return false;
      throw error;
    }
    if (ticket !== session || request !== capabilityRequest) return false;
    if (!['personal', 'team'].includes(caps?.mode) || typeof caps.model_enabled !== 'boolean' || typeof caps.can_manage !== 'boolean') throw new Error('服务没有返回有效的能力信息。');
    state.caps = caps;
    if (!caps.can_manage && $('library-dialog').open) {
      $('library-dialog').close();
      resetFolderBrowser();
    }
    renderLibraries();
    return true;
  }
  async function refreshLibraries() {
    const ticket = session;
    try {
      if (state.caps?.mode === 'team' && !await loadCapabilities()) return;
      await loadLibraries();
    } catch (error) {
      if (ticket === session) libraryNote(`片库权限刷新失败。${message(error)}`, true);
    }
  }
  async function connect() {
    const ticket = session, initialRequest = queryRequest;
    state.stage = 'boot';
    state.problem = '';
    renderWorkspace();
    try {
      if (!await loadCapabilities()) return;
      renderWorkspace();
      await Promise.all([loadLibraries(), loadFavorites()]);
      if (ticket !== session || queryRequest !== initialRequest) return;
      state.stage = 'idle';
      renderWorkspace();
      if (state.libraries.length) search(state.query);
    } catch (error) {
      if (ticket !== session) return;
      state.caps = null;
      state.stage = 'offline';
      state.problem = message(error);
      renderLibraries();
      renderWorkspace();
    }
  }
  function canManageMembers() { return state.caps?.mode === 'team' && state.caps.can_manage === true; }
  function renderLibraries() {
    accountsUI.sync();
    const list = $('library-list');
    const active = document.activeElement;
    const activeId = active?.dataset.lib;
    const manageMembers = canManageMembers();
    const fragment = document.createDocumentFragment();
    for (const lib of state.libraries) {
      const id = String(lib.id);
      const selected = !state.favoritesView && state.scope.has(id);
      const row = element('div', 'library-row');
      const status = libraryStates[lib.status] || lib.status;
      const name = displayLibraryName(lib);
      const choose = makeButton('library-select', `${name}，${status}，限定检索范围`);
      choose.dataset.lib = id;
      choose.setAttribute('aria-pressed', String(selected));
      choose.title = name;
      const words = element('span');
      words.append(element('strong', '', name), element('small', '', `${status}　${lib.asset_count} 部 / ${lib.clip_count} 段`));
      const progress = lib.scan_progress;
      if (working(lib) && Number.isInteger(progress?.files_done) && progress.files_seen > 0) {
        const windows = Number.isInteger(progress.windows_total) ? ` · 当前 ${progress.windows_done}/${progress.windows_total} 窗` : '';
        words.append(element('small', '', `已处理 ${progress.files_done} 部${windows}`));
      }
      choose.append(icon(selected ? 'check' : 'folder'), words);
      row.append(choose);
      if (state.caps?.can_scan ?? state.caps?.can_manage) {
        const label = `${lib.status === 'new' ? '扫描' : '重新扫描'}「${lib.name}」`;
        const scan = makeButton('icon-btn scan', label);
        scan.dataset.lib = id;
        scan.title = label;
        scan.disabled = scans.has(id) || working(lib);
        scan.append(icon('refresh'));
        row.append(scan);
      }
      if (manageMembers) {
        row.classList.add('with-members');
        const access = makeButton('member-access', `「${lib.name}」的成员访问`);
        access.dataset.lib = id;
        access.setAttribute('aria-haspopup', 'dialog');
        access.setAttribute('aria-controls', 'members-dialog');
        access.append(icon('members'), document.createTextNode('成员访问'));
        row.append(access);
      }
      fragment.append(row);
    }
    list.replaceChildren(fragment);
    if (memberEditor && (!manageMembers || !state.libraries.some((lib) => String(lib.id) === memberEditor.id))) closeMembers();
    if (activeId !== undefined) [...list.querySelectorAll('button')].find((b) => b.dataset.lib === activeId && b.className === active.className)?.focus({ preventScroll: true });
    text('library-count', state.librariesLoaded ? String(state.libraries.length) : '');
    $('all-libraries').setAttribute('aria-pressed', String(!state.scope.size && !state.favoritesView));
    $('all-libraries').disabled = !state.librariesLoaded;
    $('all-favorites').setAttribute('aria-pressed', String(state.favoritesView));
    $('all-favorites').disabled = !state.caps || !state.favorites;
    $('refresh-libraries').disabled = !state.caps;
    $('add-library').hidden = !state.caps?.can_manage;
    $('library-access').hidden = state.caps?.mode !== 'team';
    text('model-note', !state.caps ? '' : state.caps.model_enabled ? '已启用模型检索' : '片名与字幕检索');
    const names = state.libraries.filter((lib) => state.scope.has(String(lib.id))).map((lib) => lib.name);
    const scope = state.librariesLoaded ? (names.length ? names.join('、') : '全部片库') : '';
    text('scope-hint', state.favoritesView ? '全部已授权片库' : scope ? `搜索范围　${scope}` : '');
    $('scope-hint').title = scope;
  }
  function libraryNote(value, error = false) {
    text('library-note', value);
    $('library-note').dataset.tone = error ? 'error' : '';
  }
  async function loadLibraries() {
    if (!state.caps) return;
    const ticket = session, sequence = ++libraryRequest;
    clearTimeout(scanTimer);
    try {
      const data = await api('/api/libraries');
      if (session !== ticket || sequence !== libraryRequest) return;
      if (!Array.isArray(data?.libraries)) throw new Error('服务没有返回有效的片库列表。');
      const previousScope = [...state.scope].sort().join('\n');
      const wasLoaded = state.librariesLoaded;
      const previousLibraries = new Map(state.libraries.map((lib) => [String(lib.id), lib]));
      state.libraries = data.libraries;
      state.librariesLoaded = true;
      state.libraryError = '';
      const existing = new Set(state.libraries.map((lib) => String(lib.id)));
      state.scope = new Set([...state.scope].filter((id) => existing.has(id)));
      const scanning = state.libraries.some(working);
      const failed = state.libraries.some((lib) => ['error', 'failed', 'offline', 'missing'].includes(lib.status));
      if (scanning) libraryNote('大库首次扫描可能需要较长时间，关闭页面后服务仍会继续扫描。');
      else if (failed) libraryNote((state.caps.can_scan ?? state.caps.can_manage) ? '请检查失败片库的目录挂载和读取权限，再重新扫描。' : '有片库未完成扫描，请联系管理员检查。', true);
      else if (!state.libraries.length) libraryNote(state.caps.can_manage ? '尚未添加片库。' : '当前账号还没有可访问的片库。');
      else libraryNote('');
      renderLibraries();
      const changed = state.groups.some((group) => !existing.has(String(group.first.library_id))) ||
        previousScope !== [...state.scope].sort().join('\n') ||
        (wasLoaded && (previousLibraries.size !== state.libraries.length || state.libraries.some((lib) => {
          const prior = previousLibraries.get(String(lib.id));
          const metadataReady = prior?.scan_progress?.phase === 'discovering' && lib.scan_progress?.phase === 'embedding';
        return !prior || (!state.groups.length && metadataReady) || (!working(lib) && (working(prior) || prior.asset_count !== lib.asset_count));
        })));
      if (changed) {
        if (state.libraries.length) {
          if (state.favoritesView) showFavorites();
          else search(state.query);
        } else {
          queryRequest?.abort();
          queryRequest = null;
          state.stage = 'idle';
          clearResults();
        }
      }
      if (document.visibilityState !== 'hidden') {
        const retrying = state.libraries.some((lib) => Number.isFinite(lib.scan_retry_at));
        scanTimer = setTimeout(loadLibraries, scanning ? 2200 : retrying ? 5000 : 45_000);
      }
    } catch (error) {
      if (ticket !== session || sequence !== libraryRequest) return;
      state.libraryError = message(error);
      libraryNote(`片库刷新失败。${state.libraryError}`, true);
      if (state.libraries.some(working)) scanTimer = setTimeout(loadLibraries, 5000);
    }
    renderWorkspace();
  }
  function changeScope(id) {
    rememberView();
    if (id == null) state.scope.clear();
    else if (state.scope.has(id)) state.scope.delete(id);
    else state.scope.add(id);
    renderLibraries();
    if (state.libraries.length) search(state.query);
    else renderWorkspace();
  }
  async function scanLibrary(id) {
    if (scans.has(id) || !(state.caps?.can_scan ?? state.caps?.can_manage)) return;
    const ticket = session;
    scans.add(id);
    renderLibraries();
    try {
      const job = await api(`/api/libraries/${encodeURIComponent(id)}/scan`, { method: 'POST' });
      if (ticket !== session) return;
      const lib = state.libraries.find((item) => String(item.id) === id);
      if (lib) lib.status = job.status === 'queued' ? 'queued' : 'scanning';
      libraryNote(`已提交「${libraryName(id)}」的扫描。大库首次扫描可能需要较长时间。`);
      renderWorkspace();
      clearTimeout(scanTimer);
      scanTimer = setTimeout(loadLibraries, 500);
    } catch (error) {
      if (ticket === session) libraryNote(`扫描请求失败。${message(error)}`, true);
    } finally {
      if (ticket === session) { scans.delete(id); renderLibraries(); }
    }
  }
  function showLogin(switching = false) {
    text('login-title', switching ? $('switch-account').textContent : '登录团队服务');
    text('login-copy', switching ? '输入要切换的团队账号。' : '使用管理员开通的用户名和密码进入团队片库。');
    $('token').value = '';
    text('login-error', '');
    accountsUI.prepareLogin(switching);
    dialogOpen($('login-dialog'));
  }
  function openAccess() {
    if (state.caps?.mode !== 'team') return;
    const admin = state.caps.can_manage;
    let role = '片库对当前账号只读。你可以检索和预览已授权的片库。';
    if (admin) role = '当前账号是全库管理员，可以添加、扫描片库，也可以从片库列表管理每个库的成员访问。';
    else if (state.caps.can_scan) role = '你可以重新扫描已授权的片库。添加片库需要全库管理员。';
    text('access-role', role);
    $('access-help').hidden = admin;
    text('switch-account', admin ? '切换登录账号' : '切换管理员登录');
    dialogOpen($('access-dialog'));
  }
  function memberStatus(value, error = false) {
    text('members-status', value);
    $('members-status').dataset.tone = error ? 'error' : '';
  }
  function clearMemberChoices(editor) {
    editor.revision = null;
    editor.choices = [];
    $('members-list').replaceChildren();
    $('members-fields').hidden = true;
  }
  function closeMembers() {
    const editor = memberEditor;
    if (!editor) return;
    memberEditor = null;
    editor.controller.abort();
    clearMemberChoices(editor);
    $('members-fields').removeAttribute('aria-busy');
    $('members-reload').hidden = true;
    updateMemberSave();
    text('members-cancel', '取消');
    text('members-library', '');
    memberStatus('');
    const dialog = $('members-dialog');
    if (dialog.open) dialog.close();
    if (session !== editor.session || document.querySelector('dialog[open]')) return;
    const origin = canManageMembers() && [...document.querySelectorAll('.member-access')].find((button) => button.dataset.lib === editor.id);
    (origin || $('libraries-heading')).focus({ preventScroll: true });
  }
  function validMemberSnapshot(data) {
    if (data?.revision == null || !Array.isArray(data.members)) return false;
    const names = new Set();
    return data.members.every((row) => {
      if (!row || typeof row.name !== 'string' || !row.name || names.has(row.name) ||
          !['fixed', 'granted', 'none'].includes(row.access) || typeof row.editable !== 'boolean') return false;
      names.add(row.name);
      return true;
    });
  }
  function showMemberChoices(editor, data) {
    editor.revision = data.revision;
    const fragment = document.createDocumentFragment();
    editor.choices = data.members.map((member) => {
      const label = element('label', 'member-option');
      const input = element('input');
      const fixed = member.access === 'fixed';
      const editable = member.editable && !fixed;
      input.type = 'checkbox';
      input.defaultChecked = member.access !== 'none';
      input.disabled = !editable;
      label.append(input, element('bdi', '', member.name));
      if (!editable) label.append(element('small', '', fixed ? '固定配置（只读）' : '不允许工作台管理'));
      fragment.append(label);
      return { name: member.name, editable, input };
    });
    $('members-list').replaceChildren(fragment);
    $('members-fields').hidden = !editor.choices.length;
    const editable = editor.choices.some((choice) => choice.editable);
    text('members-legend', editable ? '勾选要授权访问此片库的成员' : '成员名单');
    if (!editor.choices.length) memberStatus('暂无团队成员。');
    else memberStatus(editable ? '' : '此片库没有可在工作台编辑的成员。');
  }
  function memberChoicesChanged(editor) {
    return editor.choices.some(({ editable, input }) => editable && input.checked !== input.defaultChecked);
  }
  function updateMemberSave() {
    $('members-save').disabled = !memberEditor || memberEditor.busy || !memberChoicesChanged(memberEditor);
  }
  function currentMemberEditor(editor) {
    return editor === memberEditor && editor.session === session && canManageMembers() && $('members-dialog').open;
  }
  async function requestMembers(editor, save = false) {
    if (!editor || !currentMemberEditor(editor) || editor.busy || (save && !memberChoicesChanged(editor))) return;
    let body;
    if (save) {
      const granted = editor.choices.filter(({ editable, input }) => editable && input.checked).map(({ name }) => name);
      body = { revision: editor.revision, granted };
    } else {
      clearMemberChoices(editor);
      if (document.activeElement === $('members-reload')) $('members-title').focus();
    }
    editor.busy = true;
    $('members-fields').setAttribute('aria-busy', 'true');
    $('members-fields').disabled = true;
    $('members-reload').hidden = true;
    updateMemberSave();
    text('members-cancel', save ? '关闭' : '取消');
    memberStatus(save ? '正在保存成员访问…' : '正在读取成员名单…');
    try {
      const data = await api(`/api/libraries/${encodeURIComponent(editor.id)}/members`, {
        method: save ? 'POST' : 'GET', body, signal: editor.controller.signal,
      });
      if (!currentMemberEditor(editor)) return;
      if (!validMemberSnapshot(data)) {
        clearMemberChoices(editor);
        throw new Error('服务返回的成员名单无效，请重新加载。');
      }
      if (save) {
        closeMembers();
        libraryNote(`已保存「${libraryName(editor.id)}」的成员访问。`);
      } else showMemberChoices(editor, data);
    } catch (error) {
      if (!currentMemberEditor(editor)) return;
      if (error.status === 403 || error.status === 404) {
        if (error.status === 403) {
          state.caps = { ...state.caps, can_manage: false, can_scan: false };
          renderLibraries();
          renderWorkspace();
        } else closeMembers();
        await refreshLibraries();
        if (editor.session === session && !memberEditor) libraryNote(error.status === 403 ? '当前账号没有管理此片库成员访问的权限。' : '此片库的成员名单不可用，请刷新片库后重试。', true);
        return;
      }
      const conflict = error.status === 409;
      if (conflict) clearMemberChoices(editor);
      memberStatus(conflict ? '成员访问已变更。请重新加载名单并重新选择，再保存。' : `${save ? '保存失败' : '读取失败'}。${message(error)}`, true);
      if (editor.revision === null) {
        $('members-reload').hidden = false;
        $('members-reload').focus();
      }
    } finally {
      if (currentMemberEditor(editor)) {
        editor.busy = false;
        $('members-fields').removeAttribute('aria-busy');
        $('members-fields').disabled = false;
        text('members-cancel', '取消');
        updateMemberSave();
      }
    }
  }
  function openMembers(id) {
    const library = state.libraries.find((lib) => String(lib.id) === id);
    if (!canManageMembers() || !library) return;
    closeMembers();
    const editor = { id, session, controller: new AbortController(), choices: [], revision: null, busy: false };
    memberEditor = editor;
    text('members-library', library.name);
    dialogOpen($('members-dialog'));
    requestMembers(editor);
  }
  function showLibraries() {
    goPanel('libraries');
    $('libraries-heading').focus();
  }
  function resetFolderBrowser() {
    folderRequest?.abort();
    folderRequest = null;
    folderPage = null;
    folderStack = [];
    rootOffsets = [];
    libraryOpening++;
    $('library-path').value = $('folder-name').value = '';
    $('library-path').removeAttribute('aria-invalid');
    $('folder-list').replaceChildren();
    $('folder-retry').onclick = null;
    text('folder-current', '允许的媒体目录');
    text('folder-status', '');
    text('library-error', '');
    $('library-submit').disabled = false;
    $('library-fields').disabled = false;
    $('choose-path').disabled = false;
    text('library-submit', '添加并扫描');
  }
  function showLibraryMode(mode) {
    folderMode = mode;
    const isBrowse = mode === 'browse';
    $('browse-pane').hidden = !isBrowse;
    $('path-pane').hidden = isBrowse;
    $('browse-mode').setAttribute('aria-pressed', String(isBrowse));
    $('path-mode').setAttribute('aria-pressed', String(!isBrowse));
    text('library-error', '');
    if (isBrowse) {
      if (folderPage) renderFolderPage();
      else browseFolders({});
    } else {
      folderRequest?.abort();
      folderRequest = null;
      $('library-submit').disabled = false;
      $('library-path').focus();
    }
  }
  function renderFolderPage(error = '', retry = null) {
    const busy = !!folderRequest;
    const current = folderPage?.current;
    const folders = folderPage?.folders || [];
    text('folder-current', current?.path || '允许的媒体目录');
    const list = $('folder-list');
    const rows = folders.map((folder, index) => {
      const button = element('button', 'folder-row');
      button.type = 'button';
      button.dataset.folder = index;
      button.disabled = busy;
      button.append(icon('folder'), element('span', '', current ? folder.name : folder.path));
      return button;
    });
    list.replaceChildren(...rows);
    list.setAttribute('aria-busy', String(busy));
    $('folder-back').hidden = !current && !rootOffsets.length;
    text('folder-back-label', current ? '返回上一级' : '上一页允许目录');
    $('folder-roots').hidden = !current && !error;
    $('folder-more').hidden = folderPage?.next_offset == null;
    $('folder-lookup').hidden = !current;
    $('folder-retry').hidden = !retry;
    $('folder-retry').onclick = retry;
    for (const id of ['folder-back', 'folder-roots', 'folder-more', 'open-folder-name']) $(id).disabled = busy;
    $('library-submit').disabled = !current || busy || !!error;
    text('library-error', error);
    if (busy) text('folder-status', '正在读取文件夹…');
    else if (error) text('folder-status', '');
    else if (current) text('folder-status', folderPage.truncated ? '仅显示部分子文件夹。可按完整名称打开其余文件夹。' : folders.length ? '' : '这里没有可浏览的子文件夹。可以添加当前目录。');
    else if (folders.length) text('folder-status', folderPage.unavailable ? '部分允许的目录当前不可读取。' : '选择一个服务允许的媒体目录。');
    else text('folder-status', folderPage?.unavailable ? '允许的目录暂不可读取。请检查服务端挂载和读取权限。' : '此页没有可用的媒体目录。请由服务管理员检查团队允许目录配置。');
  }
  async function browseFolders(body, { stack = [], offsets = [], focus = false } = {}) {
    folderRequest?.abort();
    const request = new AbortController();
    folderRequest = request;
    renderFolderPage();
    try {
      const page = await api('/api/library-folders', { method: 'POST', body, signal: request.signal });
      if (folderRequest !== request) return;
      if (!Array.isArray(page?.folders)) throw new Error('服务没有返回有效的目录列表。');
      folderPage = page;
      folderStack = stack;
      rootOffsets = offsets;
      $('folder-name').value = '';
      folderRequest = null;
      renderFolderPage();
      if (focus) $('folder-location').focus();
    } catch (error) {
      if (folderRequest !== request) return;
      folderRequest = null;
      renderFolderPage(message(error), () => browseFolders(body, { stack, offsets, focus: true }));
      if (focus) $('folder-retry').focus();
    }
  }
  function enterFolder(folder, child) {
    const current = folderPage?.current;
    const stack = [...folderStack, current || null];
    const body = { folder };
    if (child !== undefined) body.child = child;
    browseFolders(body, { stack, offsets: rootOffsets, focus: true });
  }
  function backFolder() {
    if (folderPage?.current) {
      const previous = folderStack.at(-1);
      const body = previous ? { folder: previous } : { offset: rootOffsets.at(-1) || 0 };
      browseFolders(body, { stack: folderStack.slice(0, -1), offsets: rootOffsets, focus: true });
    } else {
      const offsets = rootOffsets.slice(0, -1);
      browseFolders({ offset: offsets.at(-1) || 0 }, { offsets, focus: true });
    }
  }
  function lookupFolder() {
    const current = folderPage?.current;
    const name = $('folder-name').value;
    if (current && name && !folderRequest) enterFolder(current, name);
  }
  function openLibrary() {
    if (!state.caps?.can_manage) return;
    resetFolderBrowser();
    const local = state.caps.mode === 'personal';
    text('path-help', local ? '输入本机存放视频的文件夹路径。添加后会自动扫描。' : '选择存放视频的服务端文件夹，也可以直接输入绝对路径。大库首次扫描可能需要较长时间。');
    $('folder-switch').hidden = local;
    $('choose-path').hidden = !(local && typeof window.__TAURI__?.core?.invoke === 'function');
    dialogOpen($('library-dialog'));
    showLibraryMode(local ? 'path' : 'browse');
    if (!local) $('add-title').focus();
    if (!$('choose-path').hidden) choosePath();
  }
  async function choosePath() {
    const opening = libraryOpening;
    const button = $('choose-path');
    button.disabled = true;
    try {
      const path = await window.__TAURI__.core.invoke('choose_library');
      if (opening === libraryOpening && $('library-dialog').open && typeof path === 'string') $('library-path').value = path;
    } catch (error) { if (opening === libraryOpening && $('library-dialog').open) text('library-error', `目录选择器不可用，可输入路径。${error.message || ''}`); }
    finally { if (opening === libraryOpening) button.disabled = false; }
  }

  function favoriteNotice(value, retry = loadFavorites) {
    retryFavorite = retry;
    text('favorite-message', value);
    $('favorite-notice').hidden = !value;
  }
  async function loadFavorites() {
    const ticket = session;
    try {
      const data = await api('/api/favorites');
      if (ticket !== session) return;
      if (!Array.isArray(data?.ids)) throw new Error('服务没有返回有效的收藏列表。');
      state.favorites = new Set(data.ids.map(String));
      favoriteNotice('');
    } catch (error) {
      if (ticket !== session) return;
      state.favorites = null;
      state.onlySaved = false;
      favoriteNotice(`收藏读取失败。${message(error)}`);
    }
    renderLibraries();
    if (state.stage === 'results') displayResults(state.clip?.key);
    else { renderWorkspace(); renderSave(); }
  }
  function renderSave() {
    const key = state.clip?.key;
    const saved = state.favorites?.has(key) || false;
    $('save').disabled = !key || !state.favorites || state.saving.has(key);
    $('save').setAttribute('aria-pressed', String(saved));
    text('save-label', state.saving.has(key) ? '同步中' : saved ? '已收藏' : '收藏片段');
  }
  async function setFavorite(clip, saved) {
    if (!clip || !state.favorites || state.saving.has(clip.key)) return;
    const ticket = session;
    state.saving.add(clip.key);
    renderSave();
    try {
      await api('/api/favorites', { method: 'POST', body: { id: clip.id, saved } });
      if (ticket !== session) return;
      if (saved) state.favorites.add(clip.key); else state.favorites.delete(clip.key);
      favoriteNotice('');
      if (state.favoritesView && !saved) await showFavorites();
      else if (state.stage === 'results') displayResults(state.clip?.key);
    } catch (error) {
      if (ticket === session) favoriteNotice(`「${clip.title}」的收藏更改未保存。${message(error)}`, () => setFavorite(clip, saved));
    }
    finally { if (ticket === session) { state.saving.delete(clip.key); renderSave(); } }
  }

  function clipRecord(item, fallback = null) {
    if (item?.id == null || item.asset_id == null || item.library_id == null || item.revision == null ||
        ![item.play_start_ms, item.start_ms, item.end_ms, item.duration_ms].every(Number.isFinite) ||
        item.play_start_ms < 0 || item.start_ms < item.play_start_ms || item.end_ms <= item.start_ms || item.duration_ms < item.end_ms) throw new Error('服务返回的片段缺少原片版本或有效时间区间。');
    const key = String(item.id);
    const film = JSON.stringify([String(item.library_id), String(item.asset_id), String(item.revision)]);
    return { ...(fallback || {}), ...item, key, film };
  }
  function groupResults(results) {
    const groups = new Map(), clips = new Map();
    for (const item of results) {
      const clip = clipRecord(item);
      const key = clip.key;
      if (clips.has(key)) continue;
      const film = clip.film;
      clips.set(key, clip);
      if (!groups.has(film)) groups.set(film, { key: film, first: clip, hits: [] });
      groups.get(film).hits.push(clip);
    }
    for (const group of groups.values()) group.hits.sort((a, b) => a.start_ms - b.start_ms || a.end_ms - b.end_ms);
    state.groups = [...groups.values()];
    state.clips = clips;
  }
  function resultLibraryIds() {
    return state.libraries.map((lib) => String(lib.id)).filter((id) => !state.scope.size || state.scope.has(id)).sort();
  }
  async function requestBrowsePage(libraryIds, cursor, signal) {
    const data = await api('/api/browse', { method: 'POST', body: { library_ids: libraryIds, limit: 60, cursor }, signal });
    if (!Array.isArray(data?.results) || (data.next_cursor !== null &&
        (typeof data.next_cursor !== 'string' || !data.next_cursor || data.next_cursor === cursor || !data.results.length))) {
      throw new Error('服务没有返回有效的影片列表。');
    }
    const clips = data.results.map((item) => clipRecord(item));
    if (clips.some((clip) => !libraryIds.includes(String(clip.library_id)))) {
      throw new Error('服务返回了当前范围外的影片。');
    }
    return { clips, cursor: data.next_cursor };
  }
  async function reloadBrowseScope(controller) {
    applyView('results', false);
    writeHistory('replaceState', false);
    clearResults();
    state.stage = 'loading';
    renderWorkspace();
    await refreshLibraries();
    if (queryRequest === controller && !controller.signal.aborted) {
      if (state.libraries.length && state.caps) search('');
      else {
        state.stage = 'idle';
        renderWorkspace();
      }
    }
  }
  async function loadMoreFilms() {
    const page = browsePage;
    if (!page?.cursor || page.loading || state.locked || state.stage !== 'results' || state.query ||
        state.favoritesView || state.onlySaved) return;
    const controller = new AbortController();
    queryRequest = controller;
    const ticket = session;
    const active = () => browsePage === page && queryRequest === controller && !controller.signal.aborted && ticket === session;
    const button = $('browse-more');
    const cursor = page.cursor;
    let firstRow;
    page.loading = true;
    page.error = '';
    renderBrowseControls();
    try {
      const data = await requestBrowsePage(page.libraryIds, cursor, controller.signal);
      if (!active()) return;
      firstRow = appendBrowseFilms(data.clips, page);
      page.cursor = data.cursor;
    } catch (error) {
      if (!active()) return;
      if ([400, 403, 409].includes(error.status)) return reloadBrowseScope(controller);
      page.error = `加载影片失败。${message(error)}`;
    } finally {
      if (active()) {
        const moveFocus = document.activeElement === button;
        page.loading = false;
        renderWorkspace();
        if (moveFocus && !page.error) {
          if (firstRow) firstRow.focus();
          else if (!page.cursor) $('browse-note').focus({ preventScroll: true });
        }
      }
    }
  }
  async function search(query) {
    query = query.trim();
    if (state.locked || !state.caps || !state.libraries.length) return;
    rememberView();
    const previous = state.clip?.key;
    queryRequest?.abort();
    const controller = new AbortController();
    queryRequest = controller;
    const ticket = session;
    state.favoritesView = false;
    state.query = query;
    renderLibraries();
    state.stage = 'loading';
    state.problem = '';
    clearResults();
    renderWorkspace();
    const libraryIds = resultLibraryIds();
    try {
      if (query) {
        const data = await api('/api/search', { method: 'POST', body: { query, library_ids: libraryIds, limit: 60 }, signal: controller.signal });
        if (queryRequest !== controller || controller.signal.aborted || ticket !== session) return;
        if (!Array.isArray(data?.results)) throw new Error('服务没有返回有效的检索结果。');
        groupResults(data.results);
      } else {
        const { clips, cursor } = await requestBrowsePage(libraryIds, null, controller.signal);
        if (queryRequest !== controller || controller.signal.aborted || ticket !== session) return;
        browsePage = { libraryIds, cursor, assetIds: new Set(), loading: false, error: '' };
        addBrowseFilms(clips, browsePage);
      }
      state.stage = 'results';
      displayResults(previous, true);
    } catch (error) {
      if (queryRequest !== controller || controller.signal.aborted || ticket !== session) return;
      state.stage = 'error';
      state.problem = message(error);
      renderWorkspace();
    }
  }
  async function showFavorites() {
    if (state.locked || !state.caps || !state.favorites) return;
    rememberView();
    const previous = state.clip?.key;
    queryRequest?.abort();
    const controller = new AbortController();
    queryRequest = controller;
    const ticket = session;
    state.favoritesView = true;
    state.onlySaved = false;
    state.stage = 'loading';
    state.problem = '';
    clearResults();
    renderLibraries();
    renderWorkspace();
    try {
      const data = await api('/api/favorites/clips', { signal: controller.signal });
      if (queryRequest !== controller || controller.signal.aborted || ticket !== session) return;
      if (!Array.isArray(data?.results) || !Number.isSafeInteger(data?.unavailable) || data.unavailable < 0) {
        throw new Error('服务没有返回有效的收藏列表。');
      }
      state.unavailableFavorites = data.unavailable;
      groupResults(data.results);
      state.stage = 'results';
      displayResults(previous, true);
      if (narrow.matches) goPanel('results');
    } catch (error) {
      if (queryRequest !== controller || controller.signal.aborted || ticket !== session) return;
      state.stage = 'error';
      state.problem = message(error);
      renderWorkspace();
    }
  }
  function allowedHits(group) { return state.onlySaved ? group.hits.filter((clip) => state.favorites?.has(clip.key)) : group.hits; }
  function representative(group) {
    const remembered = state.clips.get(selectionByFilm.get(group.key));
    if (remembered && (!state.onlySaved || state.favorites?.has(remembered.key))) return remembered;
    return state.onlySaved ? allowedHits(group)[0] : group.first;
  }
  function filmMeta(clip) {
    return libraryName(clip.library_id);
  }
  function candidateRow(group) {
    const row = $('candidate-template').content.firstElementChild.cloneNode(true);
    row.dataset.film = group.key;
    return row;
  }
  function paintCandidate(row, group) {
    const rep = representative(group);
    row.dataset.clip = rep.key;
    row.setAttribute('aria-current', String(group.key === state.group?.key));
    row.querySelector('.candidate-title').textContent = rep.title;
    row.querySelector('.candidate-meta').textContent = `${filmMeta(rep)}　${allowedHits(group).length} 段${state.favoritesView ? '收藏' : '命中'}`;
    row.querySelector('.evidence').textContent = evidence(rep);
    row.title = `预览${rep.title}，${code(rep.start_ms)} 至 ${code(rep.end_ms)}`;
    paintRow(row, rep);
  }
  function addBrowseFilms(clips, page) {
    const groups = [];
    for (const clip of clips) {
      const id = String(clip.asset_id);
      if (page.assetIds.has(id) || state.clips.has(clip.key)) continue;
      page.assetIds.add(id);
      state.clips.set(clip.key, clip);
      groups.push({ key: clip.film, first: clip, hits: [clip] });
    }
    state.groups.push(...groups);
    return groups;
  }
  function appendBrowseFilms(clips, page) {
    const fragment = document.createDocumentFragment();
    for (const group of addBrowseFilms(clips, page)) {
      if (!allowedHits(group).length) continue;
      const row = candidateRow(group);
      paintCandidate(row, group);
      fragment.append(row);
    }
    const first = fragment.firstElementChild;
    $('result-list').append(fragment);
    if (first) watchRows();
    return first;
  }
  function displayResults(previous, restore = false) {
    const list = $('result-list');
    const activeFilm = document.activeElement?.closest('.candidate')?.dataset.film;
    currentView = viewKey();
    const memory = restore ? views.get(currentView) : null;
    const visible = state.groups.filter((group) => allowedHits(group).length);
    const desired = state.clips.get(memory?.id) || state.clips.get(previous);
    const desiredGroup = visible.find((group) => group.key === desired?.film);
    const group = desiredGroup || visible[0];
    const clip = group && (desiredGroup && (!state.onlySaved || state.favorites?.has(desired.key)) ? desired : representative(group));
    const fragment = document.createDocumentFragment();
    for (const item of visible) fragment.append(candidateRow(item));
    list.replaceChildren(fragment);
    if (clip) selectClip(clip);
    else {
      releaseVideo();
      pendingPlay = null;
      state.clip = state.group = null;
      $('hit-list').replaceChildren();
      renderInspector();
      if (state.focused || state.panel === 'preview') {
        applyView('results', false);
        writeHistory('replaceState', false);
      } else watchRows();
    }
    renderWorkspace();
    if (activeFilm) [...list.children].find((row) => row.dataset.film === activeFilm)?.focus({ preventScroll: true });
    if (restore) {
      $('results-scroll').scrollTop = memory?.resultsY || 0;
      $('inspect-scroll').scrollTop = memory?.inspectorY || 0;
    }
  }
  function selectClip(clip) {
    if (trimContext && (trimContext.clipKey !== clip.key || trimContext.groupKey !== clip.film)) closeTrimDialog();
    const changed = state.clip?.key !== clip.key;
    const filmChanged = state.group?.key !== clip.film;
    if (changed) { pendingPlay = null; releaseVideo(); }
    if (filmChanged && state.group) inspectorPosition.set(state.group.key, $('inspect-scroll').scrollTop);
    state.clip = clip;
    state.group = state.groups.find((group) => group.key === clip.film);
    selectionByFilm.set(clip.film, clip.key);
    const groups = new Map(state.groups.map((group) => [group.key, group]));
    for (const row of $('result-list').children) paintCandidate(row, groups.get(row.dataset.film));
    if (filmChanged || !$('hit-list').children.length) {
      const fragment = document.createDocumentFragment();
      for (const hit of state.group.hits) {
        const row = $('hit-template').content.firstElementChild.cloneNode(true);
        row.dataset.clip = hit.key;
        row.querySelector('.hit-time').textContent = `${code(hit.start_ms)} – ${code(hit.end_ms)}`;
        row.querySelector('.hit-evidence').textContent = evidence(hit);
        fragment.append(row);
      }
      $('hit-list').replaceChildren(fragment);
    }
    for (const row of $('hit-list').children) {
      row.setAttribute('aria-current', String(row.dataset.clip === clip.key));
      paintRow(row, state.clips.get(row.dataset.clip));
    }
    renderInspector();
    if (filmChanged) $('inspect-scroll').scrollTop = inspectorPosition.get(clip.film) || 0;
    watchRows();
  }
  function setTrimFieldError(input, value) {
    text(`${input.id}-error`, value);
    if (value) {
      input.setAttribute('aria-invalid', 'true');
      input.setAttribute('aria-describedby', `${input.id}-error trim-help`);
    } else {
      input.removeAttribute('aria-invalid');
      input.setAttribute('aria-describedby', 'trim-help');
    }
  }
  function clearTrimFeedback() {
    for (const input of [$('trim-start'), $('trim-end')]) setTrimFieldError(input, '');
    text('trim-error', '');
    $('trim-form').removeAttribute('aria-busy');
    $('trim-submit').disabled = false;
    text('trim-submit', '保存调整');
  }
  function resetTrimDialog() {
    const origin = trimOrigin;
    trimOrigin = null;
    trimController?.abort();
    trimController = null;
    trimRequest++;
    trimContext = null;
    trimSubmitting = false;
    $('trim-form').removeAttribute('aria-busy');
    $('trim-submit').disabled = false;
    text('trim-submit', '保存调整');
    if (origin?.isConnected) requestAnimationFrame(() => {
      if ($('trim-dialog').open || document.querySelector('dialog[open]')) return;
      if (!origin.disabled && origin.getClientRects().length) {
        origin.focus({ preventScroll: true });
        return;
      }
      const selected = [...document.querySelectorAll('#hit-list [data-clip][aria-current="true"], #result-list [data-clip][aria-current="true"]')]
        .find((node) => node.getClientRects().length);
      selected?.focus({ preventScroll: true });
    });
  }
  function closeTrimDialog() {
    const dialog = $('trim-dialog');
    if (dialog.open) dialog.close();
    else resetTrimDialog();
  }
  function openTrimDialog() {
    const clip = state.clip, group = state.group;
    if (!clip || !group || trimSubmitting || !Number.isFinite(clip.duration_ms)) return;
    player.video?.pause();
    trimOrigin = $('trim-open');
    trimController?.abort();
    trimController = null;
    trimRequest++;
    trimContext = { session, groupKey: group.key, clipKey: clip.key, clipId: clip.id, durationMs: clip.duration_ms };
    $('trim-start').value = inputCode(clip.start_ms);
    $('trim-end').value = inputCode(clip.end_ms);
    text('trim-film', clip.title);
    text('trim-source', `原片长度 ${code(clip.duration_ms)}　当前 ${code(clip.start_ms)} – ${code(clip.end_ms)}`);
    text('trim-status', '');
    clearTrimFeedback();
    dialogOpen($('trim-dialog'));
    requestAnimationFrame(() => {
      if (!$('trim-dialog').open) return;
      $('trim-start').focus();
      $('trim-start').select();
    });
  }
  function readTrimRange(context) {
    const startInput = $('trim-start'), endInput = $('trim-end');
    setTrimFieldError(startInput, '');
    setTrimFieldError(endInput, '');
    text('trim-error', '');
    const start = parseTimeInput(startInput.value), end = parseTimeInput(endInput.value);
    let startError = start.error || '', endError = end.error || '';
    if (startError) setTrimFieldError(startInput, startError);
    if (endError) setTrimFieldError(endInput, endError);
    if (startError || endError) {
      text('trim-error', '请检查标出的时间格式。');
      (startError ? startInput : endInput).focus();
      (startError ? startInput : endInput).select();
      return null;
    }
    const duration = context.durationMs;
    if (start.ms >= duration) startError = `入点必须早于原片结尾 ${code(duration)}。`;
    if (end.ms > duration) endError = `出点不能晚于原片结尾 ${code(duration)}。`;
    if (!startError && !endError && end.ms - start.ms < 1) endError = '出点必须比入点晚至少 1 毫秒。';
    if (startError) setTrimFieldError(startInput, startError);
    if (endError) setTrimFieldError(endInput, endError);
    if (startError || endError) {
      text('trim-error', '请检查标出的时间范围。');
      (startError ? startInput : endInput).focus();
      (startError ? startInput : endInput).select();
      return null;
    }
    if (end.ms - start.ms > 120000) {
      text('trim-error', `片段时长为 ${code(end.ms - start.ms)}，超过 120 秒上限。请缩短区间。`);
      startInput.focus();
      startInput.select();
      return null;
    }
    return { start_ms: start.ms, end_ms: end.ms };
  }
  function addManualClip(clip, groupKey) {
    const group = state.groups.find((item) => item.key === groupKey);
    if (!group) throw new Error('当前分组已变化，未加入调整片段。');
    state.clips.set(clip.key, clip);
    const existing = group.hits.findIndex((hit) => hit.key === clip.key);
    if (existing >= 0) group.hits[existing] = clip;
    else group.hits.push(clip);
    group.hits.sort((a, b) => a.start_ms - b.start_ms || a.end_ms - b.end_ms);
    preparation?.records.delete(clip.key);
    selectionByFilm.set(groupKey, clip.key);
  }
  function trimFailure(error) {
    const detail = error?.message || '';
    if (detail.startsWith('连接服务失败') || detail.startsWith('服务请求失败（HTTP ')) return detail;
    if (['当前账号没有访问权限。', '服务找不到这项资源。', '资源状态已改变，请刷新后重试。', '服务繁忙，请稍后重试。'].includes(detail)) return detail;
    return '请检查入出点是否有效，或稍后重试。';
  }
  async function submitTrim(event) {
    event.preventDefault();
    if (trimSubmitting) return;
    const context = trimContext;
    if (!context || context.session !== session || state.clip?.key !== context.clipKey || state.group?.key !== context.groupKey) {
      text('trim-error', '当前片段或分组已变化，请关闭后重新打开调整。');
      $('trim-error').focus();
      return;
    }
    const range = readTrimRange(context);
    if (!range) return;
    const form = $('trim-form'), button = $('trim-submit');
    trimSubmitting = true;
    const request = ++trimRequest;
    const controller = new AbortController();
    trimController = controller;
    form.setAttribute('aria-busy', 'true');
    button.disabled = true;
    text('trim-submit', '正在保存…');
    text('trim-error', '');
    try {
      const data = await api(`/api/clips/${encodeURIComponent(context.clipId)}/trim`, { method: 'POST', body: range, signal: controller.signal });
      if (request !== trimRequest || context.session !== session) return;
      if (trimContext !== context || state.clip?.key !== context.clipKey || state.group?.key !== context.groupKey) {
        text('trim-error', '当前片段或分组已变化，新片段未加入列表。');
        return;
      }
      const base = state.clips.get(context.clipKey);
      if (!base) throw new Error('当前片段已不在结果中。');
      const manual = clipRecord(data?.clip, base);
      if (manual.kind !== 'manual') throw new Error('服务没有返回人工调整片段。');
      if (manual.film !== context.groupKey || manual.duration_ms !== base.duration_ms) throw new Error('服务返回的片段不属于当前原片。');
      if (manual.start_ms !== range.start_ms || manual.end_ms !== range.end_ms) throw new Error('服务返回的入出点与提交值不一致。');
      pendingPlay = null;
      releaseVideo();
      addManualClip(manual, context.groupKey);
      $('trim-dialog').close();
      $('hit-list').replaceChildren();
      displayResults(manual.key, false);
      if (state.clip?.key !== manual.key) selectClip(manual);
      text('trim-status', `已加入手动调整片段，${code(manual.start_ms)} 至 ${code(manual.end_ms)}，当前已选中。可按播放键试听。`);
    } catch (error) {
      if (error.name === 'AbortError' || request !== trimRequest || context.session !== session) return;
      text('trim-error', `调整未保存。${trimFailure(error)}`);
      $('trim-error').focus();
    } finally {
      if (request === trimRequest) {
        trimSubmitting = false;
        trimController = null;
        form.removeAttribute('aria-busy');
        button.disabled = false;
        text('trim-submit', '保存调整');
      }
    }
  }
  function renderInspector() {
    const clip = state.clip;
    $('clip-detail').hidden = !clip;
    $('focus-open').disabled = !clip;
    $('trim-open').disabled = !clip;
    document.querySelector('[data-view="preview"]').disabled = !clip;
    if (clip) {
      text('film-title', clip.title);
      text('film-source', `${filmMeta(clip)}　原片 ${code(clip.duration_ms)}`);
      $('film-source').removeAttribute('title');
      $('trim-open').setAttribute('aria-label', `调整「${clip.title}」的原片入出点`);
      text('hit-count', `${state.group.hits.length} 段`);
      text('focus-title', clip.title);
    } else {
      for (const id of ['focus-title', 'film-title', 'film-source', 'hit-count', 'clock', 'clock-end', 'play-state']) text(id, '');
      $('film-source').removeAttribute('title');
      $('trim-open').setAttribute('aria-label', '调整当前结果的原片入出点');
    }
    renderSave();
    renderPlayer();
  }
  function showEmpty(title, detail, glyph, action, label) {
    $('results-empty').hidden = false;
    text('empty-title', title);
    text('empty-detail', detail);
    symbol('empty-icon', glyph);
    emptyAction = action;
    $('empty-action').hidden = !action;
    text('empty-action', label || '');
  }
  function showLibraryProgress(scope) {
    if (scope.some(working)) {
      showEmpty('片库正在扫描', '大库首次扫描可能需要较长时间。可关闭页面，扫描会在服务上继续。片库可检索后，这里会自动更新。', 'folders', showLibraries, '查看片库状态');
    } else if (scope.some((lib) => ['error', 'failed', 'offline', 'missing'].includes(lib.status))) {
      const canScan = state.caps.can_scan ?? state.caps.can_manage;
      showEmpty('片库扫描未完成', canScan ? '请在片库中确认目录挂载和读取权限，然后重新扫描。' : '请联系片库管理员检查扫描状态和目录。', 'info', showLibraries, '查看片库状态');
    } else if (scope.some((lib) => lib.status === 'new')) {
      showEmpty('片库等待扫描', '先扫描片库，完成索引后即可检索。', 'folders', showLibraries, '查看片库状态');
    } else return false;
    return true;
  }
  function openConnection() {
    if (state.caps?.mode !== 'team') return;
    const endpoint = new URL(state.caps.team_url || location.origin);
    const host = endpoint.hostname;
    const isLoopback = host === 'localhost' || host === '[::1]' || /^127(?:\.\d+){3}$/.test(host);
    const isPrivate = /^(10\.|172\.(1[6-9]|2\d|3[01])\.|192\.168\.|169\.254\.)/.test(host) && /^\d+(\.\d+){3}$/.test(host)
      || /^\[(f[cd]|fe[89ab])/.test(host);
    const wildcard = host === '0.0.0.0' || host === '[::]';
    const cliSupported = !wildcard && /^[a-z0-9.:[\]-]+$/i.test(host) && (endpoint.protocol === 'https:' || isLoopback || isPrivate);
    $('connection-url').value = endpoint.origin;
    text('connection-hint', wildcard ? '请管理员将对外地址配置为同事可访问的 IP 或 HTTPS 域名。'
      : isLoopback ? '此地址仅在服务器本机可用。团队成员需要服务器的局域网地址或 HTTPS 入口。'
      : !cliSupported ? '浏览器可使用此网址。连接 CLI 时请向管理员获取受信的 HTTPS 地址或私网 IP 入口。'
      : '同事可以在浏览器打开此网址，或将它填入 CueBack Team 启动器。');
    $('connection-cli').hidden = !cliSupported;
    $('connection-command').value = cliSupported ? `cueback login --url '${endpoint.origin}'${endpoint.protocol === 'http:' && !isLoopback ? ' --allow-insecure-lan' : ''}` : '';
    const modelStatus = state.caps.query_model_mode === 'separate' ? '服务已加载语义模型。查询与建库使用独立的模型实例。'
      : state.caps.model_enabled ? '服务已加载语义模型。' : '当前提供片名和字幕检索，管理员可在服务器配置语义模型。';
    text('connection-state', modelStatus);
    dialogOpen($('connection-dialog'));
  }
  function renderBrowseControls() {
    const page = browsePage;
    const visible = state.stage === 'results' && !state.onlySaved && !!page && !!state.groups.length;
    const busy = visible && page.loading;
    $('result-list').setAttribute('aria-busy', String(state.stage === 'loading' || busy));
    $('browse-controls').hidden = !visible;
    const button = $('browse-more');
    button.hidden = !visible || !page.cursor;
    button.setAttribute('aria-disabled', String(busy));
    text('browse-more', busy ? '正在加载影片…' : page?.error ? '重试加载更多影片' : '加载更多影片');
    $('browse-note').dataset.tone = page?.error ? 'error' : '';
    text('browse-note', !visible ? '' : page.error || (busy ? '正在加载下一页。' : page.cursor ? '' : '已显示全部可用影片'));
  }
  function renderWorkspace() {
    const caps = state.caps;
    $('connection-open').hidden = caps?.mode !== 'team';
    const scope = state.libraries.filter((lib) => !state.scope.size || state.scope.has(String(lib.id)));
    text('results-heading', state.favoritesView ? '我的收藏' : '候选影片');
    text('service', state.locked ? '等待团队登录' : caps ? (caps.mode === 'personal' ? '个人工作区' : '团队工作区') : state.stage === 'offline' ? '服务不可用' : '连接服务中');
    $('service').dataset.state = caps ? 'online' : state.stage === 'offline' ? 'error' : '';
    $('query').placeholder = caps && !caps.model_enabled ? '输入台词或片名' : '输入台词、片名或场景描述';
    $('search-button').disabled = !caps || !state.libraries.length;
    $('favorite-filter').disabled = !state.favorites || state.stage !== 'results' || state.favoritesView;
    $('favorite-filter').hidden = state.favoritesView;
    $('favorite-filter').setAttribute('aria-pressed', String(state.onlySaved));
    renderBrowseControls();
    text('result-count', '');
    if (state.locked) showEmpty('登录后访问片库', '使用团队用户名和密码登录。', 'library', () => showLogin(), '登录团队服务');
    else if (state.stage === 'offline') showEmpty('无法连接服务', state.problem, 'info', connect, '重新连接');
    else if (state.stage === 'boot') showEmpty(caps ? '正在读取片库' : '正在连接服务', '', 'folders');
    else if (state.libraryError && !state.librariesLoaded) showEmpty('片库读取失败', state.libraryError, 'info', loadLibraries, '重试');
    else if (!state.libraries.length && caps?.can_manage) showEmpty('添加第一个片库', caps.mode === 'team' ? '选择服务允许的文件夹。添加后会自动扫描，完成索引后即可检索。' : '添加存放视频的文件夹，完成扫描后即可检索。', 'folders', openLibrary, '添加片库');
    else if (!state.libraries.length) showEmpty('当前账号还没有可访问的片库', '请联系片库管理员，为你的账号开放需要使用的片库。', 'folders', openAccess, '查看片库权限');
    else if (state.stage === 'loading') showEmpty(state.favoritesView ? '正在读取收藏' : state.query ? '正在查找片段' : '正在读取影片', state.favoritesView ? '' : state.query, 'search');
    else if (state.stage === 'error') showEmpty(state.favoritesView ? '收藏读取失败' : state.query ? '检索失败' : '影片读取失败', state.problem, 'info', state.favoritesView ? showFavorites : () => search(state.query), '重试');
    else if (state.stage !== 'results') showEmpty('开始检索片段', '在上方输入线索，候选将按原片归组。', 'film');
    else {
      const visible = state.groups.filter((group) => allowedHits(group).length);
      const count = visible.reduce((total, group) => total + allowedHits(group).length, 0);
      text('result-count', state.favoritesView ? `${visible.length} 部影片，${count} 段收藏${state.unavailableFavorites ? `，${state.unavailableFavorites} 段暂不可用` : ''}` : state.query ? `${visible.length} 部影片，${count} 段命中` : `${browsePage?.cursor && !state.onlySaved ? '已加载 ' : ''}${visible.length} 部影片`);
      if (!state.groups.length && state.favoritesView) showEmpty('还没有可播放的收藏', state.unavailableFavorites ? `${state.unavailableFavorites} 段收藏的原片或版本暂不可用。` : '在片段预览中点击「收藏片段」，下次可从这里打开。', 'bookmark');
      else if (!state.groups.length) {
        if (!showLibraryProgress(scope)) {
          if (!state.query) showEmpty('片库还没有可检索的影片', (caps.can_scan ?? caps.can_manage) ? '将视频放入片库目录后，从片库重新扫描。' : '片库扫描完成后仍无影片，请联系管理员。', 'film', showLibraries, '查看片库状态');
          else showEmpty('未找到匹配片段', '试试更短的台词、片名，或调整片库范围。', 'search', () => { $('query').focus(); $('query').select(); }, '修改查询');
        }
      }
      else if (!visible.length) showEmpty('本次结果中没有收藏', '可在片段预览中收藏命中区间。', 'bookmark', toggleFilter, '查看全部结果');
      else $('results-empty').hidden = true;
    }
  }
  function toggleFilter() {
    if (!state.favorites || state.stage !== 'results') return;
    if (browsePage?.loading) {
      queryRequest.abort();
      browsePage.loading = false;
    }
    rememberView();
    state.onlySaved = !state.onlySaved;
    displayResults(state.clip?.key, true);
  }

  // Preparation occupies bounded slots. A poll never holds a slot between requests.
  function resetPreparation() {
    if (preparation) {
      clearTimeout(preparation.timer);
      preparation.observer?.disconnect();
      preparation.controller.abort();
    }
    preparation = { records: new Map(), visible: new Set(), active: 0, timer: 0, observer: null, controller: new AbortController() };
  }
  function watchRows() {
    const batch = preparation;
    batch.observer?.disconnect();
    batch.visible.clear();
    const rows = document.querySelectorAll('#result-list [data-clip], #hit-list [data-clip]');
    if (window.IntersectionObserver) {
      batch.observer = new IntersectionObserver((entries, observer) => {
        if (batch !== preparation || observer !== batch.observer) return;
        for (const entry of entries) {
          if (entry.isIntersecting) batch.visible.add(entry.target);
          else batch.visible.delete(entry.target);
        }
        pumpPreparation(batch);
      });
      for (const row of rows) batch.observer.observe(row);
    } else {
      for (const row of rows) {
        const box = row.getBoundingClientRect();
        if (box.height > 0 && box.bottom > 0 && box.top < innerHeight) batch.visible.add(row);
      }
    }
    pumpPreparation(batch);
  }
  function pumpPreparation(batch) {
    if (batch !== preparation || document.hidden || state.locked) return;
    clearTimeout(batch.timer);
    const keys = new Set([state.clip?.key, ...Array.from(batch.visible, (row) => row.dataset.clip)]);
    const now = Date.now();
    let next = Infinity;
    for (const key of keys) {
      if (!key || !state.clips.has(key)) continue;
      const rec = batch.records.get(key) || { state: 'idle', pending: false, due: 0, attempts: 0, error: '' };
      if (rec.pending || rec.state === 'ready' || rec.state === 'error') continue;
      if (rec.due > now) { next = Math.min(next, rec.due); continue; }
      if (batch.active >= 3) break;
      batch.records.set(key, rec);
      prepare(batch, key, rec);
    }
    if (Number.isFinite(next)) batch.timer = setTimeout(() => pumpPreparation(batch), Math.max(20, next - Date.now()));
  }
  async function prepare(batch, key, rec) {
    rec.state = 'preparing';
    rec.pending = true;
    batch.active++;
    updatePreparedRows(key);
    try {
      const data = await api(`/api/clips/${encodeURIComponent(key)}/prepare`, { method: 'POST', signal: batch.controller.signal });
      if (batch !== preparation) return;
      if (!['ready', 'preparing', 'error'].includes(data?.state)) throw new Error('服务没有返回有效的准备状态。');
      rec.state = data.state;
      rec.error = typeof data.error === 'string' && data.error ? data.error : '片段准备失败。';
      if (rec.state === 'preparing') rec.due = Date.now() + Math.min(4000, 650 * 2 ** Math.min(rec.attempts++, 3));
      if (rec.state === 'ready' && !sourceUrl(state.clips.get(key)?.preview_url)) throw new Error('服务未提供此版本的预览地址。');
    } catch (error) {
      if (batch !== preparation) return;
      rec.state = 'error'; rec.error = message(error);
    } finally {
      rec.pending = false;
      batch.active--;
      if (batch === preparation) {
        updatePreparedRows(key);
        if (pendingPlay === key && rec.state !== 'preparing') {
          pendingPlay = null;
          if (rec.state === 'ready' && state.clip?.key === key) startMedia('clip');
        }
        pumpPreparation(batch);
      }
    }
  }
  function poster(img, raw, eligible) {
    const url = eligible ? sourceUrl(raw) : '';
    if (img.dataset.url === url) return;
    img.dataset.url = url;
    // Lazy images need a layout box before the browser schedules their request.
    img.hidden = !url;
    if (url) img.src = url;
    else img.removeAttribute('src');
  }
  function paintRow(row, clip) {
    const rec = preparation.records.get(clip.key);
    const status = rec?.state || 'idle';
    row.dataset.state = status;
    poster(row.querySelector('img'), clip.poster_url, status === 'ready');
    const hint = { preparing: '准备中', error: '准备失败，可在预览中重试', idle: '等待准备', ready: '' }[status];
    if (row.classList.contains('candidate')) {
      row.querySelector('.candidate-state').textContent = hint || `${code(clip.start_ms)} – ${code(clip.end_ms)}`;
    } else {
      const meta = [kinds[clip.kind] || clip.kind, `起播 ${code(clip.play_start_ms)}`, state.favorites?.has(clip.key) ? '已收藏' : '', hint];
      row.querySelector('.hit-meta').textContent = meta.filter(Boolean).join('　');
    }
  }
  function updatePreparedRows(key) {
    for (const row of document.querySelectorAll('#result-list [data-clip], #hit-list [data-clip]')) {
      if (row.dataset.clip === key) paintRow(row, state.clips.get(key));
    }
    if (state.clip?.key === key) renderPlayer();
  }
  document.addEventListener('load', (event) => {
    const img = event.target;
    if (img instanceof HTMLImageElement && img.dataset.url && img.currentSrc === img.dataset.url && img.naturalWidth) {
      img.hidden = false;
      if (img === $('screen-poster')) renderPlayer();
    }
  }, true);
  document.addEventListener('error', (event) => {
    const img = event.target;
    if (img instanceof HTMLImageElement && img.dataset.url) img.hidden = true;
  }, true);

  function releaseVideo() {
    const old = player.video;
    player.video = null;
    player.mode = 'clip'; player.phase = 'idle'; player.error = '';
    if (!old) return;
    old.pause();
    old.removeAttribute('src');
    old.load();
    old.remove();
  }
  function absoluteTime() {
    const clip = state.clip;
    const start = player.mode === 'continue' ? clip.end_ms : clip.play_start_ms;
    const end = player.mode === 'continue' ? clip.duration_ms : clip.end_ms;
    const length = (end - start) / 1000;
    const position = player.phase === 'ended' ? length : Math.min(length, Math.max(0, player.video?.currentTime || 0));
    return { start, end, length, position };
  }
  function renderClock() {
    if (!state.clip) return;
    const { start, end, length, position } = absoluteTime();
    const stamp = code(start + position * 1000);
    text('clock', stamp); text('clock-end', code(end));
    const seek = $('seek');
    seek.max = String(length);
    seek.value = String(position);
    seek.style.setProperty('--progress', `${length ? position / length * 100 : 0}%`);
    seek.setAttribute('aria-valuetext', `原片 ${stamp}`);
    seek.disabled = !player.video || player.video.readyState < 1 || player.phase === 'error';
  }
  function renderPlayer() {
    const clip = state.clip;
    const rec = clip && preparation?.records.get(clip.key);
    const ready = rec?.state === 'ready';
    const video = player.video, phase = player.phase, continued = player.mode === 'continue';
    const playing = video && !video.paused && !video.ended;
    const showingVideo = video && video.readyState >= 2 && phase !== 'error';
    const img = $('screen-poster');
    poster(img, clip?.poster_url, ready && !continued);
    img.hidden = !img.dataset.url || !img.complete || !img.naturalWidth || Boolean(showingVideo);
    const canToggle = Boolean(ready && phase !== 'error');
    $('play-toggle').disabled = !canToggle;
    $('screen-toggle').hidden = !canToggle || phase === 'ended';
    $('screen-toggle').classList.toggle('quiet', Boolean(playing));
    $('screen-empty').hidden = Boolean(showingVideo || !img.hidden || canToggle);
    text('screen-empty-label', !clip ? '等待选择片段' : phase === 'error' ? '媒体暂不可用' : rec?.state === 'error' ? '片段准备失败' : '正在准备片段');
    const glyph = playing ? 'pause' : phase === 'ended' ? 'repeat' : 'play';
    symbol('screen-icon', glyph); symbol('play-icon', glyph);
    const action = playing ? '暂停' : phase === 'ended' ? '重播片段' : continued ? '播放原片' : '播放片段';
    $('screen-toggle').setAttribute('aria-label', action);
    $('play-toggle').setAttribute('aria-label', action);
    $('play-toggle').title = action;
    $('transport').hidden = !clip;
    $('media-retry').hidden = !(rec?.state === 'error' || phase === 'error');
    $('mute-toggle').setAttribute('aria-pressed', String(player.muted));
    $('mute-toggle').setAttribute('aria-label', player.muted ? '开启声音' : '静音');
    $('mute-toggle').title = player.muted ? '开启声音' : '静音';
    symbol('sound-icon', player.muted ? 'mute' : 'sound');
    $('end-actions').hidden = phase !== 'ended' && !continued;
    $('continue').hidden = continued || !clip || clip.end_ms >= clip.duration_ms || !sourceUrl(clip.continue_url);
    if (!clip) return;
    let status;
    if (rec?.state === 'error') status = rec.error;
    else if (!ready) status = '正在准备片段…';
    else if (phase === 'error' || phase === 'blocked') status = player.error;
    else if (phase === 'ended') {
      status = continued || clip.end_ms >= clip.duration_ms ? '已到原片片尾' : `已停在出点 ${code(clip.end_ms)}${sourceUrl(clip.continue_url) ? '' : '，此版本暂无续看地址'}`;
    } else if (phase === 'loading' || phase === 'waiting') status = continued ? '正在载入同版本原片…' : '正在载入片段…';
    else if (phase === 'paused') status = continued ? '原片已暂停' : '片段已暂停';
    else if (phase === 'playing') status = continued ? `续看原片　从 ${code(clip.end_ms)} 起` : `播放片段　出点 ${code(clip.end_ms)}`;
    else status = `起播 ${code(clip.play_start_ms)}　命中 ${code(clip.start_ms)}`;
    text('play-state', status);
    $('play-state').dataset.tone = rec?.state === 'error' || phase === 'error' ? 'error' : '';
    renderClock();
  }
  async function diagnoseVideo(video, url) {
    // Media elements hide HTTP status. Probe the failed resource without consuming its body.
    const ticket = session;
    try {
      const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', headers: { Range: 'bytes=0-0' } });
      if (response.body) await response.body.cancel();
      if (ticket !== session || player.video !== video) return;
      if (response.status === 401) lockSession();
      else if (!response.ok) { player.error = `媒体读取失败（HTTP ${response.status}）。`; renderPlayer(); }
    } catch { /* The player already exposes the network or decode error. */ }
  }
  function createVideo(clip, mode, url) {
    releaseVideo();
    const video = document.createElement('video');
    player.video = video;
    player.mode = mode;
    player.phase = 'loading';
    video.preload = 'metadata'; video.playsInline = true; video.muted = player.muted; video.loop = false;
    video.setAttribute('aria-label', `${clip.title}，${mode === 'continue' ? '原片续看' : '命中片段'}`);
    const listen = (name, callback) => video.addEventListener(name, () => { if (video === player.video) callback(); });
    for (const name of ['loadedmetadata', 'loadeddata', 'seeked', 'canplay']) listen(name, renderPlayer);
    listen('timeupdate', renderClock);
    listen('playing', () => { player.phase = 'playing'; renderPlayer(); });
    listen('waiting', () => { if (!video.paused) player.phase = 'waiting'; renderPlayer(); });
    listen('pause', () => { if (!video.ended && player.phase !== 'error') player.phase = 'paused'; renderPlayer(); });
    // The limited media ends exactly at the source out point. Keep its decoded last frame attached.
    listen('ended', () => { player.phase = 'ended'; renderPlayer(); });
    listen('error', () => {
      player.phase = 'error'; player.error = '媒体无法播放，请检查源文件或解码支持，再重试。';
      renderPlayer(); diagnoseVideo(video, url);
    });
    $('media-slot').append(video);
    video.src = url;
    return video;
  }
  async function startMedia(mode, restart = false) {
    const clip = state.clip;
    if (!clip || preparation.records.get(clip.key)?.state !== 'ready') return;
    const url = sourceUrl(mode === 'continue' ? clip.continue_url : clip.preview_url);
    if (!url || (mode === 'continue' && clip.end_ms >= clip.duration_ms)) return;
    const video = !player.video || player.mode !== mode || player.phase === 'error' ? createVideo(clip, mode, url) : player.video;
    if (restart || video.ended) video.currentTime = 0;
    player.phase = 'loading'; renderPlayer();
    try { await video.play(); }
    catch (error) {
      if (video !== player.video || error.name === 'AbortError') return;
      if (error.name === 'NotAllowedError') { player.phase = 'blocked'; player.error = '媒体已就绪，点击播放以开始。'; }
      else { player.phase = 'error'; player.error = '无法开始播放，请重试或检查此版本的媒体。'; }
      renderPlayer();
    }
  }
  function requestClipPlay() {
    if (!state.clip) return;
    const key = state.clip.key;
    const status = preparation.records.get(key)?.state;
    if (status === 'ready') startMedia('clip', true);
    else if (status !== 'error') { pendingPlay = key; pumpPreparation(preparation); }
  }
  function togglePlay() {
    if (player.video && !player.video.paused && !player.video.ended) player.video.pause();
    else if (player.phase === 'ended') startMedia('clip', true);
    else startMedia(player.mode);
  }
  function retryMedia() {
    if (!state.clip) return;
    if (preparation.records.get(state.clip.key)?.state === 'error') {
      preparation.records.delete(state.clip.key);
      pendingPlay = state.clip.key;
      pumpPreparation(preparation);
    } else startMedia(player.mode, true);
  }

  function writeHistory(method, canGoBack) {
    try { history[method]({ ...history.state, cueback: { panel: state.panel, focused: state.focused, canGoBack } }, ''); } catch { /* Some embedded documents have no session history. */ }
  }
  function applyView(panel, focused) {
    const leavingFocus = state.focused && !focused;
    const leavingPreview = state.panel === 'preview' && panel !== 'preview' && narrow.matches;
    if (leavingFocus || leavingPreview) { pendingPlay = null; player.video?.pause(); }
    state.panel = panel; state.focused = focused;
    document.body.dataset.panel = panel;
    document.body.dataset.focus = String(focused);
    for (const button of document.querySelectorAll('[data-view]')) {
      if (button.dataset.view === panel) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    }
    if (leavingFocus && focusScroll) {
      $('results-scroll').scrollTop = focusScroll.results;
      $('inspect-scroll').scrollTop = focusScroll.inspector;
    }
    if (leavingPreview && panel === 'results') $('results-scroll').scrollTop = previewResultsY;
    if (focused) ($('play-toggle').disabled ? $('viewer') : $('play-toggle')).focus({ preventScroll: true });
    else if (leavingPreview && previewOrigin?.isConnected) previewOrigin.focus({ preventScroll: true });
    else if (leavingFocus && focusOrigin?.isConnected) focusOrigin.focus({ preventScroll: true });
    if (preparation) watchRows();
  }
  function goPanel(panel) {
    if (state.panel === panel && !state.focused) return;
    if (panel === 'preview' && !state.clip) return;
    if (panel === 'preview') {
      previewOrigin = document.activeElement;
      if (state.panel === 'results') previewResultsY = $('results-scroll').scrollTop;
    }
    const push = panel === 'preview';
    applyView(panel, false);
    writeHistory(push ? 'pushState' : 'replaceState', push);
    if (panel === 'preview') $('focus-open').focus({ preventScroll: true });
  }
  function enterFocus() {
    if (!state.clip || state.focused) return;
    focusOrigin = document.activeElement;
    focusScroll = { results: $('results-scroll').scrollTop, inspector: $('inspect-scroll').scrollTop };
    const fromMobilePreview = narrow.matches && state.panel === 'preview' && history.state?.cueback?.canGoBack;
    applyView(state.panel, true);
    writeHistory(fromMobilePreview ? 'replaceState' : 'pushState', true);
    if (player.phase === 'idle') requestClipPlay();
    else if (player.video?.paused && player.phase !== 'ended' && player.phase !== 'error') startMedia(player.mode);
  }
  function leavePlayer() {
    const view = history.state?.cueback;
    if (view?.canGoBack && (view.focused || state.panel === 'preview')) history.back();
    else {
      applyView(state.focused ? state.panel : 'results', false);
      writeHistory('replaceState', false);
    }
  }
  addEventListener('popstate', (event) => {
    const view = event.state?.cueback;
    const panel = view?.panel === 'preview' && !state.clip ? 'results' : view?.panel || 'results';
    applyView(panel, Boolean(view?.focused && state.clip));
  });
  function openRow(row) {
    const clip = state.clips.get(row.dataset.clip);
    if (!clip) return;
    selectClip(clip);
    if (narrow.matches && row.classList.contains('candidate')) goPanel('preview');
    requestClipPlay();
  }
  for (const id of ['result-list', 'hit-list']) {
    $(id).addEventListener('click', (event) => { const row = event.target.closest('button[data-clip]'); if (row) openRow(row); });
    $(id).addEventListener('keydown', (event) => {
      const row = event.target.closest('button[data-clip]');
      if (!row) return;
      if (event.key === ' ' && row.dataset.clip === state.clip?.key && player.video) {
        event.preventDefault();
        if (!event.repeat) togglePlay();
        return;
      }
      if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
      const rows = [...$(id).children], position = rows.indexOf(row);
      const index = { ArrowDown: Math.min(rows.length - 1, position + 1), ArrowUp: Math.max(0, position - 1), Home: 0, End: rows.length - 1 }[event.key];
      event.preventDefault();
      rows[index].focus(); selectClip(state.clips.get(rows[index].dataset.clip));
    });
  }
  $('search-form').addEventListener('submit', (event) => {
    event.preventDefault();
    search($('query').value);
  });
  $('library-list').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-lib]');
    if (button?.classList.contains('member-access')) openMembers(button.dataset.lib);
    else if (button?.classList.contains('scan')) scanLibrary(button.dataset.lib);
    else if (button) changeScope(button.dataset.lib);
  });
  $('all-libraries').addEventListener('click', () => changeScope(null));
  $('all-favorites').addEventListener('click', showFavorites);
  $('refresh-libraries').addEventListener('click', refreshLibraries);
  $('members-list').addEventListener('change', updateMemberSave);
  $('members-reload').addEventListener('click', () => requestMembers(memberEditor));
  $('members-form').addEventListener('submit', (event) => { event.preventDefault(); requestMembers(memberEditor, true); });
  $('members-dialog').addEventListener('cancel', (event) => { event.preventDefault(); closeMembers(); });
  $('members-dialog').addEventListener('close', () => { if (!$('members-dialog').open) closeMembers(); });
  $('empty-action').addEventListener('click', () => emptyAction?.());
  $('browse-more').addEventListener('click', loadMoreFilms);
  $('favorite-filter').addEventListener('click', toggleFilter);
  $('favorite-retry').addEventListener('click', () => retryFavorite?.());
  $('save').addEventListener('click', () => setFavorite(state.clip, !state.favorites?.has(state.clip?.key)));
  $('trim-open').addEventListener('click', openTrimDialog);
  $('trim-form').addEventListener('submit', submitTrim);
  $('trim-dialog').addEventListener('close', () => { if (!$('trim-dialog').open) resetTrimDialog(); });
  for (const id of ['trim-start', 'trim-end']) {
    $(id).addEventListener('input', () => {
      if (trimSubmitting) return;
      setTrimFieldError($(id), '');
      text('trim-error', '');
    });
  }
  $('add-library').addEventListener('click', openLibrary);
  $('connection-open').addEventListener('click', openConnection);
  for (const id of ['connection-url', 'connection-command']) $(id).addEventListener('focus', () => $(id).select());
  $('library-access').addEventListener('click', openAccess);
  $('switch-account').addEventListener('click', () => {
    $('access-dialog').close();
    showLogin(true);
  });
  $('choose-path').addEventListener('click', choosePath);
  $('library-dialog').addEventListener('close', () => { if (!$('library-dialog').open) resetFolderBrowser(); });
  $('browse-mode').addEventListener('click', () => showLibraryMode('browse'));
  $('path-mode').addEventListener('click', () => showLibraryMode('path'));
  $('folder-list').addEventListener('click', (event) => {
    const index = event.target.closest('[data-folder]')?.dataset.folder;
    const folder = folderPage?.folders[index];
    if (folder && !folderRequest) enterFolder(folder);
  });
  $('folder-back').addEventListener('click', backFolder);
  $('folder-roots').addEventListener('click', () => browseFolders({}, { focus: true }));
  $('folder-more').addEventListener('click', () => {
    const offset = folderPage.next_offset;
    browseFolders({ offset }, { offsets: [...rootOffsets, offset], focus: true });
  });
  $('open-folder-name').addEventListener('click', lookupFolder);
  $('folder-name').addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); lookupFolder(); }
  });
  $('library-path').addEventListener('input', () => {
    $('library-path').removeAttribute('aria-invalid');
    text('library-error', '');
  });
  $('library-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = $('library-submit');
    if (button.disabled || !state.caps?.can_manage) return;
    const folder = folderMode === 'browse' ? folderPage?.current : null;
    const input = $('library-path');
    if (!folder && !input.value.trim()) {
      input.setAttribute('aria-invalid', 'true');
      text('library-error', '请输入文件夹的绝对路径。');
      input.focus();
      return;
    }
    const ticket = session, opening = libraryOpening;
    button.disabled = true;
    $('library-fields').disabled = true;
    text('library-submit', '正在添加…');
    text('library-error', '');
    try {
      const data = await api('/api/libraries', { method: 'POST', body: folder ? { folder } : { path: input.value } });
      if (ticket !== session) return;
      if (data?.library?.id == null) throw new Error('服务没有返回已添加的片库。');
      if (opening === libraryOpening) $('library-dialog').close();
      await loadLibraries();
    } catch (error) {
      if (ticket !== session || opening !== libraryOpening) return;
      text('library-error', message(error));
      if (!folder) { input.setAttribute('aria-invalid', 'true'); input.focus(); }
    } finally {
      if (opening === libraryOpening) {
        button.disabled = false;
        $('library-fields').disabled = false;
        text('library-submit', '添加并扫描');
      }
    }
  });
  function reconnectAccount() {
    accountsUI.resetSession();
    if (!state.locked) lockSession();
    $('token').value = ''; $('login-dialog').close();
    state.locked = false; session++;
    return connect();
  }
  accountChanges?.addEventListener('message', ({ data }) => {
    if (data === 'changed' && (state.caps?.mode === 'team' || state.locked)) reconnectAccount();
  });
  $('login-form').addEventListener('submit', accountsUI.submitLogin);
  $('keys-open').addEventListener('click', () => dialogOpen($('keys-dialog')));
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && state.caps) loadLibraries();
  });
  document.querySelectorAll('[data-close]').forEach((button) => {
    const dialog = button.closest('dialog');
    button.addEventListener('click', dialog === $('members-dialog') ? closeMembers : () => dialog.close());
  });
  document.querySelectorAll('[data-view]').forEach((b) => b.addEventListener('click', () => goPanel(b.dataset.view)));
  $('focus-open').addEventListener('click', enterFocus);
  $('focus-back').addEventListener('click', leavePlayer);
  $('preview-back').addEventListener('click', leavePlayer);
  $('play-toggle').addEventListener('click', togglePlay);
  $('screen-toggle').addEventListener('click', togglePlay);
  $('replay').addEventListener('click', () => startMedia('clip', true));
  $('continue').addEventListener('click', () => startMedia('continue', true));
  $('media-retry').addEventListener('click', retryMedia);
  $('mute-toggle').addEventListener('click', () => { player.muted = !player.muted; if (player.video) player.video.muted = player.muted; renderPlayer(); });
  $('seek').addEventListener('input', () => {
    const video = player.video;
    if (!video || video.readyState < 1) return;
    video.currentTime = Math.min(Number($('seek').value), Number.isFinite(video.duration) ? video.duration : Infinity);
    if (player.phase === 'ended' && !video.ended) player.phase = 'paused';
    renderPlayer();
  });
  document.addEventListener('keydown', (event) => {
    if (event.isComposing || event.repeat || event.ctrlKey || event.metaKey || event.altKey || document.querySelector('dialog[open]')) return;
    const editing = event.target.matches('input, textarea, select, [contenteditable="true"]');
    if (event.key === 'Escape' && (state.focused || (narrow.matches && state.panel === 'preview'))) { event.preventDefault(); leavePlayer(); }
    else if (!editing && event.key === '/' && !state.focused) { event.preventDefault(); if (narrow.matches) goPanel('results'); $('query').focus(); }
    else if (!editing && event.key.toLowerCase() === 'f' && state.clip) { event.preventDefault(); if (state.focused) leavePlayer(); else enterFocus(); }
    else if (!editing && event.key === ' ' && !event.target.closest('button, a') && state.clip) { event.preventDefault(); togglePlay(); }
  });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      pumpPreparation(preparation);
      if (memberEditor) refreshLibraries();
    }
  });
  if (!window.IntersectionObserver) {
    for (const id of ['results-scroll', 'inspect-scroll']) $(id).addEventListener('scroll', watchRows, { passive: true });
    addEventListener('resize', watchRows, { passive: true });
  }
  resetPreparation();
  writeHistory('replaceState', false);
  renderLibraries(); renderInspector(); connect();
})();
