// Run with Node 22 and jsdom 26, see README.md.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {JSDOM} = require('jsdom');
const html = readFileSync('topic-search/static/index.html', 'utf8');
const script = readFileSync('topic-search/static/app.js', 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const streamers = [
  {id: 'topic:10', key: 'alice', name: 'Alice', topic_id: 10, count: 2, aliases: ['NightOwl']},
  {id: 'user:bob', key: 'bob', name: 'Bob', topic_id: 0, count: 1, aliases: []},
];
const profile = {
  ...streamers[0], activity: {'2026-01-01': 1, '2026-03-03': 1}, platform_counts: {twitch: 2},
  topic_url: 'https://t.me/archive/10', first_recording: '2026-01-01', last_recording: '2026-03-03',
};
const settingsKey = 'ra_search_settings_v1';

async function start(t, query = '', saved = {}) {
  const {window: w} = new JSDOM(html, {url: 'https://example.test/search?' + query, runScripts: 'outside-only'});
  t.after(async () => { await tick(); w.close(); });
  w.localStorage.setItem(settingsKey, JSON.stringify(saved));
  const byId = id => w.document.getElementById(id);
  const find = selector => w.document.querySelector(selector);
  const event = (id, value, name = 'change') => {
    byId(id).value = value;
    byId(id).dispatchEvent(new w.Event(name));
  };
  let copied, request;
  w.navigator.clipboard = {writeText: async url => { copied = new URL(url); }};
  w.fetch = async path => {
    const url = new URL(path, w.location);
    request = url.searchParams;
    const directory = url.pathname.endsWith('/streamers');
    const data = {
      total: directory ? 2 : 0, results: directory ? streamers : [],
      profile: request.has('profile') ? profile : null,
      similar: request.get('q') === 'Alcie' ? ['Alice'] : [],
      alternatives: [{remove: ['dur', 'source'], count: 2}],
      facets: {streamers, platforms: [{id: 'twitch', count: 2}], dur: {long: 2}, parts: {multi: 1}},
    };
    return {ok: true, json: async () => data};
  };
  w.eval(script);
  await tick();
  assert.doesNotMatch(byId('resultsHost').textContent, /Fehler:/);
  return {
    w, byId, event, find, request: () => request,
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
  w.prompt = () => 'Meine Streams';
  byId('saveFilterBtn').click();
  const saved = JSON.parse(w.localStorage.getItem('ra_search_favorites_v1')).filters[0];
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

test('profiles have direct links and calendar days filter the profile archive', async t => {
  const directory = await start(t, 'mode=streamers');
  const url = new URL(directory.find('.streamer-card a.pill-cyan').href);
  assert.equal(url.searchParams.get('profile'), 'topic:10');
  const {find, request, byId, share} = await start(t, url.search.slice(1) + '&date_mode=uploaded');
  assert.equal(find('#profilePanel h1').textContent, 'Alice');
  assert.ok(byId('streamerGroup').hidden);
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
