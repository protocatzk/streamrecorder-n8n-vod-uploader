const basePrefix = window.location.pathname.startsWith('/search') ? '/search' : '';
const vodsApi = `${basePrefix}/api/vods`;
const streamersApi = `${basePrefix}/api/streamers`;
const filterFields = ['parts', 'mapping', 'min_minutes', 'max_minutes'].map(id => document.getElementById(id));
const statsApi = `${basePrefix}/api/stats`;
const unmappedApi = `${basePrefix}/api/unmapped`;
const exportApi = `${basePrefix}/api/export`;
const filterFeedApi = `${basePrefix}/feed/filter.xml`;
const healthApi = `${basePrefix}/health`;
let pageSize = 30;
let cachedStreamers = [];
const cachedDirectoryMap = new Map();
let acIndex = -1;
let acItems = [];
let lastVodsData = null;
let currentRev = '';
let pendingRev = '';
let dismissedRev = '';

const FAV_STORAGE_KEY = 'ra_search_favorites_v1';
const WATCHED_STORAGE_KEY = 'ra_search_watched_v1';
const MAX_WATCHED_ITEMS = 2000;

const settingsKey = 'ra_search_settings_v1';
const historyPanel = document.getElementById('historyPanel');
const historyButton = document.getElementById('historyBtn');
const historyEnabled = document.getElementById('historyEnabled');
const preferences = loadPreferences();
historyEnabled.checked = preferences.historyEnabled !== false;
let historyTimer;

function loadPreferences() {
  try {
    const saved = JSON.parse(localStorage.getItem(settingsKey));
    if (!saved || typeof saved !== 'object' || Array.isArray(saved)) return {history: []};
    saved.history = Array.isArray(saved.history) && saved.historyEnabled !== false
      ? saved.history.filter(q => typeof q === 'string').slice(0, 10) : [];
    return saved;
  } catch {
    return {history: []};
  }
}

function savePreference(key, value) {
  preferences[key] = value;
  try {
    localStorage.setItem(settingsKey, JSON.stringify(preferences));
  } catch {
    showSearchToast('Speichern im Browser nicht möglich.');
  }
}

function rememberSearch() {
  clearTimeout(historyTimer);
  historyTimer = null;
  const q = state.q;
  if (!historyEnabled.checked || !q || preferences.history[0] === q) return;
  const previous = preferences.history.filter(term => term.toLowerCase() !== q.toLowerCase());
  savePreference('history', [q, ...previous].slice(0, 10));
}

function renderHistory() {
  const list = document.getElementById('historyList');
  document.getElementById('clearHistory').hidden = !preferences.history.length;
  list.innerHTML = preferences.history.map((term, i) => `
    <div><button type="button" class="history-term" data-use="${i}">${esc(term)}</button>
    <button class="link-reset" type="button" aria-label="Suche entfernen" data-delete="${i}">×</button></div>`
  ).join('') || '<p>Keine gespeicherten Suchen</p>';
}

function toggleHistory(open) {
  historyPanel.hidden = !open;
  historyButton.setAttribute('aria-expanded', String(open));
  if (open) {
    hideAutocomplete();
    helpPopover.hidden = true;
    helpBtn.classList.remove('active');
    renderHistory();
  }
}

historyButton.onclick = () => toggleHistory(historyPanel.hidden);
document.getElementById('historyList').onclick = e => {
  const {use, delete: remove} = e.target.dataset;
  if (remove !== undefined) {
    savePreference('history', preferences.history.filter((_, i) => i !== Number(remove)));
    renderHistory();
  } else if (use !== undefined) {
    state.q = preferences.history[Number(use)];
    document.getElementById('qInput').value = state.q;
    state.offset = 0;
    toggleHistory(false);
    rememberSearch();
    runQuery();
  }
};
document.getElementById('clearHistory').onclick = () => {
  clearTimeout(historyTimer);
  historyTimer = null;
  savePreference('history', []);
  renderHistory();
};
historyEnabled.onchange = () => {
  if (!historyEnabled.checked) preferences.history = [];
  savePreference('historyEnabled', historyEnabled.checked);
  renderHistory();
};
document.addEventListener('click', e => {
  if (!historyPanel.hidden && !e.target.closest('#historyPanel, #historyBtn') && e.target.isConnected) toggleHistory(false);
});

function selectPreference(id, requested, fallback) {
  const select = document.getElementById(id);
  select.value = requested;
  if (!select.value) select.value = fallback;
  return select.value;
}

function loadFavorites() {
  try {
    const raw = JSON.parse(localStorage.getItem(FAV_STORAGE_KEY) || '{}');
    return {
      vods: (raw && typeof raw.vods === 'object' && raw.vods) ? raw.vods : {},
      streamers: Array.isArray(raw?.streamers) ? raw.streamers.filter(s => s?.key) : [],
      filters: Array.isArray(raw?.filters) ? raw.filters : [],
    };
  } catch (_) {
    return { vods: {}, streamers: [], filters: [] };
  }
}

let favorites = loadFavorites();

function saveFavorites() {
  try {
    localStorage.setItem(FAV_STORAGE_KEY, JSON.stringify(favorites));
  } catch (_) {}
  updateFavBadge();
}

function updateFavBadge() {
  const cnt = Object.keys(favorites.vods).length + favorites.streamers.length + favorites.filters.length;
  const el = document.getElementById('favTabCnt');
  if (el) el.textContent = cnt > 0 ? `(${cnt})` : '';
}

function showSearchToast(msg) {
  const stack = document.getElementById('toastStack');
  if (!stack) return;
  const el = document.createElement('div');
  el.className = 'toast';
  el.textContent = msg;
  stack.appendChild(el);
  setTimeout(() => {
    el.style.opacity = '0';
    setTimeout(() => el.remove(), 220);
  }, 2400);
}

function loadWatched() {
  try {
    const raw = JSON.parse(localStorage.getItem(WATCHED_STORAGE_KEY) || '{}');
    return (raw && typeof raw === 'object' && !Array.isArray(raw)) ? raw : {};
  } catch (_) {
    return {};
  }
}

let watched = loadWatched();

function saveWatched() {
  const entries = Object.entries(watched);
  if (entries.length > MAX_WATCHED_ITEMS) {
    entries.sort((a, b) => Number(b[1]?.watched_at || 0) - Number(a[1]?.watched_at || 0));
    watched = Object.fromEntries(entries.slice(0, MAX_WATCHED_ITEMS));
  }
  try {
    localStorage.setItem(WATCHED_STORAGE_KEY, JSON.stringify(watched));
  } catch (_) {}
  updateWatchedSummary();
}

function vodKey(vod) {
  return `${vod.topic_id}:${vod.message_id}`;
}

function isWatched(vod) {
  return Boolean(watched[vodKey(vod)]);
}

function updateWatchedSummary() {
  const el = document.getElementById('watchedSummary');
  if (!el) return;
  const cnt = Object.keys(watched).length;
  el.textContent = cnt ? `${fmtNum(cnt)} gesehen` : '';
}

function snapshotVod(vod) {
  return {
    topic_id: vod.topic_id,
    message_id: vod.message_id,
    title: vod.title || 'VOD',
    streamer: vod.streamer || '',
    streamer_id: vod.streamer_id,
    aliases: vod.aliases || [],
    topic_display_name: vod.topic_display_name || vod.topic_name || '',
    topic_url: vod.topic_url || '',
    url: vod.url || '',
    platform: vod.platform || '',
    source: vod.source || '',
    date_rec: vod.date_rec || '',
    finished_at: vod.finished_at || '',
    duration: vod.duration || '',
    size_mb: vod.size_mb || 0,
    parts: vod.parts || 1,
    part_urls: vod.part_urls || [vod.url],
  };
}

function setVodWatched(vod, nextState, silent = false) {
  const key = vodKey(vod);
  const currently = Boolean(watched[key]);
  const target = typeof nextState === 'boolean' ? nextState : !currently;
  if (target) {
    watched[key] = { ...snapshotVod(vod), watched_at: Date.now() };
    saveWatched();
    if (!silent) showSearchToast('Als gesehen markiert.');
    return true;
  }
  if (currently) {
    delete watched[key];
    saveWatched();
    if (!silent) showSearchToast('Gesehen-Status entfernt.');
  }
  return false;
}

function toggleVodFavorite(vod) {
  const key = vodKey(vod);
  if (favorites.vods[key]) {
    delete favorites.vods[key];
    saveFavorites();
    showSearchToast('Aus Merkliste entfernt.');
    return false;
  }
  favorites.vods[key] = {
    ...snapshotVod(vod),
    saved_at: Date.now(),
  };
  saveFavorites();
  showSearchToast('Zur Merkliste hinzugefügt.');
  return true;
}

document.getElementById('recentFeedLink').href = `${basePrefix}/feed/recent.xml`;

const PLAT_COLORS = {
  tiktok: '#6366f1',
  twitch: '#a855f7',
  youtube: '#f43f5e',
  x: '#e4e4e7',
  twitter: '#e4e4e7',
  kick: '#10b981',
  instagram: '#f59e0b',
  rumble: '#22c55e',
};

const state = {
  q: '',
  mode: 'all',
  platforms: new Set(),
  excludedPlatforms: new Set(),
  streamers: new Set(),
  profile: '',
  topicId: '',
  topicName: '',
  source: 'all',
  dateMode: 'recorded',
  month: '',
  dateFrom: '',
  dateTo: '',
  dur: 'all',
  size: 'all',
  unwatchedOnly: false,
  sort: 'newest',
  streamerSort: 'count',
  view: 'list',
  statsTab: 'overview',
  favTab: 'saved',
  offset: 0,
  total: 0,
  kbIndex: -1,
  openDetails: new Set(),
};

let timer = null;
let activeController = null;
let lastStreamerSig = '';
let lastPlatSig = '';

