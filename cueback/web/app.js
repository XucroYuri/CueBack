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
  let currentView = '', session = 0, libraryRequest = 0, queryRequest = null;
  let scanTimer, preparation, pendingPlay = null, emptyAction, retryFavorite;
  let focusOrigin, previewOrigin, focusScroll, previewResultsY = 0;
  let trimContext = null, trimOrigin = null, trimRequest = 0, trimSubmitting = false, trimController = null;
  const player = { video: null, mode: 'clip', phase: 'idle', muted: false, error: '' };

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
  const kinds = { subtitle: '字幕', subtitles: '字幕', dialogue: '台词', title: '片名', filename: '片名', visual: '画面', video: '画面', audio: '声音', speech: '语音', semantic: '语义', model: '模型', note: '笔记', metadata: '影片信息', window: '画面窗口', manual: '手动调整' };
  const libraryStates = { ready: '可检索', idle: '空闲', empty: '尚未入库', new: '待扫描', registered: '待扫描', unscanned: '待扫描', scanning: '扫描中', indexing: '索引中', queued: '已排队', pending: '等待处理', error: '扫描异常', failed: '扫描失败', missing: '目录缺失', offline: '离线' };
  function libraryName(id) { return state.libraries.find((lib) => String(lib.id) === String(id))?.name || '片库'; }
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
    if (response.status === 401 && !login && ticket === session) lockSession();
    const raw = await response.text();
    let data = null;
    if (raw) {
      try { data = JSON.parse(raw); }
      catch { if (response.ok) throw new Error('服务返回了无法读取的数据。'); }
    }
    if (!response.ok) {
      const detail = data?.error?.message || data?.error || data?.detail || data?.message;
      const reason = { 401: login ? '令牌无效，请重新输入。' : '请登录团队服务。', 403: '当前账号没有访问权限。', 404: '服务找不到这项资源。', 409: '资源状态已改变，请刷新后重试。', 429: '服务繁忙，请稍后重试。' };
      throw new Error(typeof detail === 'string' && detail ? detail : reason[response.status] || `服务请求失败（HTTP ${response.status}）。`);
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
    state.favoritesView = false;
    state.unavailableFavorites = 0;
    state.saving.clear();
    state.stage = 'locked';
    if ($('library-dialog').open) $('library-dialog').close();
    if ($('keys-dialog').open) $('keys-dialog').close();
    applyView('results', false);
    writeHistory('replaceState', false);
    clearResults();
    favoriteNotice('');
    renderLibraries();
    renderWorkspace();
    text('login-error', '');
    dialogOpen($('login-dialog'));
  }
  async function connect() {
    const ticket = session;
    state.stage = 'boot';
    state.problem = '';
    renderWorkspace();
    try {
      const caps = await api('/api/capabilities');
      if (ticket !== session) return;
      if (!['personal', 'team'].includes(caps?.mode) || typeof caps.model_enabled !== 'boolean' || typeof caps.can_manage !== 'boolean') throw new Error('服务没有返回有效的能力信息。');
      state.caps = caps;
      renderWorkspace();
      await Promise.all([loadLibraries(), loadFavorites()]);
      if (ticket !== session) return;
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
  function renderLibraries() {
    const list = $('library-list');
    const active = document.activeElement;
    const activeId = active?.dataset.lib;
    const wasScan = active?.classList.contains('scan');
    const fragment = document.createDocumentFragment();
    for (const lib of state.libraries) {
      const id = String(lib.id);
      const selected = !state.favoritesView && state.scope.has(id);
      const row = element('div', 'library-row');
      const choose = makeButton('library-select', `${lib.name}，限定检索范围`);
      choose.dataset.lib = id;
      choose.setAttribute('aria-pressed', String(selected));
      choose.title = lib.name;
      const words = element('span');
      words.append(element('strong', '', lib.name), element('small', '', `${libraryStates[lib.status] || lib.status}　${lib.asset_count} 部 / ${lib.clip_count} 段`));
      choose.append(icon(selected ? 'check' : 'folder'), words);
      row.append(choose);
      if (state.caps?.can_manage) {
        const scan = makeButton('icon-btn scan', `扫描${lib.name}`);
        scan.dataset.lib = id;
        scan.title = `扫描${lib.name}`;
        scan.disabled = scans.has(id) || working(lib);
        scan.append(icon('refresh'));
        row.append(scan);
      }
      fragment.append(row);
    }
    list.replaceChildren(fragment);
    if (activeId !== undefined) [...list.querySelectorAll('button')].find((b) => b.dataset.lib === activeId && b.classList.contains('scan') === wasScan)?.focus({ preventScroll: true });
    text('library-count', state.librariesLoaded ? String(state.libraries.length) : '');
    $('all-libraries').setAttribute('aria-pressed', String(!state.scope.size && !state.favoritesView));
    $('all-libraries').disabled = !state.librariesLoaded;
    $('all-favorites').setAttribute('aria-pressed', String(state.favoritesView));
    $('all-favorites').disabled = !state.caps || !state.favorites;
    $('refresh-libraries').disabled = !state.caps;
    $('add-library').hidden = !state.caps?.can_manage;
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
      libraryNote(state.libraries.length ? '' : '尚未添加片库。');
      renderLibraries();
      const changed = state.groups.some((group) => !existing.has(String(group.first.library_id))) ||
        previousScope !== [...state.scope].sort().join('\n') ||
        (wasLoaded && (previousLibraries.size !== state.libraries.length || state.libraries.some((lib) => {
          const prior = previousLibraries.get(String(lib.id));
          return !prior || (working(prior) && !working(lib)) || prior.asset_count !== lib.asset_count;
        })));
      if (changed) {
        if (state.libraries.length) {
          if (state.favoritesView) showFavorites();
          else search(state.query);
        } else { state.stage = 'idle'; clearResults(); }
      }
      if (state.libraries.some(working)) scanTimer = setTimeout(loadLibraries, 2200);
    } catch (error) {
      if (ticket !== session || sequence !== libraryRequest) return;
      state.libraryError = message(error);
      libraryNote(`片库刷新失败。${state.libraryError}`, true);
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
    if (scans.has(id) || !state.caps?.can_manage) return;
    const ticket = session;
    scans.add(id);
    renderLibraries();
    try {
      await api(`/api/libraries/${encodeURIComponent(id)}/scan`, { method: 'POST' });
      if (ticket !== session) return;
      libraryNote(`已提交「${libraryName(id)}」的扫描。`);
      clearTimeout(scanTimer);
      scanTimer = setTimeout(loadLibraries, 500);
    } catch (error) {
      if (ticket === session) libraryNote(`扫描请求失败。${message(error)}`, true);
    } finally {
      if (ticket === session) { scans.delete(id); renderLibraries(); }
    }
  }
  function openLibrary() {
    if (!state.caps?.can_manage) return;
    const local = state.caps.mode === 'personal';
    $('library-path').value = '';
    text('library-error', '');
    text('path-help', local ? '输入本机存放视频的文件夹路径。' : '输入团队服务主机可读取的视频文件夹路径。');
    $('choose-path').hidden = !(local && typeof window.__TAURI__?.core?.invoke === 'function');
    dialogOpen($('library-dialog'));
    if (!$('choose-path').hidden) choosePath();
  }
  async function choosePath() {
    const button = $('choose-path');
    button.disabled = true;
    try {
      const path = await window.__TAURI__.core.invoke('choose_library');
      if ($('library-dialog').open && typeof path === 'string') $('library-path').value = path;
    } catch (error) { if ($('library-dialog').open) text('library-error', `目录选择器不可用，可输入路径。${error.message || ''}`); }
    finally { button.disabled = false; }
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
  async function search(query) {
    query = query.trim();
    if (state.locked || !state.libraries.length) return;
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
    const libraryIds = state.libraries.filter((lib) => !state.scope.size || state.scope.has(String(lib.id))).map((lib) => lib.id);
    try {
      const data = await api('/api/search', { method: 'POST', body: { query, library_ids: libraryIds, limit: 60 }, signal: controller.signal });
      if (queryRequest !== controller || controller.signal.aborted || ticket !== session) return;
      if (!Array.isArray(data?.results)) throw new Error('服务没有返回有效的检索结果。');
      groupResults(data.results);
      state.stage = 'results';
      displayResults(previous, true);
    } catch (error) {
      if (controller.signal.aborted || ticket !== session) return;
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
      if (controller.signal.aborted || ticket !== session) return;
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
    for (const item of visible) {
      const row = $('candidate-template').content.firstElementChild.cloneNode(true);
      row.dataset.film = item.key;
      fragment.append(row);
    }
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
    for (const row of $('result-list').children) {
      const group = state.groups.find((item) => item.key === row.dataset.film);
      const rep = representative(group);
      row.dataset.clip = rep.key;
      row.setAttribute('aria-current', String(group.key === clip.film));
      row.querySelector('.candidate-title').textContent = rep.title;
      row.querySelector('.candidate-meta').textContent = `${filmMeta(rep)}　${allowedHits(group).length} 段${state.favoritesView ? '收藏' : '命中'}`;
      row.querySelector('.evidence').textContent = evidence(rep);
      row.title = `预览${rep.title}，${code(rep.start_ms)} 至 ${code(rep.end_ms)}`;
      paintRow(row, rep);
    }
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
  function renderWorkspace() {
    const caps = state.caps;
    text('results-heading', state.favoritesView ? '我的收藏' : '候选影片');
    text('service', state.locked ? '等待团队登录' : caps ? (caps.mode === 'personal' ? '个人工作区' : '团队工作区') : state.stage === 'offline' ? '服务不可用' : '连接服务中');
    $('service').dataset.state = caps ? 'online' : state.stage === 'offline' ? 'error' : '';
    $('query').placeholder = caps && !caps.model_enabled ? '输入台词或片名' : '输入台词、片名或场景描述';
    $('search-button').disabled = !caps || !state.libraries.length;
    $('favorite-filter').disabled = !state.favorites || state.stage !== 'results' || state.favoritesView;
    $('favorite-filter').hidden = state.favoritesView;
    $('favorite-filter').setAttribute('aria-pressed', String(state.onlySaved));
    $('result-list').setAttribute('aria-busy', String(state.stage === 'loading'));
    text('result-count', '');
    if (state.locked) showEmpty('登录后访问片库', '使用团队令牌连接已授权的片库。', 'library', () => dialogOpen($('login-dialog')), '登录团队服务');
    else if (state.stage === 'offline') showEmpty('无法连接服务', state.problem, 'info', connect, '重新连接');
    else if (state.stage === 'boot') showEmpty('正在读取片库', '', 'folders');
    else if (state.libraryError && !state.librariesLoaded) showEmpty('片库读取失败', state.libraryError, 'info', loadLibraries, '重试');
    else if (!state.libraries.length) showEmpty('这里还没有片库', caps?.can_manage ? '添加存放视频的文件夹，扫描后即可检索。' : '请联系管理员为此账号分配片库。', 'folders', caps?.can_manage ? openLibrary : null, '添加片库');
    else if (state.stage === 'loading') showEmpty(state.favoritesView ? '正在读取收藏' : '正在查找片段', state.favoritesView ? '' : state.query, 'search');
    else if (state.stage === 'error') showEmpty(state.favoritesView ? '收藏读取失败' : '检索失败', state.problem, 'info', state.favoritesView ? showFavorites : () => search(state.query), '重试');
    else if (state.stage !== 'results') showEmpty('开始检索片段', '在上方输入线索，候选将按原片归组。', 'film');
    else {
      const visible = state.groups.filter((group) => allowedHits(group).length);
      const count = visible.reduce((total, group) => total + allowedHits(group).length, 0);
      text('result-count', state.favoritesView ? `${visible.length} 部影片，${count} 段收藏${state.unavailableFavorites ? `，${state.unavailableFavorites} 段暂不可用` : ''}` : state.query ? `${visible.length} 部影片，${count} 段命中` : `${visible.length} 部影片`);
      if (!state.groups.length && state.favoritesView) showEmpty('还没有可播放的收藏', state.unavailableFavorites ? `${state.unavailableFavorites} 段收藏的原片或版本暂不可用。` : '在片段预览中点击「收藏片段」，下次可从这里打开。', 'bookmark');
      else if (!state.groups.length && !state.query) showEmpty('片库还没有可播放的影片', '正在扫描时可稍后查看，或检查片库路径。', 'film');
      else if (!state.groups.length) showEmpty('未找到匹配片段', '试试更短的台词、片名，或调整片库范围。', 'search', () => { $('query').focus(); $('query').select(); }, '修改查询');
      else if (!visible.length) showEmpty('本次结果中没有收藏', '可在片段预览中收藏命中区间。', 'bookmark', toggleFilter, '查看全部结果');
      else $('results-empty').hidden = true;
    }
  }
  function toggleFilter() {
    if (!state.favorites || state.stage !== 'results') return;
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
    if (button?.classList.contains('scan')) scanLibrary(button.dataset.lib);
    else if (button) changeScope(button.dataset.lib);
  });
  $('all-libraries').addEventListener('click', () => changeScope(null));
  $('all-favorites').addEventListener('click', showFavorites);
  $('refresh-libraries').addEventListener('click', loadLibraries);
  $('empty-action').addEventListener('click', () => emptyAction?.());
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
  $('choose-path').addEventListener('click', choosePath);
  $('library-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const path = $('library-path').value.trim(), button = event.target.querySelector('[type="submit"]');
    if (!path || button.disabled || !state.caps?.can_manage) return;
    const ticket = session;
    button.disabled = true; text('library-error', '正在添加片库…');
    try {
      const data = await api('/api/libraries', { method: 'POST', body: { path } });
      if (ticket !== session) return;
      if (data?.library?.id == null) throw new Error('服务没有返回已添加的片库。');
      $('library-dialog').close();
      await loadLibraries();
      const added = state.libraries.find((lib) => String(lib.id) === String(data.library.id)) || data.library;
      if (ticket === session && !working(added) && added.status !== 'ready') await scanLibrary(String(added.id));
    } catch (error) { if (ticket === session) text('library-error', message(error)); }
    finally { button.disabled = false; }
  });
  $('login-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const token = $('token').value.trim(), button = event.target.querySelector('[type="submit"]');
    if (!token || button.disabled) return;
    button.disabled = true; text('login-error', '正在登录…');
    try {
      await api('/api/session', { method: 'POST', body: { token }, login: true });
      $('token').value = ''; $('login-dialog').close();
      state.locked = false; session++;
      await connect();
    } catch (error) { text('login-error', message(error)); $('token').focus(); }
    finally { button.disabled = false; }
  });
  $('keys-open').addEventListener('click', () => dialogOpen($('keys-dialog')));
  document.querySelectorAll('[data-close]').forEach((b) => b.addEventListener('click', () => b.closest('dialog').close()));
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
  document.addEventListener('visibilitychange', () => { if (!document.hidden) pumpPreparation(preparation); });
  if (!window.IntersectionObserver) {
    for (const id of ['results-scroll', 'inspect-scroll']) $(id).addEventListener('scroll', watchRows, { passive: true });
    addEventListener('resize', watchRows, { passive: true });
  }
  resetPreparation();
  writeHistory('replaceState', false);
  renderLibraries(); renderInspector(); connect();
})();
