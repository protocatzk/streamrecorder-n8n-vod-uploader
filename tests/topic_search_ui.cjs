// Run with Node 22 and jsdom 26, see README.md.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {JSDOM} = require('jsdom');
const html = readFileSync('topic-search/static/index.html', 'utf8');
const script = readFileSync('topic-search/static/app.js', 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const streamers = [
  {id: 'topic:10', key: 'alice', name: 'Alice', topic_id: 10, count: 2, last_date: '2026-03-03', aliases: ['NightOwl'], platforms: ['twitch']},
  {id: 'user:bob', key: 'bob', name: 'Bob', topic_id: 0, count: 1, last_date: '2026-02-01', aliases: [], platforms: ['youtube']},
];
const sampleVods = [
  {
    topic_id: 10, message_id: 101, title: 'Morning Multi Stream', streamer: 'Alice', streamer_id: 'topic:10',
    topic_display_name: 'Alice', topic_url: 'https://t.me/archive/10', url: 'https://t.me/archive/10/101',
    platform: 'twitch', source: 'streamrecorder', date_rec: '2026-03-03', finished_at: '2026-03-03T12:00:00Z',
    duration: '1:30:00', size_mb: 900, parts: 2, part_urls: ['https://t.me/archive/10/101', 'https://t.me/archive/10/102'], aliases: ['NightOwl'],
  },
  {
    topic_id: 0, message_id: 201, title: 'Bob Cooking', streamer: 'Bob', streamer_id: 'user:bob',
    topic_display_name: '', topic_url: '', url: 'https://t.me/c/99/201',
    platform: 'youtube', source: 'rss', date_rec: '2026-02-01', finished_at: '2026-02-01T10:00:00Z',
    duration: '20:00', size_mb: 300, parts: 1, part_urls: ['https://t.me/c/99/201'], aliases: [],
  },
];
const profile = {
  ...streamers[0], activity: {'2026-01-01': 1, '2026-03-03': 1}, platform_counts: {twitch: 2, youtube: 1},
  topic_url: 'https://t.me/archive/10', first_recording: '2026-01-01', last_recording: '2026-03-03',
};
const settingsKey = 'ra_search_settings_v1';

async function start(t, query = '', saved = {}, opts = {}) {
  const {window: w} = new JSDOM(html, {url: 'https://example.test/search?' + query, runScripts: 'outside-only'});
  t.after(async () => { await tick(); w.close(); });
  w.localStorage.setItem(settingsKey, JSON.stringify(saved));
  if (opts.favorites) w.localStorage.setItem('ra_search_favorites_v1', JSON.stringify(opts.favorites));
  if (opts.watched) w.localStorage.setItem('ra_search_watched_v1', JSON.stringify(opts.watched));
  const byId = id => w.document.getElementById(id);
  const find = selector => w.document.querySelector(selector);
  const findAll = selector => Array.from(w.document.querySelectorAll(selector));
  const event = (id, value, name = 'change') => {
    byId(id).value = value;
    byId(id).dispatchEvent(new w.Event(name));
  };
  let copied, request;
  const requests = [];
  w.navigator.clipboard = {writeText: async url => { copied = new URL(url); }};
  w.fetch = async path => {
    const url = new URL(path, w.location);
    requests.push(url);
    request = url.searchParams;
    if (url.pathname.endsWith('/health')) {
      return {ok: true, json: async () => ({status: 'ok', rev: opts.healthRev || 'rev-1'})};
    }
    if (url.pathname.endsWith('/stats')) {
      return {ok: true, json: async () => ({
        rev: 'rev-1', archive: {total_vods: 2, total_size_gb: 1.2, avg_size_mb: 600, avg_duration_sec: 3000, multi_count: 1, unmapped_count: 1},
        platforms: [{id: 'twitch', count: 1, size_gb: 0.9}], sources: [{id: 'streamrecorder', count: 1, size_gb: 0.9}],
        months: [{key: '2026-03', label: 'Mär 26', count: 1, size_gb: 0.9}],
        top_streamers: [{...streamers[0], size_mb: 900, size_gb: 0.9, multi_count: 1}],
      })};
    }
    const directory = url.pathname.endsWith('/streamers');
    const vods = opts.vods || [];
    const data = {
      rev: 'rev-1',
      redirect: opts.redirect || null,
      redirects: opts.redirects || {},
      total: directory ? streamers.length : vods.length,
      results: directory ? (opts.streamers || streamers) : vods,
      profile: request.has('profile') ? profile : null,
      similar: request.get('q') === 'Alcie' ? ['Alice'] : [],
      alternatives: [{remove: ['dur', 'source'], count: 2}],
      facets: {streamers, platforms: [{id: 'twitch', count: 2}, {id: 'youtube', count: 1}], dur: {long: 2}, parts: {multi: 1}},
    };
    return {ok: true, json: async () => data};
  };
  w.eval(script);
  await tick();
  assert.doesNotMatch(byId('resultsHost').textContent, /Fehler:/);
  return {
    w, byId, event, find, findAll, requests, request: () => request,
    copied: () => copied,
    settings: () => JSON.parse(w.localStorage.getItem(settingsKey)),
    share: () => { byId('shareFilterBtn').click(); return copied.searchParams; },
  };
}

test('streamer selection survives narrowing the list and sharing or saving filters', async t => {
  const {w, find, byId, event, request, share} = await start(t, 'streamer=topic:10');
  assert.ok(find('[data-streamer-id="topic:10"]').checked);
  event('streamerFilterInput', 'bob', 'input');
  find('[data-streamer-id="user:bob"]').click();
  await tick();
  const ids = 'topic:10,user:bob';
  assert.equal(request().get('streamer'), ids);
  assert.equal(share().get('streamer'), ids);
  for (const id of ['filterFeedLink', 'exportCsvLink', 'exportJsonLink']) {
    assert.equal(new URL(byId(id).href).searchParams.get('streamer'), ids);
  }
  byId('saveFilterBtn').click();
  assert.equal(byId('saveFilterPopover').hidden, false);
  byId('saveFilterName').value = 'Meine Streams';
  byId('saveFilterForm').dispatchEvent(new w.Event('submit', {cancelable: true}));
  assert.equal(byId('saveFilterPopover').hidden, true);
  const saved = JSON.parse(w.localStorage.getItem('ra_search_favorites_v1')).filters[0];
  assert.equal(saved.name, 'Meine Streams');
  assert.equal(new URLSearchParams(saved.params).get('streamer'), ids);
  find('[data-rm="0"]').click();
  assert.equal(share().get('streamer'), 'user:bob');
  byId('resetAllBtn').click();
  assert.equal(byId('streamerFilterInput').value, '');
  assert.equal(share().has('streamer'), false);
});

test('counts and zero-result links remove only the suggested groups', async t => {
  const {find, byId} = await start(t, 'min_minutes=60&source=rss&q=Alcie&platform=twitch');
  assert.equal(find('[data-dur="long"] .cnt').textContent, '2');
  assert.equal(find('#parts option[value="multi"]').textContent, 'Mehrteiler (1)');
  assert.match(byId('searchNotice').textContent, /Alice/);
  const action = find('.empty-actions a');
  assert.match(action.textContent, /2 Treffer/);
  assert.equal(action.search, '?q=Alcie&platform=twitch');
});

test('profiles have direct links, interactive actions and calendar days filter the profile archive', async t => {
  const directory = await start(t, 'mode=streamers');
  const url = new URL(directory.find('.streamer-card a.pill-cyan').href);
  assert.equal(url.searchParams.get('profile'), 'topic:10');
  const {w, find, request, byId, share, copied} = await start(t, url.search.slice(1) + '&date_mode=uploaded');
  assert.equal(find('#profilePanel h1').textContent, 'Alice');
  assert.ok(byId('streamerGroup').hidden);
  byId('profileFavBtn').click();
  assert.equal(JSON.parse(w.localStorage.getItem('ra_search_favorites_v1')).streamers.length, 1);
  byId('profileCopyBtn').click();
  assert.equal(copied().searchParams.get('profile'), 'topic:10');
  find('[data-profile-plat="twitch"]').click();
  await tick();
  assert.equal(request().get('platform'), 'twitch');
  find('[data-step="-1"]').click();
  find('[data-day="2026-01-01"]').click();
  await tick();
  assert.equal(request().get('profile'), 'topic:10');
  assert.equal(request().get('from'), '2026-01-01');
  assert.equal(request().get('to'), '2026-01-01');
  assert.equal(request().has('date_mode'), false);
  assert.equal(find('[data-day="2026-01-01"]').getAttribute('aria-pressed'), 'true');
  byId('resetAllBtn').click();
  assert.equal(share().get('profile'), 'topic:10');
  assert.equal(share().has('from'), false);
});

test('search history is local, bounded, reusable, removable and optional', async t => {
  const {w, find, byId, event, settings} = await start(t);
  const enter = value => {
    event('qInput', value, 'input');
    byId('qInput').dispatchEvent(new w.KeyboardEvent('keydown', {key: 'Enter'}));
  };
  for (let i = 0; i < 12; i++) enter('Search ' + i);
  enter('search 10');
  assert.equal(settings().history.length, 10);
  assert.equal(settings().history[0], 'search 10');
  assert.equal(settings().history[1], 'Search 11');
  byId('historyBtn').click();
  find('[data-delete="0"]').click();
  assert.equal(settings().history.length, 9);
  find('[data-use="0"]').click();
  assert.equal(byId('qInput').value, 'Search 11');
  byId('historyBtn').click();
  byId('clearHistory').click();
  assert.deepEqual(settings().history, []);
  byId('historyEnabled').click();
  enter('ignored');
  assert.deepEqual(settings().history, []);
});

test('explicit URL overrides stored preferences without overwriting them', async t => {
  const page = await start(t);
  page.event('pageSizeSelect', '100');
  page.event('sortSelect', 'longest');
  page.find('[data-view="grid"]').click();
  page.event('streamerSortSelect', 'name');
  const prefs = page.settings();
  const restored = await start(t, '', prefs);
  assert.equal(restored.request().get('limit'), '100');
  assert.equal(restored.request().get('sort'), 'longest');
  assert.ok(restored.find('[data-view="grid"].active'));
  assert.equal(restored.byId('streamerSortSelect').value, 'name');
  const linked = await start(t, 'sort=newest&view=list', prefs);
  assert.equal(linked.request().get('sort'), 'newest');
  assert.ok(linked.find('[data-view="list"].active'));
  assert.deepEqual(linked.settings(), prefs);
  const reopened = await start(t, linked.w.location.search.slice(1), prefs);
  assert.equal(reopened.request().get('sort'), 'newest');
  assert.ok(reopened.find('[data-view="list"].active'));
});

test('table and grid views expose favorites, watched, copy and multipart links', async t => {
  const {w, find, findAll, byId} = await start(t, '', {}, {vods: sampleVods});
  for (const view of ['table', 'grid']) {
    find(`[data-view="${view}"]`).click();
    assert.ok(find('[data-fav-key="10:101"]'), `${view} fav button`);
    assert.ok(find('[data-watched-key="10:101"]'), `${view} watched button`);
    assert.ok(find('[data-copy-url="https://t.me/archive/10/101"]'), `${view} copy button`);
    assert.equal(findAll('.part-mini').length, 2, `${view} part links`);
  }
  find('[data-watched-key="10:101"]').click();
  assert.ok(JSON.parse(w.localStorage.getItem('ra_search_watched_v1'))['10:101']);
  byId('unwatchedOnly').checked = true;
  byId('unwatchedOnly').dispatchEvent(new w.Event('change'));
  assert.equal(findAll('.grid-card').length, 1);
  assert.match(byId('resultCount').textContent, /1 gesehen ausgeblendet/);

  // Watched tab in Merkliste
  find('[data-mode="favorites"]').click();
  find('[data-ftab="watched"]').click();
  assert.match(byId('resultsHost').textContent, /Morning Multi Stream/);
});

test('platform exclusion, inline validation, collapsible groups, stats ID, new badge and backup import', async t => {
  const {w, find, byId, event, request, settings, requests} = await start(t, '', {}, {
    vods: sampleVods,
    favorites: {
      vods: {},
      streamers: [{id: 'topic:10', key: 'alice', name: 'Alice', topic_id: 10, aliases: [], seen_date: '2026-01-01', seen_count: 1}],
      filters: [],
    },
  });

  // Platform exclusion
  find('[data-plat-excl="twitch"]').click();
  await tick();
  assert.equal(request().get('exclude_platform'), 'twitch');
  assert.match(byId('activeChips').textContent, /Ohne: twitch/);

  // Inline date & duration validation with 1-click swap
  event('dateFrom', '2026-05-10');
  event('dateTo', '2026-05-01');
  assert.equal(byId('dateValidation').hidden, false);
  find('[data-swap="date"]').click();
  assert.equal(byId('dateFrom').value, '2026-05-01');
  assert.equal(byId('dateTo').value, '2026-05-10');
  assert.equal(byId('dateValidation').hidden, true);

  event('min_minutes', '120');
  event('max_minutes', '30');
  assert.equal(byId('durValidation').hidden, false);
  find('[data-swap="dur"]').click();
  assert.equal(byId('min_minutes').value, '30');
  assert.equal(byId('max_minutes').value, '120');
  assert.equal(byId('durValidation').hidden, true);

  // Collapsible sidebar group persists
  find('[data-group="size"] .facet-toggle').click();
  assert.ok(find('[data-group="size"]').classList.contains('collapsed'));
  assert.ok(settings().collapsedGroups.includes('size'));

  // Autocomplete in VOD mode uses facets without extra /api/streamers fetch
  const beforeCount = requests.filter(u => u.pathname.endsWith('/streamers')).length;
  byId('qInput').focus();
  event('qInput', 'Night', 'input');
  await new Promise(r => setTimeout(r, 200));
  const afterCount = requests.filter(u => u.pathname.endsWith('/streamers')).length;
  assert.equal(afterCount, beforeCount);
  assert.equal(byId('acDropdown').hidden, false);

  // Streamers tab shows "Neu" badge for favorited streamer with newer VODs
  find('[data-mode="streamers"]').click();
  await tick();
  assert.ok(find('.streamer-card .tag-new'));

  // Stats tab filters by streamer_id ("topic:10") and provides profile link
  find('[data-mode="stats"]').click();
  await tick();
  assert.equal(find('[data-stat-streamer]').dataset.statStreamer, 'topic:10');
  assert.ok(find('a.pill-cyan[href*="profile=topic%3A10"]'));
  find('[data-stat-streamer="topic:10"]').click();
  await tick();
  assert.equal(request().get('streamer'), 'topic:10');

  // Backup import merges favorites and watched
  const backup = {
    schema_version: 1,
    favorites: {vods: {'0:201': sampleVods[1]}, streamers: [], filters: [{name: 'Imported', params: 'platform=youtube'}]},
    watched: {'0:201': {...sampleVods[1], watched_at: 12345}},
    settings: {collapsedGroups: ['parts']},
  };
  const added = w.eval(`importBackupData(${JSON.stringify(backup)})`);
  assert.equal(added, 3);
  assert.ok(JSON.parse(w.localStorage.getItem('ra_search_favorites_v1')).vods['0:201']);
  assert.ok(JSON.parse(w.localStorage.getItem('ra_search_watched_v1'))['0:201']);

  // Browser back (popstate) restores previous URL state
  w.history.back();
  await tick();
  assert.equal(byId('resultsHost').textContent.includes('Fehler:'), false);
});

test('live update banner shows when health revision changes', async t => {
  const {w, byId} = await start(t, '', {}, {vods: sampleVods, healthRev: 'rev-2'});
  assert.equal(byId('updateBanner').hidden, true);
  await w.eval('checkForArchiveUpdate()');
  assert.equal(byId('updateBanner').hidden, false);
  byId('dismissUpdateBtn').click();
  assert.equal(byId('updateBanner').hidden, true);
  // Dismissed rev stays hidden on subsequent polls
  await w.eval('checkForArchiveUpdate()');
  assert.equal(byId('updateBanner').hidden, true);
});

test('merged topic redirects normalize URL, show notice and migrate saved favorites', async t => {
  const {w, byId} = await start(t, 'profile=topic:10', {}, {
    vods: sampleVods,
    redirect: {from: 'topic:10', to: 'topic:99', from_topic_id: 10, to_topic_id: 99, target_name: 'Alice Unified'},
    redirects: {'10': 99},
    favorites: {
      vods: {},
      streamers: [{id: 'topic:10', key: 'alice', name: 'Alice', topic_id: 10, aliases: []}],
      filters: [{name: 'Alice Filter', params: 'mode=all&profile=topic%3A10&streamer=topic%3A10'}],
    },
  });
  assert.equal(new URLSearchParams(w.location.search).get('profile'), 'topic:99');
  assert.equal(byId('searchNotice').hidden, false);
  assert.match(byId('searchNotice').textContent, /#10.*Alice Unified.*#99/);
  const favs = JSON.parse(w.localStorage.getItem('ra_search_favorites_v1'));
  assert.equal(favs.streamers[0].topic_id, 99);
  assert.equal(favs.streamers[0].id, 'topic:99');
  const filterParams = new URLSearchParams(favs.filters[0].params);
  assert.equal(filterParams.get('profile'), 'topic:99');
  assert.equal(filterParams.get('streamer'), 'topic:99');
});