function esc(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function highlight(text, q) {
  const cleaned = String(q || '')
    .replace(/(?:^|\s)-?(?:streamer|platform|plat|source|src):(?:"[^"]*"|\S+)/gi, ' ')
    .replace(/(?:^|\s)parts(?:[<>]=?|=|:)\d+(?=\s|$)/gi, ' ')
    .replace(/(?:^|\s)-(?:"[^"]*"|\S+)/g, ' ');
  const tokens = cleaned.match(/[\p{L}\p{N}_]{2,}/gu);
  if (!tokens) return esc(text);
  const unique = Array.from(new Set(tokens.map(t => t.toLowerCase()))).slice(0, 6);
  // Match before escaping so a search for "amp" cannot split an HTML entity.
  const pattern = new RegExp('(' + unique.join('|') + ')', 'igu');
  return String(text || '').split(pattern)
    .map((part, i) => i % 2 ? '<mark>' + esc(part) + '</mark>' : esc(part)).join('');
}

function fmtSize(mb) {
  const val = Number(mb || 0);
  if (!val || val <= 0) return '–';
  if (val >= 1024 * 1024) return (val / (1024 * 1024)).toFixed(2).replace('.', ',') + ' TB';
  if (val >= 1024) return (val / 1024).toFixed(2).replace('.', ',') + ' GB';
  return Math.round(val) + ' MB';
}

function fmtSizeGb(gb) {
  const val = Number(gb || 0);
  if (!val) return '';
  return val >= 1024 ? (val / 1024).toFixed(1).replace('.', ',') + ' TB' : Math.round(val) + ' GB';
}

function fmtNum(n) {
  return Number(n || 0).toLocaleString('de-DE');
}

function platColor(pid) {
  return PLAT_COLORS[String(pid || '').toLowerCase()] || '#22d3ee';
}

function srcTag(src) {
  if (src === 'streamrecorder') return '<span class="tag tag-src-sr">SR</span>';
  if (src === 'rss') return '<span class="tag tag-src-rss">RSS</span>';
  if (src === 'legacy') return '<span class="tag tag-src-legacy">Legacy</span>';
  if (src === 'manual') return '<span class="tag tag-src-manual">Manuell</span>';
  return '';
}

function normKey(s) {
  const value = String(s || '');
  return (value.replace(/[^a-zA-Z0-9]/g, '') || value.replace(/[^\p{L}\p{N}]/gu, '')).toLowerCase();
}

function streamerAndTopicTags(v, q) {
  const streamer = v.streamer || '';
  const topicName = v.topic_id > 0 ? (v.topic_display_name || v.topic_name || '') : '';
  const out = [];
  if (streamer) {
    const label = 'Streamer: ' + highlight(streamer, q);
    out.push(v.streamer_id || v.topic_id ? `<a class="tag tag-streamer" href="${profileUrl(v)}">${label}</a>`
      : `<span class="tag tag-streamer">${label}</span>`);
  }
  if (topicName) out.push(`<a class="tag tag-topic" href="${esc(v.topic_url)}" target="_blank" rel="noopener" title="Telegram-Topic öffnen">Topic: ${highlight(topicName, q)} ↗</a>`);
  return out.join(' ');
}

function uploadLabel(v) {
  const raw = v.finished_at;
  if (!raw) return '';
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) return v.date_up ? `Upload/Abschluss: ${v.date_up}` : '';
  const hasTime = /[T ]\d{2}:\d{2}/.test(raw);
  const options = { year: 'numeric', month: '2-digit', day: '2-digit' };
  if (hasTime) { options.hour = '2-digit'; options.minute = '2-digit'; }
  return `Upload/Abschluss: ${new Intl.DateTimeFormat('de-DE', options).format(date)}`;
}

function activeFilterCount() {
  let n = 0;
  if (state.platforms.size) n += state.platforms.size;
  if (state.excludedPlatforms.size) n += state.excludedPlatforms.size;
  n += state.streamers.size;
  if (state.topicId) n += 1;
  if (state.source !== 'all') n += 1;
  if (state.dateMode !== 'recorded') n += 1;
  if (state.month) n += 1;
  if (state.dateFrom || state.dateTo) n += 1;
  if (state.dur !== 'all') n += 1;
  if (state.size !== 'all') n += 1;
  if (state.unwatchedOnly) n += 1;
  n += filterFields.filter(field => field.value).length;
  return n;
}

function updateMobileFilterBtn() {
  const btn = document.getElementById('mobileFilterBtn');
  const cnt = activeFilterCount();
  btn.textContent = cnt ? `Filter (${cnt})` : 'Filter';
}

function validateRanges() {
  const dateWarn = document.getElementById('dateValidation');
  const durWarn = document.getElementById('durValidation');
  const badDate = Boolean(state.dateFrom && state.dateTo && state.dateFrom > state.dateTo);
  if (dateWarn) {
    dateWarn.hidden = !badDate;
    dateWarn.innerHTML = badDate
      ? '<span>Startdatum liegt nach Enddatum.</span><button type="button" class="link-reset" data-swap="date">Tauschen</button>'
      : '';
    dateWarn.querySelector('[data-swap="date"]')?.addEventListener('click', () => {
      [state.dateFrom, state.dateTo] = [state.dateTo, state.dateFrom];
      document.getElementById('dateFrom').value = state.dateFrom;
      document.getElementById('dateTo').value = state.dateTo;
      state.offset = 0;
      runQuery();
    });
  }
  const minEl = document.getElementById('min_minutes');
  const maxEl = document.getElementById('max_minutes');
  const minVal = Number(minEl?.value || 0);
  const maxVal = Number(maxEl?.value || 0);
  const badDur = Boolean(maxVal > 0 && minVal > maxVal);
  if (durWarn) {
    durWarn.hidden = !badDur;
    durWarn.innerHTML = badDur
      ? '<span>Mindestdauer &gt; Höchstdauer.</span><button type="button" class="link-reset" data-swap="dur">Tauschen</button>'
      : '';
    durWarn.querySelector('[data-swap="dur"]')?.addEventListener('click', () => {
      [minEl.value, maxEl.value] = [String(maxVal), String(minVal)];
      state.offset = 0;
      runQuery();
    });
  }
  return { badDate, badDur };
}

function syncUrl(push = false) {
  const url = new URL(window.location.href);
  const setOrDel = (k, v) => v ? url.searchParams.set(k, v) : url.searchParams.delete(k);
  setOrDel('q', state.q);
  setOrDel('mode', state.mode !== 'all' ? state.mode : '');
  setOrDel('platform', Array.from(state.platforms).sort().join(','));
  setOrDel('exclude_platform', Array.from(state.excludedPlatforms).sort().join(','));
  setOrDel('streamer', [...state.streamers].sort().join(','));
  setOrDel('profile', state.profile);
  setOrDel('topic_id', state.topicId);
  setOrDel('source', state.source !== 'all' ? state.source : '');
  setOrDel('date_mode', state.dateMode !== 'recorded' ? state.dateMode : '');
  setOrDel('month', state.month);
  setOrDel('from', state.dateFrom);
  setOrDel('to', state.dateTo);
  setOrDel('dur', state.dur !== 'all' ? state.dur : '');
  setOrDel('size', state.size !== 'all' ? state.size : '');
  setOrDel('unwatched', state.unwatchedOnly ? '1' : '');
  const curPage = Math.floor(state.offset / pageSize) + 1;
  setOrDel('page', curPage > 1 ? String(curPage) : '');
  url.searchParams.delete('multi');
  filterFields.forEach(field => setOrDel(field.id, field.value));
  // Keep explicit defaults in shared URLs even when the recipient prefers another view.
  for (const [key, value, fallback] of [
    ['streamer_sort', state.streamerSort, 'count'], ['sort', state.sort, 'newest'], ['view', state.view, 'list'],
  ]) {
    if (value !== fallback || url.searchParams.has(key)) url.searchParams.set(key, value);
  }
  if (push && url.href !== window.location.href) {
    window.history.pushState({ url: url.href }, '', url);
  } else {
    window.history.replaceState({ url: url.href }, '', url);
  }
}

function syncChipGroup(sel, attr, val) {
  document.querySelectorAll(`${sel} .f-chip`).forEach(b => {
    b.classList.toggle('active', b.dataset[attr] === val);
  });
}

function renderKpis(archive, channel) {
  if (channel && channel.startsWith('@')) {
    const cl = document.getElementById('channelLink');
    cl.textContent = `${channel} ↗`;
    cl.href = `https://t.me/${encodeURIComponent(channel.slice(1))}`;
  }
  if (!archive) return;
  const parts = [`<span><strong>${fmtNum(archive.total_vods)}</strong> VODs</span>`];
  if (archive.total_size_gb > 0) parts.push(`<span><strong>${fmtSizeGb(archive.total_size_gb)}</strong></span>`);
  if (archive.date_min && archive.date_max) {
    parts.push(`<span>${archive.date_min.slice(0, 7)} – ${archive.date_max.slice(0, 7)}</span>`);
  }
  document.getElementById('archiveKpis').innerHTML = parts.join('');

}

function renderFacetCounts(facets) {
  const count = (key, value) => (value === 'all' || !value
    ? facets.totals?.[key]
    : facets[key === 'source' ? 'sources' : key]?.[value]) || 0;
  for (const [group, key] of [['source', 'source'], ['dateQuick', 'range'], ['dur', 'dur'], ['size', 'size']]) {
    document.querySelectorAll('#' + group + 'Chips .f-chip').forEach(button => {
      let badge = button.querySelector('.cnt');
      if (!badge) {
        badge = document.createElement('span');
        badge.className = 'cnt';
        button.append(badge);
      }
      badge.textContent = fmtNum(count(key, button.dataset[key]));
    });
  }
  for (const key of ['parts', 'mapping']) {
    for (const option of document.getElementById(key).options) {
      option.dataset.label ||= option.textContent;
      option.textContent = option.dataset.label + ' (' + fmtNum(count(key, option.value)) + ')';
    }
  }
}

function renderEmpty(data) {
  const host = document.getElementById('resultsHost');
  const alternatives = data.alternatives || [];
  const labels = {platform: 'Plattform', exclude_platform: 'Plattform-Ausschluss', streamer: 'Streamer', topic_id: 'Topic', source: 'Quelle',
    month: 'Monat', range: 'Zeitraum', dur: 'Dauer', size: 'Größe', parts: 'Teile', mapping: 'Topic-Zuordnung'};
  const params = {range: ['from', 'to'], dur: ['dur', 'min_minutes', 'max_minutes']};
  const link = (remove, title) => {
    const url = new URL(window.location.href);
    for (const key of remove) (params[key] || [key]).forEach(param => url.searchParams.delete(param));
    return `<a class="pill-btn" href="${esc(url.search || '?')}">${esc(title)}</a>`;
  };
  let message = 'Versuche einen kürzeren Suchbegriff oder prüfe die Schreibweise.';
  if (alternatives.length) message = 'Diese Änderungen ergeben Treffer mit deiner Suche.';
  else if (state.profile && !data.profile?.count) message = 'Für dieses Profil sind keine VODs archiviert.';
  else if (!state.q) message = 'Für diese Auswahl sind keine VODs verfügbar.';
  if (state.dateTo && state.dateFrom > state.dateTo) message = 'Das Startdatum liegt nach dem Enddatum.';
  const max = Number(document.getElementById('max_minutes').value);
  if (max && Number(document.getElementById('min_minutes').value) > max) message = 'Die Mindestdauer ist größer als die Höchstdauer.';
  host.innerHTML = `<div class="empty"><strong>Keine Treffer</strong><p>${message}</p>
    <div class="empty-actions">
      ${alternatives.map(a => link(a.remove, 'Ohne ' + a.remove.map(k => labels[k]).join(' und ') + ' · ' + fmtNum(a.count) + ' Treffer')).join('')}
      ${state.q ? link(['q'], 'Suchtext entfernen') : ''}
      ${activeFilterCount() ? '<button type="button" class="pill-btn" id="emptyReset">Filter zurücksetzen</button>' : ''}
    </div></div>`;
  document.getElementById('emptyReset')?.addEventListener('click', () => resetFilters(true));
}

function renderSimilar(names, redirectInfo = null) {
  const notice = document.getElementById('searchNotice');
  const msgs = [];
  if (redirectInfo && redirectInfo.from_topic_id && redirectInfo.to_topic_id) {
    const targetLabel = redirectInfo.target_name || ('Topic #' + redirectInfo.to_topic_id);
    msgs.push(`Topic #${redirectInfo.from_topic_id} wurde mit ${targetLabel} (#${redirectInfo.to_topic_id}) zusammengeführt.`);
  }
  if (names?.length) {
    msgs.push('Ähnliche Streamer gefunden · ' + names.slice(0, 4).join(', '));
  }
  notice.hidden = !msgs.length;
  notice.textContent = msgs.join(' · ');
}

function applyTopicRedirects(redirects) {
  if (!redirects || typeof redirects !== 'object') return;
  const entries = Object.entries(redirects);
  if (!entries.length) return;
  const resolveTid = tid => {
    let cur = Number(tid || 0);
    const seen = new Set();
    while (cur > 0 && redirects[String(cur)] && !seen.has(cur)) {
      seen.add(cur);
      cur = Number(redirects[String(cur)]);
    }
    return cur;
  };
  let changed = false;
  const seenStreamers = new Set();
  const nextStreamers = [];
  for (const s of favorites.streamers) {
    let next = s;
    if (s.topic_id && redirects[String(s.topic_id)]) {
      const targetTid = resolveTid(s.topic_id);
      if (targetTid !== s.topic_id) {
        next = { ...s, topic_id: targetTid, id: 'topic:' + targetTid };
        changed = true;
      }
    }
    const dedupKey = next.topic_id ? 'topic:' + next.topic_id : 'user:' + next.key;
    if (!seenStreamers.has(dedupKey)) {
      seenStreamers.add(dedupKey);
      nextStreamers.push(next);
    } else {
      changed = true;
    }
  }
  if (changed) favorites.streamers = nextStreamers;

  for (const f of favorites.filters) {
    if (!f || typeof f.params !== 'string') continue;
    const sp = new URLSearchParams(f.params);
    let fChanged = false;
    const prof = sp.get('profile');
    if (prof && prof.startsWith('topic:') && /^\d+$/.test(prof.slice(6))) {
      const r = resolveTid(prof.slice(6));
      if ('topic:' + r !== prof) { sp.set('profile', 'topic:' + r); fChanged = true; }
    }
    const tid = sp.get('topic_id');
    if (tid && /^\d+$/.test(tid)) {
      const r = resolveTid(tid);
      if (String(r) !== tid) { sp.set('topic_id', String(r)); fChanged = true; }
    }
    const st = sp.get('streamer');
    if (st) {
      const mapped = Array.from(new Set(st.split(',').map(part => {
        const p = part.trim();
        if (p.startsWith('topic:') && /^\d+$/.test(p.slice(6))) return 'topic:' + resolveTid(p.slice(6));
        return p;
      }).filter(Boolean))).join(',');
      if (mapped !== st) { sp.set('streamer', mapped); fChanged = true; }
    }
    if (fChanged) {
      f.params = sp.toString();
      changed = true;
    }
  }
  if (changed) saveFavorites();
}

function currentFilterParams() {
  const params = new URLSearchParams();
  if (state.q) params.set('q', state.q);
  params.set('mode', 'all');
  if (state.platforms.size) params.set('platform', Array.from(state.platforms).sort().join(','));
  if (state.excludedPlatforms.size) params.set('exclude_platform', Array.from(state.excludedPlatforms).sort().join(','));
  if (state.streamers.size) params.set('streamer', [...state.streamers].sort().join(','));
  if (state.profile) params.set('profile', state.profile);
  if (state.topicId) params.set('topic_id', state.topicId);
  if (state.source !== 'all') params.set('source', state.source);
  if (state.dateMode !== 'recorded') params.set('date_mode', state.dateMode);
  if (state.month) params.set('month', state.month);
  if (state.dateFrom) params.set('from', state.dateFrom);
  if (state.dateTo) params.set('to', state.dateTo);
  if (state.dur !== 'all') params.set('dur', state.dur);
  if (state.size !== 'all') params.set('size', state.size);
  filterFields.forEach(field => { if (field.value) params.set(field.id, field.value); });
  if (state.sort) params.set('sort', state.sort);
  return params;
}

function updateActionLinks() {
  const qs = currentFilterParams().toString();
  document.getElementById('filterFeedLink').href = `${filterFeedApi}?${qs}`;
  document.getElementById('exportCsvLink').href = `${exportApi}?format=csv&${qs}`;
  document.getElementById('exportJsonLink').href = `${exportApi}?format=json&${qs}`;
}

function fmtDurAvg(sec) {
  const s = Math.round(Number(sec || 0));
  if (!s) return '–';
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return h ? `${h}h ${m}m` : `${m}m`;
}

function renderPlatformFacets(platforms) {
  if (!Array.isArray(platforms)) return;
  const sig = JSON.stringify([platforms, Array.from(state.platforms).sort(), Array.from(state.excludedPlatforms).sort()]);
  if (sig === lastPlatSig) return;
  lastPlatSig = sig;
  const host = document.getElementById('platformFacets');
  if (!platforms.length) {
    host.innerHTML = '<span class="facet-count">–</span>';
    return;
  }
  host.innerHTML = platforms.map(p => {
    const excluded = state.excludedPlatforms.has(p.id);
    return `
    <div class="plat-row ${excluded ? 'is-excluded' : ''}">
      <label class="facet-check">
        <span class="facet-check-left">
          <input type="checkbox" data-plat="${esc(p.id)}" ${state.platforms.has(p.id) ? 'checked' : ''} />
          <span class="p-dot" style="background:${platColor(p.id)};"></span>
          <span>${esc(p.id)}</span>
        </span>
        <span class="facet-count">${fmtNum(p.count)}</span>
      </label>
      <button type="button" class="plat-excl-btn ${excluded ? 'active' : ''}" data-plat-excl="${esc(p.id)}" title="${excluded ? 'Ausschluss aufheben' : esc(p.id) + ' ausschließen'}" aria-label="${esc(p.id)} ausschließen" aria-pressed="${excluded}">−</button>
    </div>
  `;
  }).join('');
  host.querySelectorAll('[data-plat]').forEach(el => {
    el.addEventListener('change', () => {
      if (el.checked) {
        state.platforms.add(el.dataset.plat);
        state.excludedPlatforms.delete(el.dataset.plat);
      } else {
        state.platforms.delete(el.dataset.plat);
      }
      state.offset = 0;
      lastPlatSig = '';
      runQuery();
    });
  });
  host.querySelectorAll('[data-plat-excl]').forEach(btn => {
    btn.addEventListener('click', () => {
      const pid = btn.dataset.platExcl;
      if (state.excludedPlatforms.has(pid)) state.excludedPlatforms.delete(pid);
      else {
        state.excludedPlatforms.add(pid);
        state.platforms.delete(pid);
      }
      state.offset = 0;
      lastPlatSig = '';
      runQuery();
    });
  });
}

function renderStreamerOptions(streamers) {
  if (streamers) cachedStreamers = streamers;
  const q = document.getElementById('streamerFilterInput').value.trim().toLowerCase();
  const host = document.getElementById('streamerSelect');
  const filtered = cachedStreamers.filter(s => !q || matchesName(q, [s.name, s.key, s.topic_id, ...s.aliases]));
  const selected = state.streamers;
  document.getElementById('clearStreamers').hidden = !selected.size;
  const sig = JSON.stringify([[...selected], filtered.map(s => [s.id, s.name, s.count])]);
  if (sig === lastStreamerSig) return;
  lastStreamerSig = sig;
  const focused = document.activeElement?.dataset.streamerId;
  const scroll = host.scrollTop;
  host.innerHTML = filtered.map(s => `
    <label class="facet-check">
      <input type="checkbox" data-streamer-id="${esc(s.id)}" ${selected.has(s.id) ? 'checked' : ''}>
      <span>${esc(s.name)} <small>${s.topic_id ? '#' + s.topic_id : 'Ohne Topic'}</small></span>
      <span class="facet-count">${fmtNum(s.count)}</span>
    </label>`).join('') || '<span class="facet-count">Keine passenden Streamer</span>';
  if (focused) Array.from(host.querySelectorAll('input')).find(el => el.dataset.streamerId === focused)?.focus({preventScroll:true});
  host.scrollTop = scroll;
}

function setStreamers(ids) {
  state.streamers = new Set(ids);
  state.topicId = state.topicName = '';
  state.offset = 0;
  runQuery();
}

function renderHistogram(months) {
  const panel = document.getElementById('histPanel');
  if (!Array.isArray(months) || !months.length) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;
  const max = Math.max(...months.map(m => m.count), 1);
  const years = Array.from(new Set(months.map(m => m.key.slice(0, 4))));
  document.getElementById('histYear').textContent = years.length === 1 ? years[0] : `${years[0]}–${years[years.length - 1]}`;
  document.getElementById('histNote').textContent = state.month || 'Alle';
  const bars = document.getElementById('histBars');
  bars.innerHTML = months.map(m => {
    const px = Math.max(4, Math.round((m.count / max) * 36));
    const active = state.month === m.key ? 'active' : '';
    return `
      <div class="hist-col ${active}" data-month="${esc(m.key)}" title="${esc(m.key)}: ${fmtNum(m.count)}">
        <div class="hist-bar-track"><div class="hist-bar" style="height:${px}px;"></div></div>
        <span class="hist-label">${esc(m.label)}</span>
      </div>`;
  }).join('');
  bars.querySelectorAll('[data-month]').forEach(el => {
    el.addEventListener('click', () => {
      state.month = state.month === el.dataset.month ? '' : el.dataset.month;
      state.offset = 0;
      runQuery();
    });
  });
}

function profileUrl(s) {
  const identity = s.streamer_id || s.id || (s.topic_id ? 'topic:' + s.topic_id : 'user:' + s.key);
  return '?' + new URLSearchParams({profile: identity});
}

let calendarMonth = '';
function markStreamerSeen(s) {
  const idx = savedStreamerIndex(s);
  if (idx < 0) return;
  const entry = favorites.streamers[idx];
  const nextDate = s.last_date || s.last_recording || entry.seen_date || '';
  const nextCount = typeof s.count === 'number' ? s.count : entry.seen_count;
  if (entry.seen_date !== nextDate || entry.seen_count !== nextCount) {
    entry.seen_date = nextDate;
    entry.seen_count = nextCount;
    saveFavorites();
  }
}

function toggleStreamerFavorite(s) {
  const index = savedStreamerIndex(s);
  if (index >= 0) {
    favorites.streamers.splice(index, 1);
    saveFavorites();
    showSearchToast('Streamer aus Merkliste entfernt.');
    return false;
  }
  favorites.streamers.push({
    id: s.id || (s.topic_id ? 'topic:' + s.topic_id : 'user:' + s.key),
    key: s.key,
    name: s.name,
    topic_id: s.topic_id || 0,
    aliases: s.aliases || [],
    seen_date: s.last_date || s.last_recording || '',
    seen_count: Number(s.count || 0),
  });
  saveFavorites();
  showSearchToast('Streamer zur Merkliste hinzugefügt.');
  return true;
}

function hasNewForStreamer(s, saved) {
  if (!saved || !s) return false;
  if (saved.seen_date && s.last_date && s.last_date > saved.seen_date) return true;
  if (typeof saved.seen_count === 'number' && Number(s.count || 0) > saved.seen_count) return true;
  return false;
}

function renderProfile(profile) {
  const panel = document.getElementById('profilePanel');
  panel.hidden = !state.profile;
  if (!state.profile) return;
  if (!profile) {
    panel.innerHTML = '<div class="empty">Profil nicht gefunden. <a href="?mode=streamers">Alle Streamer</a></div>';
    return;
  }
  const p = profile;
  markStreamerSeen(p);
  const isFav = savedStreamerIndex(p) >= 0;
  document.title = p.name + ' · RippersArchiv';
  const rss = p.topic_id ? basePrefix + '/feed/' + p.topic_id + '.xml'
    : filterFeedApi + '?' + new URLSearchParams({profile: p.id});
  const dates = [p.first_recording, p.last_recording].filter(Boolean).map(formatDate);
  const metrics = [['VODs', fmtNum(p.count)], ['Gesamtdauer', fmtDurAvg(p.duration_sec)],
    ['Speicher', fmtSize(p.size_mb)], ['Aufnahmen', [...new Set(dates)].join(' – ') || '–']];
  panel.innerHTML = `
    <div class="profile-summary">
      <a class="profile-back" href="?mode=streamers">← Alle Streamer</a>
      <div class="profile-name"><span class="spot-avatar">${esc(p.name.replace(/^@/, '').slice(0, 1).toUpperCase())}</span>
        <h1>${esc(p.name)}</h1><span class="facet-count">${p.topic_id ? '#' + p.topic_id : 'Ohne Topic'}</span>
      </div>
      ${p.aliases.length ? `<div class="profile-aliases">${p.aliases.map(esc).join(' · ')}</div>` : ''}
      <dl>${metrics.map(([label, value]) => `<div><dt>${label}</dt><dd>${esc(value)}</dd></div>`).join('')}</dl>
      <div class="chip-grid">${Object.entries(p.platform_counts).map(([platform, count]) => {
        const platLow = platform.toLowerCase();
        const active = state.platforms.has(platLow);
        return `<button type="button" class="tag profile-plat-btn ${active ? 'active' : ''}" data-profile-plat="${esc(platLow)}" aria-pressed="${active}"><i class="p-dot" style="background:${platColor(platform)}"></i>${esc(platform)} · ${fmtNum(count)}</button>`;
      }).join('')}</div>
      <div class="profile-links">
        <button type="button" class="pill-btn ${isFav ? 'is-fav' : ''}" id="profileFavBtn" aria-pressed="${isFav}">${isFav ? '★ Gemerkt' : '☆ Merken'}</button>
        <button type="button" class="pill-btn" id="profileCopyBtn">Profil-Link kopieren</button>
        ${p.topic_id ? `<a class="pill-btn pill-cyan" href="${esc(p.topic_url)}" target="_blank" rel="noopener">Telegram ↗</a>` : ''}
        <a class="pill-btn" href="${esc(rss)}" target="_blank" rel="noopener">Profil-RSS ↗</a>
        <a class="pill-btn" href="?">Gesamtes Archiv</a>
      </div>
    </div>
    <div id="profileCalendar"></div>`;
  panel.querySelector('#profileFavBtn')?.addEventListener('click', () => {
    toggleStreamerFavorite(p);
    renderProfile(p);
  });
  panel.querySelector('#profileCopyBtn')?.addEventListener('click', async () => {
    try {
      const shareUrl = new URL(profileUrl(p), window.location.href).href;
      await navigator.clipboard.writeText(shareUrl);
      showSearchToast('Profil-Link kopiert.');
    } catch (_) {
      showSearchToast('Kopieren fehlgeschlagen.');
    }
  });
  panel.querySelectorAll('[data-profile-plat]').forEach(btn => {
    btn.addEventListener('click', () => {
      const plat = btn.dataset.profilePlat;
      if (state.platforms.has(plat)) state.platforms.delete(plat);
      else {
        state.platforms.add(plat);
        state.excludedPlatforms.delete(plat);
      }
      state.offset = 0;
      lastPlatSig = '';
      runQuery();
    });
  });
  renderCalendar(p.activity);
}

function formatDate(iso) {
  return iso.split('-').reverse().join('.');
}

function renderCalendar(activity) {
  const host = document.getElementById('profileCalendar');
  const months = [...new Set(Object.keys(activity).map(day => day.slice(0, 7)))].sort();
  if (!months.length) {
    host.innerHTML = '<span class="facet-count">Noch keine Aufnahmedaten</span>';
    return;
  }
  if (!months.includes(calendarMonth)) {
    const requested = state.dateFrom.slice(0, 7) || state.month;
    calendarMonth = months.includes(requested) ? requested : months.at(-1);
  }
  const [year, month] = calendarMonth.split('-').map(Number);
  const start = (new Date(year, month - 1, 1).getDay() + 6) % 7;
  const length = new Date(year, month, 0).getDate();
  const index = months.indexOf(calendarMonth);
  host.innerHTML = `
    <div class="calendar-head">
      <button class="link-reset" type="button" aria-label="Voriger aktiver Monat" data-step="-1" ${index === 0 ? 'disabled' : ''}>‹</button>
      <select aria-label="Aufnahmemonat" class="select-sm">${months.map(m =>
        `<option value="${m}" ${m === calendarMonth ? 'selected' : ''}>${new Date(m + '-01T12:00:00').toLocaleDateString('de-DE', {year:'numeric', month:'long'})}</option>`).join('')}</select>
      <button class="link-reset" type="button" aria-label="Nächster aktiver Monat" data-step="1" ${index === months.length - 1 ? 'disabled' : ''}>›</button>
    </div>
    <div class="calendar-days">
      ${['Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So'].map(day => `<span>${day}</span>`).join('')}
      ${'<span></span>'.repeat(start)}
      ${Array.from({length}, (_, i) => {
        const day = calendarMonth + '-' + String(i + 1).padStart(2, '0');
        const n = activity[day];
        if (!n) return `<span>${i + 1}</span>`;
        const selected = state.dateMode === 'recorded' && day === state.dateFrom && day === state.dateTo;
        const label = formatDate(day) + ' · ' + fmtNum(n) + (n === 1 ? ' VOD' : ' VODs');
        return `<button data-day="${day}" class="level-${Math.min(n, 3)}" type="button" title="${label}" aria-label="${label}" aria-pressed="${selected}">${i + 1}</button>`;
      }).join('')}
    </div><span class="facet-count">Aufnahmetag zum Filtern wählen</span>`;
  host.querySelector('select').onchange = e => { calendarMonth = e.target.value; renderCalendar(activity); };
  host.querySelectorAll('[data-step]').forEach(btn => btn.onclick = () => {
    calendarMonth = months[index + Number(btn.dataset.step)];
    renderCalendar(activity);
  });
  host.querySelectorAll('[data-day]').forEach(btn => btn.onclick = () => {
    const day = btn.getAttribute('aria-pressed') === 'true' ? '' : btn.dataset.day;
    state.dateMode = 'recorded';
    state.month = '';
    state.dateFrom = state.dateTo = day;
    document.getElementById('dateFrom').value = document.getElementById('dateTo').value = day;
    syncChipGroup('#dateModeChips', 'datemode', state.dateMode);
    syncChipGroup('#dateQuickChips', 'range', day ? '' : 'all');
    state.offset = 0;
    runQuery();
  });
}

function renderSpotlight(spot) {
  const box = document.getElementById('spotlight');
  if (!spot) {
    box.classList.remove('show');
    box.innerHTML = '';
    return;
  }
  const cleanName = String(spot.name || '?').replace(/^@/, '');
  const initial = (cleanName.charAt(0) || '?').toUpperCase();
  const meta = [`${fmtNum(spot.count)} VODs`, fmtSize(spot.size_mb)];
  if (spot.last_date) meta.push(spot.last_date);
  box.classList.add('show');
  box.innerHTML = `
    <div class="spot-left">
      <div class="spot-avatar">${esc(initial)}</div>
      <div style="min-width:0;">
        <div class="spot-name">${esc(spot.name)}</div>
        <div class="spot-meta">${esc(meta.filter(Boolean).join(' · '))}</div>
      </div>
    </div>
    <div class="spot-actions">
      <button type="button" class="pill-btn" data-spot-filter="${esc(spot.id)}">Filtern</button>
      <a class="pill-btn" href="${profileUrl(spot)}">Profil</a>
      ${spot.topic_id > 0 ? `<a class="pill-btn" href="${esc(basePrefix + '/feed/' + spot.topic_id + '.xml')}" target="_blank" rel="noopener">RSS ↗</a>` : ''}
      ${spot.topic_id > 0 ? `<a class="btn-open" href="${esc(spot.topic_url)}" target="_blank" rel="noopener">Telegram ↗</a>` : ''}
    </div>
  `;
  box.querySelector('[data-spot-filter]')?.addEventListener('click', e => {
    setStreamers([e.currentTarget.dataset.spotFilter]);
  });
}

function renderActiveChips() {
  const chips = [];
  if (state.q) chips.push([state.q, () => { state.q = ''; document.getElementById('qInput').value = ''; }]);
  state.platforms.forEach(p => chips.push([p, () => { state.platforms.delete(p); lastPlatSig = ''; }]));
  state.excludedPlatforms.forEach(p => chips.push([`Ohne: ${p}`, () => { state.excludedPlatforms.delete(p); lastPlatSig = ''; }, 'chip-excl']));
  if (state.topicId) chips.push([`Topic: ${state.topicName || 'Unbekannt'}`, () => { state.topicId = ''; state.topicName = ''; }]);
  state.streamers.forEach(id => {
    const s = cachedStreamers.find(row => row.id === id);
    const label = s ? s.name + (s.topic_id ? ' #' + s.topic_id : ' · Ohne Topic') : id;
    chips.push([label, () => state.streamers.delete(id)]);
  });
  if (state.source !== 'all') chips.push([state.source, () => { state.source = 'all'; syncChipGroup('#sourceChips', 'source', 'all'); }]);
  if (state.dateMode !== 'recorded') chips.push(['Upload-Datum', () => { state.dateMode = 'recorded'; syncChipGroup('#dateModeChips', 'datemode', 'recorded'); }]);
  if (state.month) chips.push([state.month, () => { state.month = ''; }]);
  if (state.dateFrom || state.dateTo) chips.push([`${state.dateFrom || '…'} – ${state.dateTo || '…'}`, () => {
    state.dateFrom = ''; state.dateTo = '';
    document.getElementById('dateFrom').value = '';
    document.getElementById('dateTo').value = '';
    syncChipGroup('#dateQuickChips', 'range', 'all');
  }]);
  if (state.dur !== 'all') chips.push([`Dauer: ${document.querySelector('#durChips .active')?.firstChild.textContent || state.dur}`, () => { state.dur = 'all'; syncChipGroup('#durChips', 'dur', 'all'); }]);
  if (state.size !== 'all') chips.push([`Größe: ${document.querySelector('#sizeChips .active')?.firstChild.textContent || state.size}`, () => { state.size = 'all'; syncChipGroup('#sizeChips', 'size', 'all'); }]);
  if (state.unwatchedOnly) chips.push(['Nur ungesehene', () => {
    state.unwatchedOnly = false;
    const cb = document.getElementById('unwatchedOnly');
    if (cb) cb.checked = false;
  }]);
  for (const field of filterFields) {
    if (!field.value) continue;
    const label = field.selectedOptions ? (field.selectedOptions[0]?.dataset.label || field.selectedOptions[0]?.textContent)
      : (field.id === 'min_minutes' ? 'Ab ' : 'Bis ') + field.value + ' min';
    chips.push([label, () => { field.value = ''; }]);
  }

  const host = document.getElementById('activeChips');
  host.innerHTML = chips.map((c, i) => `<span class="active-chip ${c[2] || ''}">${esc(c[0])}<button type="button" data-rm="${i}">×</button></span>`).join('');
  host.querySelectorAll('[data-rm]').forEach(btn => {
    btn.addEventListener('click', () => {
      chips[Number(btn.dataset.rm)][1]();
      state.offset = 0;
      runQuery();
    });
  });
}

function savedStreamerIndex(s) {
  return favorites.streamers.findIndex(f => s.topic_id ? f.topic_id === s.topic_id : !f.topic_id && f.key === s.key);
}

function renderStreamers(data) {
  document.getElementById('histPanel').hidden = true;
  renderSpotlight(null);
  document.getElementById('pager').hidden = true;
  renderKpis(data.archive, data.channel);
  const rows = data.results || [];
  rows.forEach(s => { if (s.id) cachedDirectoryMap.set(s.id, s); });
  document.getElementById('resultCount').innerHTML = `<strong>${fmtNum(data.total ?? rows.length)}</strong> Streamer`;
  const host = document.getElementById('resultsHost');
  if (!rows.length) {
    host.innerHTML = '<div class="empty">Keine Treffer</div>';
    return;
  }
  host.innerHTML = '<div class="streamers-grid">' + rows.map((s, index) => {
    const cleanName = String(s.name || '?').replace(/^@/, '');
    const initial = (cleanName.charAt(0) || '?').toUpperCase();
    const savedIdx = savedStreamerIndex(s);
    const saved = savedIdx >= 0;
    const isNew = saved && hasNewForStreamer(s, favorites.streamers[savedIdx]);
    const meta = [`${fmtNum(s.count)} VODs`];
    if (s.duration_sec) meta.push(fmtDurAvg(s.duration_sec));
    if (Number(s.size_mb || 0) > 0) meta.push(fmtSize(s.size_mb));
    if (s.last_date) meta.push((data.date_mode === 'uploaded' ? 'Upload ' : 'Aufnahme ') + s.last_date);
    meta.push(s.topic_id ? '#' + s.topic_id : 'Ohne Topic');
    const plats = (s.platforms || []).map(p =>
      `<span class="tag tag-plat"><span class="p-dot" style="background:${platColor(p)};"></span>${esc(p)}</span>`
    ).join(' ');
    const aliases = (s.aliases || []).map(a => `<span class="tag">${esc(a)}</span>`).join(' ');
    return `
      <article class="streamer-card">
        <div class="spot-left">
          <div class="spot-avatar">${esc(initial)}</div>
          <div style="min-width:0;">
            <div class="spot-name">${highlight(s.name, state.q)} ${isNew ? '<span class="tag tag-new">Neu</span>' : ''}</div>
            <div class="spot-meta">${esc(meta.filter(Boolean).join(' · '))}</div>
            ${(plats || aliases) ? `<div class="vod-badges" style="margin-top:4px;margin-bottom:0;">${plats}${plats && aliases ? ' ' : ''}${aliases}</div>` : ''}
          </div>
        </div>
        <div class="spot-actions">
          <button type="button" class="btn-fav ${saved ? 'is-fav' : ''}" data-save-streamer="${index}" aria-pressed="${saved}" aria-label="Streamer merken">${saved ? '★' : '☆'}</button>
          <a class="pill-btn pill-cyan" href="${profileUrl(s)}">Profil</a>
          ${s.count ? `<button type="button" class="pill-btn" data-streamer-filter="${index}">VODs anzeigen</button>` : ''}
          ${s.topic_id > 0 ? `<a class="pill-btn" href="${esc(basePrefix + '/feed/' + s.topic_id + '.xml')}" target="_blank" rel="noopener">RSS ↗</a>` : ''}
          ${s.topic_id > 0 ? `<a class="btn-open" href="${esc(s.topic_url)}" target="_blank" rel="noopener">Telegram ↗</a>` : ''}
        </div>
      </article>`;
  }).join('') + '</div>';

  host.querySelectorAll('[data-save-streamer]').forEach(btn => {
    btn.addEventListener('click', () => {
      toggleStreamerFavorite(rows[Number(btn.dataset.saveStreamer)]);
      renderStreamers(data);
    });
  });
  host.querySelectorAll('[data-streamer-filter]').forEach(btn => {
    btn.addEventListener('click', () => {
      const s = rows[Number(btn.dataset.streamerFilter)];
      markStreamerSeen(s);
      openStreamer(s);
    });
  });
}

function renderStatsShell(subHtml) {
  document.getElementById('histPanel').hidden = true;
  renderSpotlight(null);
  document.getElementById('pager').hidden = true;
  const host = document.getElementById('resultsHost');
  host.innerHTML = `
    <div class="sub-tabs" id="statsSubTabs">
      <button type="button" class="sub-tab ${state.statsTab === 'overview' ? 'active' : ''}" data-stab="overview">Übersicht</button>
      <button type="button" class="sub-tab ${state.statsTab === 'unmapped' ? 'active' : ''}" data-stab="unmapped">Ohne Topic</button>
    </div>
    <div id="statsBody">${subHtml}</div>
  `;
  host.querySelectorAll('[data-stab]').forEach(btn => {
    btn.addEventListener('click', () => {
      state.statsTab = btn.dataset.stab;
      runQuery();
    });
  });
}

function renderStatsOverview(data) {
  const a = data.archive || {};
  renderKpis(a, null);
  document.getElementById('resultCount').innerHTML = `<strong>${fmtNum(a.total_vods)}</strong> VODs`;
  const maxP = Math.max(...(data.platforms || []).map(x => x.count), 1);
  const maxS = Math.max(...(data.sources || []).map(x => x.count), 1);
  const maxM = Math.max(...(data.months || []).map(x => x.count), 1);
  const multiPct = a.total_vods ? Math.round((Number(a.multi_count || 0) / a.total_vods) * 100) : 0;

  const body = `
    <div class="stats-kpis">
      <div class="stat-card"><div class="stat-val">${fmtNum(a.total_vods)}</div><div class="stat-lbl">VODs</div></div>
      <div class="stat-card"><div class="stat-val">${fmtSizeGb(a.total_size_gb) || '0 GB'}</div><div class="stat-lbl">Volumen</div></div>
      <div class="stat-card"><div class="stat-val">${esc(fmtSize(a.avg_size_mb))} · ${esc(fmtDurAvg(a.avg_duration_sec))}</div><div class="stat-lbl">Ø Größe · Dauer</div></div>
      <div class="stat-card"><div class="stat-val">${multiPct}% · ${fmtNum(a.unmapped_count)}</div><div class="stat-lbl">Mehrteiler · Ohne Topic</div></div>
    </div>
    <div class="panel" style="margin-bottom:10px;">
      <div class="hist-head"><span class="facet-title">Verlauf</span><span class="facet-count">${esc(data.date_mode === 'uploaded' ? 'Upload' : 'Aufnahme')}</span></div>
      <div class="hist-bars" style="height:64px;">
        ${(data.months || []).map(m => {
          const px = Math.max(4, Math.round((m.count / maxM) * 44));
          return `<div class="hist-col" data-stat-month="${esc(m.key)}" title="${esc(m.key)}: ${fmtNum(m.count)} · ${fmtSizeGb(m.size_gb)}">
            <div class="hist-bar-track"><div class="hist-bar" style="height:${px}px;"></div></div>
            <span class="hist-label">${esc(m.label)}</span>
          </div>`;
        }).join('')}
      </div>
    </div>
    <div class="stats-two">
      <div class="panel">
        <div class="hist-head"><span class="facet-title">Plattformen</span></div>
        <div class="bar-list">
          ${(data.platforms || []).map(p => `
            <div class="bar-row">
              <span style="text-transform:uppercase;font-weight:600;">${esc(p.id)}</span>
              <div class="bar-track"><div class="bar-fill" style="width:${Math.max(2, Math.round((p.count / maxP) * 100))}%;background:${platColor(p.id)};"></div></div>
              <span class="bar-meta">${fmtNum(p.count)} · ${fmtSizeGb(p.size_gb)}</span>
            </div>`).join('')}
        </div>
      </div>
      <div class="panel">
        <div class="hist-head"><span class="facet-title">Quellen</span></div>
        <div class="bar-list">
          ${(data.sources || []).map(s => `
            <div class="bar-row">
              <span style="font-weight:600;">${esc(s.id === 'streamrecorder' ? 'SR' : s.id === 'manual' ? 'MANUELL' : s.id.toUpperCase())}</span>
              <div class="bar-track"><div class="bar-fill" style="width:${Math.max(s.count ? 2 : 0, Math.round((s.count / maxS) * 100))}%;background:${s.id === 'streamrecorder' ? 'var(--cyan)' : s.id === 'rss' ? 'var(--emerald)' : s.id === 'legacy' ? 'var(--amber)' : s.id === 'manual' ? 'var(--violet)' : 'var(--muted)'};"></div></div>
              <span class="bar-meta">${fmtNum(s.count)} · ${fmtSizeGb(s.size_gb)}</span>
            </div>`).join('')}
        </div>
      </div>
    </div>
    <div class="table-wrap">
      <table>
        <thead><tr><th>Streamer</th><th>VODs</th><th>Volumen</th><th>Mehrteiler</th><th>Zuletzt</th><th></th></tr></thead>
        <tbody>
          ${(data.top_streamers || []).map(s => `
            <tr>
              <td><strong>${esc(s.name)}</strong>${s.topic_id ? ` <span class="facet-count">#${s.topic_id}</span>` : ''}</td>
              <td>${fmtNum(s.count)}</td>
              <td>${esc(fmtSizeGb(s.size_gb) || fmtSize(s.size_mb))}</td>
              <td>${fmtNum(s.multi_count)}</td>
              <td style="font-family:'JetBrains Mono',monospace;">${esc(s.last_date || '–')}</td>
              <td><div class="row-actions"><a class="pill-btn pill-cyan" href="${profileUrl(s)}">Profil</a><button type="button" class="pill-btn" data-stat-streamer="${esc(s.id || s.key)}">VODs →</button></div></td>
            </tr>`).join('')}
        </tbody>
      </table>
    </div>
  `;
  renderStatsShell(body);
  document.querySelectorAll('[data-stat-month]').forEach(el => {
    el.addEventListener('click', () => {
      state.month = el.dataset.statMonth;
      setMode('all', true);
    });
  });
  document.querySelectorAll('[data-stat-streamer]').forEach(btn => {
    btn.addEventListener('click', () => {
      state.streamers = new Set([btn.dataset.statStreamer]);
      state.topicId = state.topicName = '';
      setMode('all', true);
    });
  });
}

function renderStatsUnmapped(data) {
  document.getElementById('resultCount').innerHTML = `<strong>${fmtNum(data.total_unmapped_vods)}</strong> VODs · ${fmtNum(data.unique_streamers)} Streamer`;
  const rows = data.results || [];
  const body = !rows.length ? '<div class="empty">Keine ungemappten VODs</div>' : `
    <div class="table-wrap">
      <table>
        <thead><tr><th>Streamer</th><th>VODs</th><th>Größe</th><th>Plattform</th><th>Vorschlag</th></tr></thead>
        <tbody>
          ${rows.map(r => {
            const sug = r.suggested_topic;
            return `<tr>
              <td><a href="${esc(r.sample_url)}" target="_blank" rel="noopener" style="color:var(--text);text-decoration:none;font-weight:600;">${esc(r.name)}</a></td>
              <td>${fmtNum(r.count)}</td>
              <td>${esc(fmtSize(r.size_mb))}</td>
              <td>${(r.platforms || []).map(p => `<span class="tag tag-plat">${esc(p)}</span>`).join(' ')}</td>
              <td>${sug ? `<a class="tag tag-topic" href="${esc(sug.topic_url)}" target="_blank" rel="noopener"># ${esc(sug.display_name)}</a>` : '–'}</td>
            </tr>`;
          }).join('')}
        </tbody>
      </table>
    </div>`;
  renderStatsShell(body);
}

function renderPager(total, shownCount, hasMore) {
  const pager = document.getElementById('pager');
  if (!shownCount) {
    pager.hidden = true;
    return;
  }
  pager.hidden = false;
  const from = state.offset + 1;
  const to = state.offset + shownCount;
  document.getElementById('pagerInfo').textContent = `${fmtNum(from)}–${fmtNum(to)} / ${fmtNum(total)}`;
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const curPage = Math.floor(state.offset / pageSize) + 1;
  document.getElementById('prevPageBtn').disabled = curPage <= 1;
  document.getElementById('nextPageBtn').disabled = !hasMore && curPage >= totalPages;

  const pagesHost = document.getElementById('pagerPages');
  if (!pagesHost) return;
  const pages = new Set([1, totalPages, curPage - 1, curPage, curPage + 1]);
  const sorted = Array.from(pages).filter(p => p >= 1 && p <= totalPages).sort((a, b) => a - b);
  let htmlOut = '';
  let prev = 0;
  for (const p of sorted) {
    if (prev && p - prev > 1) htmlOut += '<span class="page-dots">…</span>';
    htmlOut += `<button type="button" class="page-btn ${p === curPage ? 'active' : ''}" data-page="${p}">${p}</button>`;
    prev = p;
  }
  pagesHost.innerHTML = htmlOut;
  pagesHost.querySelectorAll('[data-page]').forEach(btn => {
    btn.addEventListener('click', () => {
      const targetPage = Number(btn.dataset.page || 1);
      state.offset = Math.max(0, (targetPage - 1) * pageSize);
      runQuery();
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });
  });
}

const saveFilterBtn = document.getElementById('saveFilterBtn');
const saveFilterPopover = document.getElementById('saveFilterPopover');
const saveFilterForm = document.getElementById('saveFilterForm');
const saveFilterName = document.getElementById('saveFilterName');

function toggleSaveFilterPopover(open) {
  if (!saveFilterPopover || !saveFilterBtn) return;
  saveFilterPopover.hidden = !open;
  saveFilterBtn.setAttribute('aria-expanded', String(open));
  if (open) {
    const suggested = state.q || state.topicName || cachedStreamers.find(s => state.streamers.has(s.id))?.name || 'Meine Suche';
    saveFilterName.value = suggested;
    saveFilterName.focus();
    saveFilterName.select?.();
  }
}

saveFilterBtn?.addEventListener('click', () => {
  const params = currentFilterParams().toString();
  if (favorites.filters.some(f => f.params === params)) return showSearchToast('Filter bereits gemerkt.');
  toggleSaveFilterPopover(saveFilterPopover.hidden);
});
document.getElementById('cancelSaveFilter')?.addEventListener('click', () => toggleSaveFilterPopover(false));
saveFilterForm?.addEventListener('submit', e => {
  e.preventDefault();
  const params = currentFilterParams().toString();
  const name = saveFilterName.value.trim();
  if (!name) return;
  if (!favorites.filters.some(f => f.params === params)) {
    favorites.filters.push({ name, params });
    saveFavorites();
    showSearchToast('Filter in der Merkliste gespeichert.');
  }
  toggleSaveFilterPopover(false);
});
document.addEventListener('click', e => {
  if (saveFilterPopover && !saveFilterPopover.hidden && !e.target.closest('.save-filter-wrap')) {
    toggleSaveFilterPopover(false);
  }
});

function buildBackupPayload() {
  return {
    schema_version: 1,
    exported_at: new Date().toISOString(),
    favorites,
    watched,
    settings: preferences,
  };
}

function importBackupData(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new Error('Ungültiges Backup-Format.');
  }
  let added = 0;
  if (raw.favorites && typeof raw.favorites === 'object') {
    if (raw.favorites.vods && typeof raw.favorites.vods === 'object' && !Array.isArray(raw.favorites.vods)) {
      for (const [key, vod] of Object.entries(raw.favorites.vods)) {
        if (vod && typeof vod === 'object' && !favorites.vods[key]) {
          favorites.vods[key] = vod;
          added += 1;
        }
      }
    }
    if (Array.isArray(raw.favorites.streamers)) {
      for (const s of raw.favorites.streamers) {
        if (s && s.key && savedStreamerIndex(s) < 0) {
          favorites.streamers.push(s);
          added += 1;
        }
      }
    }
    if (Array.isArray(raw.favorites.filters)) {
      for (const f of raw.favorites.filters) {
        if (f && typeof f.name === 'string' && typeof f.params === 'string'
          && !favorites.filters.some(existing => existing.params === f.params)) {
          favorites.filters.push({ name: f.name, params: f.params });
          added += 1;
        }
      }
    }
    saveFavorites();
  }
  if (raw.watched && typeof raw.watched === 'object' && !Array.isArray(raw.watched)) {
    for (const [key, item] of Object.entries(raw.watched)) {
      if (item && typeof item === 'object') {
        const prev = watched[key];
        if (!prev || Number(item.watched_at || 0) > Number(prev.watched_at || 0)) {
          watched[key] = item;
          if (!prev) added += 1;
        }
      }
    }
    saveWatched();
  }
  if (raw.settings && typeof raw.settings === 'object' && !Array.isArray(raw.settings)) {
    for (const key of ['pageSize', 'sort', 'streamerSort', 'view', 'historyEnabled', 'collapsedGroups']) {
      if (key in raw.settings) preferences[key] = raw.settings[key];
    }
    if (Array.isArray(raw.settings.history) && preferences.historyEnabled !== false) {
      preferences.history = raw.settings.history.filter(q => typeof q === 'string').slice(0, 10);
    }
    try {
      localStorage.setItem(settingsKey, JSON.stringify(preferences));
    } catch (_) {}
    historyEnabled.checked = preferences.historyEnabled !== false;
    applyCollapsedGroups();
  }
  return added;
}

document.getElementById('exportBackupBtn')?.addEventListener('click', () => {
  const payload = JSON.stringify(buildBackupPayload(), null, 2);
  const blob = new Blob([payload], { type: 'application/json' });
  const a = document.createElement('a');
  const url = URL.createObjectURL(blob);
  a.href = url;
  a.download = `rippersarchiv-backup-${shiftDaysIso(0)}.json`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  showSearchToast('Backup heruntergeladen.');
});

document.getElementById('importBackupBtn')?.addEventListener('click', () => {
  document.getElementById('importBackupInput')?.click();
});

document.getElementById('importBackupInput')?.addEventListener('change', async e => {
  const file = e.target.files?.[0];
  e.target.value = '';
  if (!file) return;
  try {
    const text = await file.text();
    const added = importBackupData(JSON.parse(text));
    showSearchToast(`Backup importiert (${fmtNum(added)} neue Einträge).`);
    if (state.mode === 'favorites') renderFavoritesMode();
  } catch (err) {
    showSearchToast(`Import fehlgeschlagen: ${err.message}`);
  }
});

function matchesName(query, names) {
  const key = normKey(query);
  return names.some(name => String(name || '').toLowerCase().includes(query) ||
    (key && normKey(name).includes(key)));
}

function renderSavedLinks(q) {
  const host = document.getElementById('savedLinks');
  host.replaceChildren();
  if (state.favTab !== 'saved') return;
  for (const [label, entries] of [['Streamer', favorites.streamers], ['Filter', favorites.filters]]) {
    const group = document.createElement('div');
    group.className = 'active-chips';
    entries.forEach((entry, index) => {
      if (!matchesName(q, [entry.name, ...(entry.aliases || [])])) return;
      const chip = document.createElement('span');
      chip.className = 'active-chip';
      const link = document.createElement('a');
      link.href = entry.params ? '?' + entry.params : profileUrl(entry);
      link.textContent = entry.name;
      chip.append(link);
      if (!entry.params) {
        const sid = entry.id || (entry.topic_id ? 'topic:' + entry.topic_id : 'user:' + entry.key);
        const live = cachedDirectoryMap.get(sid);
        if (live && hasNewForStreamer(live, entry)) {
          const badge = document.createElement('span');
          badge.className = 'tag tag-new';
          badge.textContent = 'Neu';
          chip.append(badge);
        }
      }
      const remove = document.createElement('button');
      remove.textContent = '×';
      remove.setAttribute('aria-label', entry.name + ' entfernen');
      remove.onclick = () => {
        entries.splice(index, 1);
        saveFavorites();
        renderFavoritesMode();
      };
      chip.append(remove);
      group.append(chip);
    });
    if (group.childElementCount) {
      const title = document.createElement('h3');
      title.className = 'facet-title';
      title.textContent = label;
      host.append(title, group);
    }
  }
}

function renderFavoritesMode() {
  document.getElementById('histPanel').hidden = true;
  renderSpotlight(null);
  document.getElementById('pager').hidden = true;
  const q = state.q.trim().toLowerCase();
  const savedItems = Object.values(favorites.vods)
    .sort((a, b) => Number(b.saved_at || 0) - Number(a.saved_at || 0))
    .filter(v => matchesName(q, [v.title, v.streamer, v.topic_display_name, v.platform, ...(v.aliases || [])]));
  const watchedItems = Object.values(watched)
    .sort((a, b) => Number(b.watched_at || 0) - Number(a.watched_at || 0))
    .filter(v => matchesName(q, [v.title, v.streamer, v.topic_display_name, v.platform, ...(v.aliases || [])]));
  renderSavedLinks(q);

  const host = document.getElementById('resultsHost');
  const subNav = `
    <div class="sub-tabs" id="favSubTabs">
      <button type="button" class="sub-tab ${state.favTab === 'saved' ? 'active' : ''}" data-ftab="saved">Gespeichert (${fmtNum(savedItems.length)})</button>
      <button type="button" class="sub-tab ${state.favTab === 'watched' ? 'active' : ''}" data-ftab="watched">Zuletzt angesehen (${fmtNum(watchedItems.length)})</button>
    </div>`;

  if (state.favTab === 'watched') {
    document.getElementById('resultCount').innerHTML = `<strong>${fmtNum(watchedItems.length)}</strong> angesehene VODs`;
    const head = watchedItems.length
      ? `<div class="watched-head"><span class="facet-title">Wiedergabeverlauf</span><button type="button" class="link-reset" id="clearWatchedBtn">Verlauf leeren</button></div>`
      : '';
    host.innerHTML = subNav + head + '<div id="favListBody"></div>';
    if (watchedItems.length) {
      renderVodList(watchedItems, host.querySelector('#favListBody'));
      host.querySelector('#clearWatchedBtn')?.addEventListener('click', () => {
        watched = {};
        saveWatched();
        showSearchToast('Wiedergabeverlauf geleert.');
        renderFavoritesMode();
      });
    } else {
      host.querySelector('#favListBody').innerHTML = q
        ? '<div class="empty">Keine angesehenen VODs gefunden.</div>'
        : '<div class="empty">Geöffnete oder mit ✓ markierte VODs erscheinen hier.</div>';
    }
  } else {
    document.getElementById('resultCount').innerHTML = `<strong>${fmtNum(savedItems.length)}</strong> gemerkte VODs`;
    host.innerHTML = subNav + '<div id="favListBody"></div>';
    if (savedItems.length) renderVodList(savedItems, host.querySelector('#favListBody'));
    else host.querySelector('#favListBody').innerHTML = q
      ? '<div class="empty">Keine gemerkten VODs gefunden.</div>'
      : '<div class="empty">Mit ☆ kannst du VODs und Streamer merken.</div>';
  }

  host.querySelectorAll('[data-ftab]').forEach(btn => {
    btn.addEventListener('click', () => {
      state.favTab = btn.dataset.ftab;
      renderFavoritesMode();
    });
  });
}

function bindVodActions(container, vodMap, onRerender) {
  container.querySelectorAll('[data-toggle]').forEach(btn => {
    btn.addEventListener('click', () => {
      const k = btn.dataset.toggle;
      if (state.openDetails.has(k)) state.openDetails.delete(k);
      else state.openDetails.add(k);
      onRerender();
    });
  });

  container.querySelectorAll('[data-fav-key]').forEach(btn => {
    btn.addEventListener('click', () => {
      const v = vodMap.get(btn.dataset.favKey);
      if (!v) return;
      const nowFav = toggleVodFavorite(v);
      if (state.mode === 'favorites') return renderFavoritesMode();
      btn.classList.toggle('is-fav', nowFav);
      btn.title = nowFav ? 'Aus Merkliste entfernen' : 'In Merkliste speichern';
      btn.setAttribute('aria-pressed', String(nowFav));
      btn.textContent = nowFav ? '★' : '☆';
    });
  });

  container.querySelectorAll('[data-watched-key]').forEach(btn => {
    btn.addEventListener('click', () => {
      const v = vodMap.get(btn.dataset.watchedKey);
      if (!v) return;
      setVodWatched(v);
      if (state.mode === 'favorites') return renderFavoritesMode();
      if (lastVodsData) renderVods(lastVodsData);
      else onRerender();
    });
  });

  container.querySelectorAll('[data-vod-open-key]').forEach(link => {
    link.addEventListener('click', () => {
      const v = vodMap.get(link.dataset.vodOpenKey);
      if (!v || isWatched(v)) return;
      setVodWatched(v, true, true);
      if (state.mode === 'all' && lastVodsData) {
        if (state.unwatchedOnly) renderVods(lastVodsData);
        else {
          const card = link.closest('.vod-card, .grid-card, tr');
          card?.classList.add('is-watched');
          const wb = card?.querySelector('[data-watched-key]');
          if (wb) {
            wb.classList.add('is-watched');
            wb.setAttribute('aria-pressed', 'true');
            wb.title = 'Als ungesehen markieren';
          }
        }
      }
    });
  });

  container.querySelectorAll('[data-copy-url]').forEach(btn => {
    btn.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(btn.dataset.copyUrl);
        showSearchToast('Telegram-Link kopiert.');
      } catch (_) {}
    });
  });
}

function renderPartMiniLinks(v, key) {
  const pUrls = Array.isArray(v.part_urls) && v.part_urls.length ? v.part_urls : [v.url];
  if (pUrls.length <= 1) return '';
  return `<div class="table-parts">${pUrls.map((u, idx) =>
    `<a class="part-mini" href="${esc(u)}" target="_blank" rel="noopener" data-vod-open-key="${esc(key)}">T${idx + 1} ↗</a>`
  ).join('')}</div>`;
}

function renderVods(data) {
  lastVodsData = data;
  state.total = Number(data.total || 0);
  state.kbIndex = -1;
  renderKpis(data.archive, data.channel);
  renderPlatformFacets(data.facets?.platforms || []);
  renderFacetCounts(data.facets || {});
  renderProfile(data.profile);
  renderStreamerOptions(data.facets?.streamers || []);
  renderActiveChips();
  renderHistogram(data.facets?.months || []);
  renderSpotlight(data.spotlight);

  const rawRows = data.results || [];
  const rows = state.unwatchedOnly ? rawRows.filter(v => !isWatched(v)) : rawRows;
  const hiddenWatched = rawRows.length - rows.length;
  document.getElementById('resultCount').innerHTML = hiddenWatched > 0
    ? `<strong>${fmtNum(state.total)}</strong> Treffer <span class="facet-count">(${fmtNum(hiddenWatched)} gesehen ausgeblendet)</span>`
    : `<strong>${fmtNum(state.total)}</strong> Treffer`;

  if (!rawRows.length) {
    document.getElementById('pager').hidden = true;
    renderEmpty(data);
    return;
  }

  renderPager(state.total, rawRows.length, Boolean(data.has_more));

  const host = document.getElementById('resultsHost');
  if (!rows.length && state.unwatchedOnly) {
    host.innerHTML = `<div class="empty"><strong>Alle Treffer dieser Seite wurden bereits angesehen.</strong>
      <div class="empty-actions"><button type="button" class="pill-btn" id="showWatchedBtn">Gesehene wieder einblenden</button></div></div>`;
    host.querySelector('#showWatchedBtn')?.addEventListener('click', () => {
      state.unwatchedOnly = false;
      const cb = document.getElementById('unwatchedOnly');
      if (cb) cb.checked = false;
      syncUrl(true);
      renderVods(data);
    });
    return;
  }

  const q = state.q;
  const vodMap = new Map(rows.map(v => [vodKey(v), v]));

  if (state.view === 'table') {
    host.innerHTML = `
      <div class="table-wrap">
        <table>
          <thead><tr><th>Aufnahme / Upload</th><th>Streamer / Topic</th><th>Titel</th><th>Plattform</th><th>Dauer</th><th>Größe</th><th>Aktionen</th></tr></thead>
          <tbody>
            ${rows.map(v => {
              const key = vodKey(v);
              const isFav = Boolean(favorites.vods[key]);
              const seen = isWatched(v);
              return `
              <tr class="${seen ? 'is-watched' : ''}">
                <td style="font-family:'JetBrains Mono',monospace;white-space:nowrap;">${esc(v.date_rec || '–')}${uploadLabel(v) ? `<div class="facet-count">${esc(uploadLabel(v))}</div>` : ''}</td>
                <td>${streamerAndTopicTags(v, q)}</td>
                <td>
                  <div>${highlight(v.title, q)} ${v.parts > 1 ? `<span class="tag">${v.parts}T</span>` : ''} ${seen ? '<span class="tag tag-watched">✓</span>' : ''}</div>
                  ${renderPartMiniLinks(v, key)}
                </td>
                <td>${v.platform ? `<span class="tag tag-plat">${esc(v.platform)}</span>` : '–'}</td>
                <td style="white-space:nowrap;">${esc(v.duration || '–')}</td>
                <td style="white-space:nowrap;">${esc(fmtSize(v.size_mb))}</td>
                <td>
                  <div class="row-actions">
                    <button type="button" class="btn-watched ${seen ? 'is-watched' : ''}" data-watched-key="${esc(key)}" aria-pressed="${seen}" aria-label="${seen ? 'Als ungesehen markieren' : 'Als gesehen markieren'}" title="${seen ? 'Als ungesehen markieren' : 'Als gesehen markieren'}">✓</button>
                    <button type="button" class="btn-fav ${isFav ? 'is-fav' : ''}" data-fav-key="${esc(key)}" aria-pressed="${isFav}" aria-label="Merkliste umschalten" title="${isFav ? 'Aus Merkliste entfernen' : 'In Merkliste speichern'}">${isFav ? '★' : '☆'}</button>
                    <button type="button" class="btn-icon" data-copy-url="${esc(v.url)}" aria-label="Link kopieren" title="Link kopieren">🔗</button>
                    <a class="btn-open" href="${esc(v.url)}" target="_blank" rel="noopener" data-vod-open-key="${esc(key)}" aria-label="VOD öffnen">↗</a>
                  </div>
                </td>
              </tr>`;
            }).join('')}
          </tbody>
        </table>
      </div>`;
    bindVodActions(host, vodMap, () => renderVods(data));
    return;
  }

  if (state.view === 'grid') {
    host.innerHTML = '<div class="results-grid">' + rows.map(v => {
      const key = vodKey(v);
      const isFav = Boolean(favorites.vods[key]);
      const seen = isWatched(v);
      return `
      <article class="grid-card ${seen ? 'is-watched' : ''}">
        <div>
          <div class="grid-bar" style="background:linear-gradient(135deg, ${platColor(v.platform)}2e, #181a21);">
            <span>${esc((v.platform || 'vod').toUpperCase())}</span>
            <span>${esc(v.duration || '')}</span>
          </div>
          <div class="vod-badges" style="margin-top:7px;">
            ${streamerAndTopicTags(v, q)}
            ${srcTag(v.source)}
            ${v.parts > 1 ? `<span class="tag">${v.parts}T</span>` : ''}
            ${seen ? '<span class="tag tag-watched">✓ Gesehen</span>' : ''}
          </div>
          <div class="vod-title" style="font-size:12.5px;">${highlight(v.title, q)}</div>
          ${renderPartMiniLinks(v, key)}
        </div>
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;margin-top:4px;flex-wrap:wrap;">
          <span class="facet-count">${esc([v.date_rec ? 'Aufnahme: ' + v.date_rec : '', uploadLabel(v), fmtSize(v.size_mb)].filter(Boolean).join(' · '))}</span>
          <div class="row-actions">
            <button type="button" class="btn-watched ${seen ? 'is-watched' : ''}" data-watched-key="${esc(key)}" aria-pressed="${seen}" aria-label="${seen ? 'Als ungesehen markieren' : 'Als gesehen markieren'}" title="${seen ? 'Als ungesehen markieren' : 'Als gesehen markieren'}">✓</button>
            <button type="button" class="btn-fav ${isFav ? 'is-fav' : ''}" data-fav-key="${esc(key)}" aria-pressed="${isFav}" aria-label="Merkliste umschalten" title="${isFav ? 'Aus Merkliste entfernen' : 'In Merkliste speichern'}">${isFav ? '★' : '☆'}</button>
            <button type="button" class="btn-icon" data-copy-url="${esc(v.url)}" aria-label="Link kopieren" title="Link kopieren">🔗</button>
            <a class="btn-open" href="${esc(v.url)}" target="_blank" rel="noopener" data-vod-open-key="${esc(key)}" aria-label="VOD öffnen">↗</a>
          </div>
        </div>
      </article>`;
    }).join('') + '</div>';
    bindVodActions(host, vodMap, () => renderVods(data));
    return;
  }

  renderVodList(rows);
}

function renderVodList(rows, targetHost = null) {
  const host = targetHost || document.getElementById('resultsHost');
  const q = state.q;
  const vodMap = new Map(rows.map(v => [vodKey(v), v]));
  host.innerHTML = '<div class="results-list">' + rows.map(v => {
    const key = vodKey(v);
    const isOpen = state.openDetails.has(key);
    const isFav = Boolean(favorites.vods[key]);
    const seen = isWatched(v);
    const pUrls = Array.isArray(v.part_urls) && v.part_urls.length ? v.part_urls : [v.url];
    const partBtns = pUrls.map((u, idx) =>
      `<a class="pill-btn" href="${esc(u)}" target="_blank" rel="noopener" data-vod-open-key="${esc(key)}">Teil ${idx + 1} ↗</a>`
    ).join('');
    const aliasesTxt = Array.isArray(v.aliases) && v.aliases.length ? ` · ${v.aliases.slice(0, 3).join(', ')}` : '';
    return `
      <article class="vod-card ${seen ? 'is-watched' : ''}">
        <div class="vod-top">
          <div class="vod-info">
            <div class="vod-badges">
              ${v.platform ? `<span class="tag tag-plat"><span class="p-dot" style="background:${platColor(v.platform)};"></span>${esc(v.platform)}</span>` : ''}
              ${streamerAndTopicTags(v, q)}
              ${srcTag(v.source)}
              ${v.parts > 1 ? `<span class="tag">${v.parts}T</span>` : ''}
              ${seen ? '<span class="tag tag-watched">✓ Gesehen</span>' : ''}
            </div>
            <div class="vod-title">${highlight(v.title, q)}</div>
            <div class="vod-meta">
              <span>Aufnahme: ${esc(v.date_rec || '–')}</span>
              ${uploadLabel(v) ? `<span>·</span><span>${esc(uploadLabel(v))}</span>` : ''}
              ${v.duration && v.duration !== 'N/A' ? `<span>·</span><span>${esc(v.duration)}</span>` : ''}
              ${v.size_mb ? `<span>·</span><span>${esc(fmtSize(v.size_mb))}</span>` : ''}
            </div>
          </div>
          <div class="vod-actions">
            <button type="button" class="btn-watched ${seen ? 'is-watched' : ''}" data-watched-key="${esc(key)}" aria-pressed="${seen}" aria-label="${seen ? 'Als ungesehen markieren' : 'Als gesehen markieren'}" title="${seen ? 'Als ungesehen markieren' : 'Als gesehen markieren'}">✓</button>
            <button type="button" class="btn-fav ${isFav ? 'is-fav' : ''}" data-fav-key="${esc(key)}" aria-pressed="${isFav}" title="${isFav ? 'Aus Merkliste entfernen' : 'In Merkliste speichern'}">${isFav ? '★' : '☆'}</button>
            <button type="button" class="btn-icon" data-copy-url="${esc(v.url)}" title="Link kopieren" aria-label="Link kopieren">🔗</button>
            <button type="button" class="btn-icon" data-toggle="${esc(key)}" title="Details" aria-expanded="${isOpen}">${isOpen ? '−' : '+'}</button>
            <a class="btn-open" href="${esc(v.url)}" target="_blank" rel="noopener" data-vod-open-key="${esc(key)}">Öffnen →</a>
          </div>
        </div>
        ${isOpen ? `
          <div class="detail-drawer">
            <div class="detail-left">
              <span>#${esc(v.message_id)}</span>
              ${v.topic_id > 0 ? `<span>· Topic #${esc(v.topic_id)}</span>` : ''}
              <span>${esc(aliasesTxt)}</span>
            </div>
            <div class="detail-parts">
              ${partBtns}
              <button type="button" class="pill-btn" data-copy-url="${esc(v.url)}">Kopieren</button>
            </div>
          </div>` : ''}
      </article>`;
  }).join('') + '</div>';

  bindVodActions(host, vodMap, () => renderVodList(rows, targetHost));
}

function setMode(mode, trigger = true, opts = {}) {
  toggleHistory(false);
  toggleSaveFilterPopover(false);
  hideAutocomplete();
  closeSidebarDrawer();
  if (state.profile && mode !== 'all') {
    state.profile = '';
    calendarMonth = '';
    document.title = 'RippersArchiv';
  }
  state.mode = mode;
  document.getElementById('streamerGroup').hidden = Boolean(state.profile);
  document.getElementById('profilePanel').hidden = !state.profile;
  document.getElementById('searchNotice').hidden = true;
  document.getElementById('savedLinks').hidden = mode !== 'favorites';
  document.getElementById('mobileFilterBtn').hidden = mode !== 'all';
  document.getElementById('activeChips').hidden = mode !== 'all';
  document.getElementById('searchWrap').hidden = mode === 'stats';
  document.getElementById('qInput').placeholder = ({
    streamers: 'Streamer, Aliase oder Topic-ID suchen…',
    favorites: 'Merkliste durchsuchen…',
  })[mode] || (state.profile ? 'In diesem Profil suchen…' : 'VODs, Streamer oder Aliase suchen…');
  if (!opts.keepOffset) state.offset = 0;
  state.kbIndex = -1;
  const hideSidebar = mode === 'streamers' || mode === 'stats' || mode === 'favorites';
  document.querySelectorAll('#modeTabs .mode-tab').forEach(b => {
    const active = b.dataset.mode === mode;
    b.classList.toggle('active', active);
    b.setAttribute('aria-selected', String(active));
  });
  document.getElementById('workspace').classList.toggle('no-sidebar', hideSidebar);
  document.getElementById('vodToolbarControls').style.display = hideSidebar ? 'none' : 'flex';
  document.getElementById('streamersToolbarControls').style.display = mode === 'streamers' ? 'flex' : 'none';
  const favCtrl = document.getElementById('favoritesToolbarControls');
  if (favCtrl) favCtrl.style.display = mode === 'favorites' ? 'flex' : 'none';
  if (trigger) runQuery({ pushHistory: opts.pushHistory !== false });
}

function renderSkeleton() {
  const host = document.getElementById('resultsHost');
  if (!host || host.querySelector('.vod-card, .streamer-card, table')) return;
  host.innerHTML = '<div class="skeleton-list">' + '<div class="skeleton-card"></div>'.repeat(5) + '</div>';
}

async function runQuery(opts = {}) {
  clearTimeout(timer);
  if (activeController) activeController.abort();
  activeController = new AbortController();
  const { signal } = activeController;
  const query = state.q;
  document.getElementById('clearBtn').classList.toggle('show', state.q.length > 0);
  updateMobileFilterBtn();
  validateRanges();
  renderActiveChips();
  if (!opts.skipHistory) syncUrl(opts.pushHistory !== false);
  if (state.mode === 'all') updateActionLinks();

  if (state.mode === 'favorites') {
    renderFavoritesMode();
    return;
  }

  renderSkeleton();

  let url = '';
  if (state.mode === 'streamers') {
    url = `${streamersApi}?q=${encodeURIComponent(state.q)}&sort=${encodeURIComponent(state.streamerSort)}&date_mode=${encodeURIComponent(state.dateMode)}`;
  } else if (state.mode === 'stats') {
    if (state.statsTab === 'unmapped') url = `${unmappedApi}?limit=100`;
    else url = `${statsApi}?date_mode=${encodeURIComponent(state.dateMode)}`;
  } else {
    const params = currentFilterParams();
    params.set('today', shiftDaysIso(0));
    params.set('offset', String(state.offset));
    params.set('limit', String(pageSize));
    url = `${vodsApi}?${params.toString()}`;
  }

  try {
    const res = await fetch(url, { signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (signal.aborted || query !== state.q) return;
    if (data.rev) {
      currentRev = data.rev;
      document.getElementById('updateBanner').hidden = true;
    }
    if (data.redirects) applyTopicRedirects(data.redirects);
    if (data.redirect) {
      if (state.profile === data.redirect.from) state.profile = data.redirect.to;
      if (state.topicId === String(data.redirect.from_topic_id)) state.topicId = String(data.redirect.to_topic_id);
      syncUrl(false);
    }
    renderSimilar(data.similar, data.redirect || null);
    if (!state.profile) void suggest(query, data, signal);
    if (state.mode === 'streamers') renderStreamers(data);
    else if (state.mode === 'stats') {
      if (state.statsTab === 'unmapped') renderStatsUnmapped(data);
      else renderStatsOverview(data);
    } else {
      state.topicName = data.topic_name || state.topicId;
      renderVods(data);
    }
  } catch (err) {
    if (err.name === 'AbortError') return;
    document.getElementById('resultsHost').innerHTML = `<div class="empty">Fehler: ${esc(err.message)}</div>`;
  }
}

async function checkForArchiveUpdate() {
  if (!currentRev || state.mode === 'favorites') return;
  try {
    const res = await fetch(healthApi);
    if (!res.ok) return;
    const data = await res.json();
    if (data.rev && data.rev !== currentRev && data.rev !== dismissedRev) {
      pendingRev = data.rev;
      const banner = document.getElementById('updateBanner');
      if (banner) banner.hidden = false;
    }
  } catch (_) {}
}

document.getElementById('refreshArchiveBtn')?.addEventListener('click', () => {
  dismissedRev = '';
  pendingRev = '';
  document.getElementById('updateBanner').hidden = true;
  runQuery({ skipHistory: true });
});
document.getElementById('dismissUpdateBtn')?.addEventListener('click', () => {
  dismissedRev = pendingRev || currentRev;
  document.getElementById('updateBanner').hidden = true;
});
setInterval(() => {
  if (document.visibilityState === 'visible') void checkForArchiveUpdate();
}, 60000);

function shiftDaysIso(days) {
  const d = new Date();
  d.setDate(d.getDate() - days);
  d.setMinutes(d.getMinutes() - d.getTimezoneOffset());
  return d.toISOString().slice(0, 10);
}

function closeSidebarDrawer() {
  document.getElementById('sidebar').classList.remove('open');
  document.getElementById('sidebarBackdrop')?.classList.remove('open');
  document.getElementById('mobileFilterBtn')?.setAttribute('aria-expanded', 'false');
}

function openSidebarDrawer() {
  document.getElementById('sidebar').classList.add('open');
  document.getElementById('sidebarBackdrop')?.classList.add('open');
  document.getElementById('mobileFilterBtn')?.setAttribute('aria-expanded', 'true');
  document.getElementById('closeSidebarBtn')?.focus();
}

function hideAutocomplete() {
  const dd = document.getElementById('acDropdown');
  if (dd) dd.hidden = true;
  acIndex = -1;
}

function openStreamer(s) {
  state.topicId = state.topicName = '';
  state.streamers = new Set([s.id]);
  document.getElementById('mapping').value = '';
  state.q = '';
  document.getElementById('qInput').value = '';
  setMode('all');
}

function chooseSuggestion(item) {
  rememberSearch();
  hideAutocomplete();
  if (item.vod) window.open(item.vod.url, '_blank', 'noopener');
  else if (item.streamer) {
    if (item.streamer.count) openStreamer(item.streamer);
    else window.open(item.streamer.topic_url, '_blank', 'noopener');
  } else setMode('all');
}

async function suggest(query, data, signal) {
  const input = document.getElementById('qInput');
  if (input !== document.activeElement || query.length < 2 || query.includes(':') || state.mode === 'stats') return;
  const directory = state.mode === 'streamers';
  let streamers = [];
  let vods = [];
  if (directory) {
    streamers = data.results || [];
    try {
      const response = await fetch(vodsApi + '?' + currentFilterParams() + '&limit=3', { signal });
      if (response.ok) vods = (await response.json()).results || [];
    } catch {}
  } else {
    // Reuse streamer facets already returned by /api/vods to avoid an extra request per keystroke.
    const low = query.toLowerCase();
    const sourceList = data.facets?.streamers || cachedStreamers || [];
    streamers = sourceList.filter(s => matchesName(low, [s.name, s.key, s.topic_id, ...(s.aliases || [])]));
    vods = data.results || [];
  }
  if (!historyPanel.hidden || signal.aborted || input !== document.activeElement || query !== state.q) return;
  const key = normKey(query);
  const names = [], aliases = [];
  for (const s of streamers) {
    const alias = key && !normKey(s.name).includes(key) && (s.aliases || []).find(a => normKey(a).includes(key));
    const group = alias ? aliases : names;
    if (group.length < 3) group.push({
      streamer: s, kind: alias ? 'Alias' : 'Streamer',
      name: alias ? alias + ' → ' + s.name : s.name,
      meta: s.count ? fmtNum(s.count) + ' VODs' : 'Telegram ↗',
    });
  }
  acItems = [...names, ...aliases, ...vods.slice(0, 3).map(vod => ({
    vod, kind: 'VOD', name: vod.title, meta: 'Telegram ↗',
  }))];
  if (!acItems.length) return hideAutocomplete();
  acItems.push({kind: 'Suche', name: 'Alle VOD-Treffer anzeigen', meta: '→'});
  acIndex = -1;
  const dd = document.getElementById('acDropdown');
  dd.hidden = false;
  dd.innerHTML = acItems.map((item, idx) => `
    <button type="button" class="ac-item" data-ac-idx="${idx}" role="option">
      <span class="ac-item-left">
        <span class="ac-kind">${item.kind}</span>
        <span>${highlight(item.name, query)}</span>
      </span>
      <span class="ac-meta">${esc(item.meta)}</span>
    </button>
  `).join('');
  dd.querySelectorAll('[data-ac-idx]').forEach(btn => {
    btn.addEventListener('mousedown', e => e.preventDefault());
    btn.addEventListener('click', () => chooseSuggestion(acItems[Number(btn.dataset.acIdx)]));
  });
}

function applyCollapsedGroups() {
  const collapsed = new Set(Array.isArray(preferences.collapsedGroups) ? preferences.collapsedGroups : []);
  document.querySelectorAll('.facet-group[data-group]').forEach(group => {
    const isCollapsed = collapsed.has(group.dataset.group);
    group.classList.toggle('collapsed', isCollapsed);
    group.querySelector('.facet-toggle')?.setAttribute('aria-expanded', String(!isCollapsed));
  });
}

document.querySelectorAll('.facet-group[data-group] .facet-toggle').forEach(btn => {
  btn.addEventListener('click', () => {
    const group = btn.closest('.facet-group');
    const isCollapsed = group.classList.toggle('collapsed');
    btn.setAttribute('aria-expanded', String(!isCollapsed));
    const current = new Set(Array.isArray(preferences.collapsedGroups) ? preferences.collapsedGroups : []);
    if (isCollapsed) current.add(group.dataset.group);
    else current.delete(group.dataset.group);
    savePreference('collapsedGroups', Array.from(current));
  });
});

// Event Bindings
document.getElementById('qInput').addEventListener('input', e => {
  state.q = e.target.value.trim();
  toggleHistory(false);
  clearTimeout(historyTimer);
  historyTimer = state.q ? setTimeout(rememberSearch, 1300) : null;
  if (state.mode === 'all') updateActionLinks();
  state.offset = 0;
  hideAutocomplete();
  clearTimeout(timer);
  timer = setTimeout(() => runQuery({ pushHistory: false }), 160);
});
document.getElementById('qInput').addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.isComposing) rememberSearch();
  const dd = document.getElementById('acDropdown');
  if (!dd || dd.hidden || !acItems.length) return;
  if (e.key === 'ArrowDown') {
    e.preventDefault();
    acIndex = Math.min(acItems.length - 1, acIndex + 1);
    dd.querySelectorAll('.ac-item').forEach((el, i) => el.classList.toggle('active', i === acIndex));
  } else if (e.key === 'ArrowUp') {
    e.preventDefault();
    acIndex = Math.max(0, acIndex - 1);
    dd.querySelectorAll('.ac-item').forEach((el, i) => el.classList.toggle('active', i === acIndex));
  } else if (e.key === 'Enter' && acIndex >= 0) {
    e.preventDefault();
    chooseSuggestion(acItems[acIndex]);
  } else if (e.key === 'Escape' || e.key === 'Enter') {
    hideAutocomplete();
  }
});
document.getElementById('qInput').addEventListener('blur', () => {
  if (historyTimer) rememberSearch();
  setTimeout(hideAutocomplete, 150);
});

const helpPopover = document.getElementById('queryHelpPopover');
const helpBtn = document.getElementById('queryHelpBtn');
helpBtn?.addEventListener('click', () => {
  const nextHidden = !helpPopover.hidden;
  helpPopover.hidden = nextHidden;
  helpBtn.classList.toggle('active', !nextHidden);
});
document.getElementById('closeHelpBtn')?.addEventListener('click', () => {
  helpPopover.hidden = true;
  helpBtn?.classList.remove('active');
});
document.querySelectorAll('.help-ex[data-insert]').forEach(btn => {
  btn.addEventListener('click', () => {
    const inp = document.getElementById('qInput');
    const ins = btn.dataset.insert || '';
    inp.value = (inp.value ? inp.value.trimEnd() + ' ' : '') + ins;
    state.q = inp.value.trim();
    helpPopover.hidden = true;
    helpBtn?.classList.remove('active');
    inp.focus();
    state.offset = 0;
    runQuery();
  });
});
document.addEventListener('click', e => {
  if (helpPopover && !helpPopover.hidden && !e.target.closest('#searchWrap')) {
    helpPopover.hidden = true;
    helpBtn?.classList.remove('active');
  }
});

document.getElementById('streamerFilterInput').addEventListener('input', () => {
  renderStreamerOptions(null);
});
document.getElementById('pageSizeSelect')?.addEventListener('change', e => {
  pageSize = Number(e.target.value);
  savePreference('pageSize', pageSize);
  state.offset = 0;
  runQuery();
});
document.getElementById('unwatchedOnly')?.addEventListener('change', e => {
  state.unwatchedOnly = Boolean(e.target.checked);
  syncUrl(true);
  updateMobileFilterBtn();
  renderActiveChips();
  if (lastVodsData) renderVods(lastVodsData);
  else runQuery();
});
document.getElementById('shareFilterBtn')?.addEventListener('click', async () => {
  try {
    syncUrl(false);
    const shared = new URL(window.location.href);
    shared.searchParams.set('sort', state.sort);
    shared.searchParams.set('view', state.view);
    await navigator.clipboard.writeText(shared.href);
    showSearchToast('Filter-Link kopiert.');
  } catch (_) {
    showSearchToast('Kopieren fehlgeschlagen.');
  }
});
document.getElementById('clearBtn').addEventListener('click', () => {
  state.q = '';
  document.getElementById('qInput').value = '';
  state.offset = 0;
  hideAutocomplete();
  runQuery();
});
document.getElementById('streamerSelect').addEventListener('change', e => {
  const ids = new Set(state.streamers);
  const id = e.target.dataset.streamerId;
  if (e.target.checked) ids.add(id);
  else ids.delete(id);
  setStreamers(ids);
});
document.getElementById('clearStreamers').addEventListener('click', () => setStreamers([]));
document.getElementById('sortSelect').addEventListener('change', e => {
  state.sort = e.target.value;
  savePreference('sort', state.sort);
  state.offset = 0;
  runQuery();
});
document.getElementById('streamerSortSelect').addEventListener('change', e => {
  state.streamerSort = e.target.value;
  savePreference('streamerSort', state.streamerSort);
  runQuery();
});
filterFields.forEach(field => field.addEventListener('change', () => {
  if (field.type === 'number') {
    if (!field.validity.valid) field.value = '';
    state.dur = 'all';
    syncChipGroup('#durChips', 'dur', 'all');
  }
  if (field.id === 'mapping' && field.value === 'unmapped') {
    state.topicId = '';
    state.topicName = '';
  }
  state.offset = 0;
  runQuery();
}));
for (const id of ['dateFrom', 'dateTo']) {
  document.getElementById(id).addEventListener('change', e => {
    state[id] = e.target.value;
    state.month = '';
    state.offset = 0;
    syncChipGroup('#dateQuickChips', 'range', state.dateFrom || state.dateTo ? '' : 'all');
    runQuery();
  });
}
document.getElementById('mobileFilterBtn').addEventListener('click', () => {
  const isOpen = document.getElementById('sidebar').classList.contains('open');
  if (isOpen) closeSidebarDrawer();
  else openSidebarDrawer();
});
document.getElementById('closeSidebarBtn')?.addEventListener('click', closeSidebarDrawer);
document.getElementById('sidebarBackdrop')?.addEventListener('click', closeSidebarDrawer);
document.getElementById('prevPageBtn').addEventListener('click', () => {
  state.offset = Math.max(0, state.offset - pageSize);
  runQuery();
  window.scrollTo({ top: 0, behavior: 'smooth' });
});
document.getElementById('nextPageBtn').addEventListener('click', () => {
  state.offset += pageSize;
  runQuery();
  window.scrollTo({ top: 0, behavior: 'smooth' });
});

document.querySelectorAll('#modeTabs .mode-tab').forEach(btn => {
  btn.addEventListener('click', () => setMode(btn.dataset.mode || 'all', true));
});
document.querySelectorAll('#sourceChips .f-chip').forEach(btn => {
  btn.addEventListener('click', () => {
    state.source = btn.dataset.source;
    state.offset = 0;
    syncChipGroup('#sourceChips', 'source', state.source);
    runQuery();
  });
});
document.querySelectorAll('#dateModeChips .f-chip').forEach(btn => {
  btn.addEventListener('click', () => {
    state.dateMode = btn.dataset.datemode;
    state.offset = 0;
    syncChipGroup('#dateModeChips', 'datemode', state.dateMode);
    runQuery();
  });
});
document.querySelectorAll('#dateQuickChips .f-chip').forEach(btn => {
  btn.addEventListener('click', () => {
    const r = btn.dataset.range;
    syncChipGroup('#dateQuickChips', 'range', r);
    state.month = '';
    if (r === 'all') { state.dateFrom = ''; state.dateTo = ''; }
    else { state.dateFrom = shiftDaysIso(parseInt(r, 10) - 1); state.dateTo = shiftDaysIso(0); }
    document.getElementById('dateFrom').value = state.dateFrom;
    document.getElementById('dateTo').value = state.dateTo;
    state.offset = 0;
    runQuery();
  });
});
document.querySelectorAll('#durChips .f-chip').forEach(btn => {
  btn.addEventListener('click', () => {
    document.getElementById('min_minutes').value = '';
    document.getElementById('max_minutes').value = '';
    state.dur = btn.dataset.dur;
    state.offset = 0;
    syncChipGroup('#durChips', 'dur', state.dur);
    runQuery();
  });
});
document.querySelectorAll('#sizeChips .f-chip').forEach(btn => {
  btn.addEventListener('click', () => {
    state.size = btn.dataset.size;
    state.offset = 0;
    syncChipGroup('#sizeChips', 'size', state.size);
    runQuery();
  });
});
document.querySelectorAll('.view-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    state.view = btn.dataset.view;
    savePreference('view', state.view);
    document.querySelectorAll('.view-btn').forEach(b => b.classList.toggle('active', b === btn));
    syncUrl(false);
    if (lastVodsData && state.mode === 'all') renderVods(lastVodsData);
    else runQuery({ pushHistory: false });
  });
});
function resetFilters(keepQuery = false) {
  if (!keepQuery) state.q = '';
  state.platforms.clear(); state.excludedPlatforms.clear(); state.streamers.clear();
  state.topicId = ''; state.topicName = ''; state.source = 'all';
  state.dateMode = 'recorded'; state.month = ''; state.dateFrom = ''; state.dateTo = '';
  state.dur = 'all'; state.size = 'all'; state.unwatchedOnly = false; state.offset = 0;
  lastPlatSig = '';
  document.getElementById('qInput').value = state.q;
  document.getElementById('streamerFilterInput').value = '';
  const uw = document.getElementById('unwatchedOnly');
  if (uw) uw.checked = false;
  renderStreamerOptions(null);
  document.getElementById('dateFrom').value = '';
  document.getElementById('dateTo').value = '';
  filterFields.forEach(field => { field.value = ''; });
  syncChipGroup('#sourceChips', 'source', 'all');
  syncChipGroup('#dateModeChips', 'datemode', 'recorded');
  syncChipGroup('#dateQuickChips', 'range', 'all');
  syncChipGroup('#durChips', 'dur', 'all');
  syncChipGroup('#sizeChips', 'size', 'all');
  runQuery();
}
document.getElementById('resetAllBtn').addEventListener('click', () => resetFilters());
document.getElementById('brandHome').href = '?';
function getKbCards() {
  return Array.from(document.querySelectorAll('#resultsHost .vod-card, #resultsHost .grid-card, #resultsHost tbody tr'));
}
function updateKbFocus() {
  const cards = getKbCards();
  cards.forEach((el, idx) => el.classList.toggle('kb-focus', idx === state.kbIndex));
  if (state.kbIndex >= 0 && cards[state.kbIndex]) {
    cards[state.kbIndex].scrollIntoView({ block: 'nearest' });
  }
}
document.addEventListener('keydown', e => {
  const tag = document.activeElement?.tagName;
  if (e.key === 'Escape') {
    if (tag === 'INPUT' || tag === 'SELECT') document.activeElement.blur();
    if (!historyPanel.hidden) historyButton.focus();
    closeSidebarDrawer();
    toggleHistory(false);
    toggleSaveFilterPopover(false);
    hideAutocomplete();
    if (helpPopover) helpPopover.hidden = true;
    helpBtn?.classList.remove('active');
    state.kbIndex = -1;
    updateKbFocus();
    return;
  }
  if (tag === 'INPUT' || tag === 'SELECT' || tag === 'BUTTON' || tag === 'A' || tag === 'TEXTAREA' || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === '/') {
    e.preventDefault();
    document.getElementById('qInput').focus();
  } else if (e.key === 'j') {
    const cards = getKbCards();
    if (!cards.length) return;
    e.preventDefault();
    state.kbIndex = Math.min(cards.length - 1, state.kbIndex + 1);
    updateKbFocus();
  } else if (e.key === 'k') {
    const cards = getKbCards();
    if (!cards.length) return;
    e.preventDefault();
    state.kbIndex = Math.max(0, state.kbIndex - 1);
    updateKbFocus();
  } else if (e.key === 'Enter' && state.kbIndex >= 0) {
    const card = getKbCards()[state.kbIndex];
    const link = card?.querySelector('a.btn-open');
    if (link) {
      e.preventDefault();
      link.click();
    }
  }
});

function hydrateFromUrl() {
  const params = new URLSearchParams(window.location.search);
  state.q = params.get('q') || '';
  document.getElementById('qInput').value = state.q;
  state.platforms = new Set((params.get('platform') || '').split(',').map(p => p.trim().toLowerCase()).filter(Boolean));
  state.excludedPlatforms = new Set((params.get('exclude_platform') || '').split(',').map(p => p.trim().toLowerCase()).filter(Boolean));
  state.streamers = new Set((params.get('streamer') || '').split(',').map(s => s.trim()).filter(Boolean));
  state.profile = params.get('profile') || '';
  state.topicId = params.get('topic_id') || '';
  state.source = params.get('source') || 'all';
  state.dateMode = params.get('date_mode') === 'uploaded' ? 'uploaded' : 'recorded';
  state.month = params.get('month') || '';
  state.dateFrom = params.get('from') || '';
  state.dateTo = params.get('to') || '';
  syncChipGroup('#dateQuickChips', 'range', state.dateFrom || state.dateTo ? '' : 'all');
  document.getElementById('dateFrom').value = state.dateFrom;
  document.getElementById('dateTo').value = state.dateTo;
  state.dur = params.get('dur') || 'all';
  state.size = params.get('size') || 'all';
  state.unwatchedOnly = /^(1|true|yes)$/i.test(params.get('unwatched') || '');
  const uw = document.getElementById('unwatchedOnly');
  if (uw) uw.checked = state.unwatchedOnly;
  const initMode = params.get('mode') || 'all';
  filterFields.forEach(field => { field.value = params.get(field.id) || ''; });
  if (initMode === 'multi' || /^(1|true|yes)$/i.test(params.get('multi'))) document.getElementById('parts').value = 'multi';
  if (initMode === 'unmapped') document.getElementById('mapping').value = 'unmapped';
  pageSize = Number(selectPreference('pageSizeSelect', preferences.pageSize, '30'));
  const reqPage = Math.max(1, parseInt(params.get('page') || '1', 10) || 1);
  state.offset = (reqPage - 1) * pageSize;
  state.streamerSort = selectPreference('streamerSortSelect', params.get('streamer_sort') || preferences.streamerSort, 'count');
  const requestedSort = params.get('sort') || (initMode === 'recent' ? 'upload_newest' : preferences.sort);
  state.sort = selectPreference('sortSelect', requestedSort, 'newest');
  const requestedView = params.get('view') || preferences.view;
  state.view = ['table', 'list', 'grid'].includes(requestedView) ? requestedView : 'list';
  document.querySelectorAll('.view-btn').forEach(b => b.classList.toggle('active', b.dataset.view === state.view));
  syncChipGroup('#sourceChips', 'source', state.source);
  syncChipGroup('#dateModeChips', 'datemode', state.dateMode);
  syncChipGroup('#durChips', 'dur', state.dur);
  syncChipGroup('#sizeChips', 'size', state.size);
  lastPlatSig = '';
  lastStreamerSig = '';
  const initialTab = initMode === 'topics' ? 'streamers' : initMode;
  setMode(['streamers', 'favorites', 'stats'].includes(initialTab) ? initialTab : 'all', false, { keepOffset: true });
}

window.addEventListener('popstate', () => {
  hydrateFromUrl();
  runQuery({ skipHistory: true });
});

applyCollapsedGroups();
updateFavBadge();
updateWatchedSummary();
hydrateFromUrl();
runQuery({ pushHistory: false });
