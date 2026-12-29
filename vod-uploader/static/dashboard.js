let sseSource = null;
let lastLogs = [];
let lastLogsSignature = '';
let logLevelFilter = 'ALL';
let logSearchQuery = '';
let clearedLogCount = 0;
let currentView = 'ops';
let channelUsername = '';
let n8nButtonsRendered = false;
let lastJobs = [];
let jobStatusFilter = 'ALL';
let jobSourceFilter = 'ALL';
let jobSearchQuery = '';
let lastJobsSignature = '';

const N8N_LABELS = {
  karbfenchieff: 'Karbfen',
  karpfenchieff: 'Karpfen',
  ripperchieff: 'Ripper',
};

function showToast(message, kind = 'ok', durationMs = 3800) {
  const stack = document.getElementById('toastStack');
  if (!stack) return;
  const el = document.createElement('div');
  el.className = `toast toast-${kind}`;
  const icon = kind === 'ok' ? '✓' : (kind === 'warn' ? '!' : '✕');
  el.innerHTML = `<span style="font-weight:700;">${icon}</span><span>${escapeHtml(message)}</span>`;
  stack.appendChild(el);
  setTimeout(() => {
    el.style.opacity = '0';
    el.style.transition = 'opacity 0.2s';
    setTimeout(() => el.remove(), 220);
  }, durationMs);
}

function setConnectionState(state, label) {
  const dot = document.getElementById('connDot');
  const text = document.getElementById('connLabel');
  if (dot) dot.className = `conn-dot conn-${state}`;
  if (text) text.innerText = label;
}

function formatTs(ts) {
  if (!ts) return '–';
  const d = new Date(ts * 1000);
  return d.toLocaleString('de-DE', {
    day: '2-digit',
    month: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function renderActiveJob(job) {
  const container = document.getElementById('activeJobContainer');
  const panel = document.getElementById('activeUploadPanel');
  const badge = document.getElementById('activeBadge');
  const hint = document.getElementById('activeSummaryHint');

  if (!job) {
    if (panel) panel.classList.remove('panel-active-live');
    badge.className = 'badge badge-idle';
    badge.innerText = 'IDLE';
    if (hint) hint.innerText = 'Bereit für neue Jobs';
    container.innerHTML = `
      <div class="empty-state">
        <div class="empty-icon" aria-hidden="true">
          <svg viewBox="0 0 24 24"><path d="M12 3a1 1 0 011 1v9.59l2.3-2.3a1 1 0 111.4 1.42l-4 4a1 1 0 01-1.4 0l-4-4a1 1 0 111.4-1.42l2.3 2.3V4a1 1 0 011-1zM5 18a1 1 0 011 1v1h12v-1a1 1 0 112 0v2a1 1 0 01-1 1H5a1 1 0 01-1-1v-2a1 1 0 011-1z"/></svg>
        </div>
        <div class="empty-title">Gerade kein aktiver Upload</div>
        <div class="empty-sub">Neue Jobs aus Streamrecorder, RSS oder API erscheinen hier in Echtzeit.</div>
      </div>
    `;
    return;
  }

  if (panel) panel.classList.add('panel-active-live');
  badge.className = 'badge badge-live';
  badge.innerText = job.stage === 'cancelling' ? 'ABBRUCH' : 'AKTIV';
  const pct = Math.max(0, Math.min(100, Number(job.pct) || 0));
  if (hint) hint.innerText = `${job.streamer || 'Job'} · ${pct}%`;

  const streamerInitial = (job.streamer || '?').charAt(0).toUpperCase();
  const doneMb = Math.round((job.bytes_done || 0) / (1024 * 1024));
  const totalMb = Math.round((job.bytes_total || 0) / (1024 * 1024));
  const speed = job.speed_mbps ? `${job.speed_mbps.toFixed(1)} MB/s` : '';
  const eta = job.eta_seconds ? `${Math.round(job.eta_seconds)}s Rest` : '';
  const partInfo = job.total_parts > 1 ? `Teil ${job.current_part}/${job.total_parts}` : '';

  container.innerHTML = `
    <div class="active-job">
      <div class="job-meta">
        <div class="streamer-avatar">${escapeHtml(streamerInitial)}</div>
        <div class="job-details">
          <h3>${escapeHtml(job.streamer || 'Unbekannt')}</h3>
          <div class="job-sub">
            <span>${escapeHtml(job.title || 'Kein Titel')}</span>
            <code>${escapeHtml(job.job_id || '')}</code>
            ${job.source ? `<span class="status-row-tag">${escapeHtml(job.source)}</span>` : ''}
          </div>
        </div>
      </div>

      <div class="progress-box">
        <div class="progress-header">
          <span class="progress-stage">${escapeHtml(job.stage_label || 'In Bearbeitung…')}</span>
          <span class="progress-pct">${pct}%</span>
        </div>
        <div class="bar-bg">
          <div class="bar-fill" style="width: ${pct}%"></div>
        </div>
        <div class="progress-footer">
          <span>${doneMb} / ${totalMb > 0 ? totalMb + ' MB' : '…'}${partInfo ? ' · ' + partInfo : ''}</span>
          <span>${[speed, eta].filter(Boolean).join(' · ') || 'läuft…'}</span>
        </div>
      </div>

      <div class="job-actions">
        ${job.stage === 'cancelling'
          ? `<button type="button" class="btn btn-danger" data-force-cancel-key="${escapeHtml(job.key || '')}">Abbruch erzwingen</button>`
          : `<button type="button" class="btn btn-danger" data-cancel-key="${escapeHtml(job.key || '')}">Job abbrechen</button>`}
      </div>
    </div>
  `;
}

function renderQueue(queue) {
  const list = document.getElementById('queueList');
  const badge = document.getElementById('queueBadge');
  const safeQueue = Array.isArray(queue) ? queue : [];
  badge.innerText = `${safeQueue.length} wartend`;

  if (safeQueue.length === 0) {
    list.innerHTML = '<div class="empty-state empty-compact"><div class="empty-sub">Keine wartenden VODs.</div></div>';
    return;
  }

  list.innerHTML = safeQueue.map((item, idx) => `
    <div class="queue-item">
      <div class="queue-item-left">
        <div class="queue-name">${escapeHtml(item.streamer || 'Unbekannt')}</div>
        <div class="queue-title">${escapeHtml(item.title || 'Kein Titel')}</div>
      </div>
      <div class="queue-item-right">
        <span class="queue-pos">#${idx + 1}</span>
        <button type="button" class="btn btn-danger btn-sm" title="Job abbrechen" data-cancel-key="${escapeHtml(item.key || '')}">✕</button>
      </div>
    </div>
  `).join('');
}

async function cancelJob(key, btn, force = false) {
  if (!key) return;
  const prompt = force
    ? 'Abbruch sofort erzwingen?\nDer laufende Task und offene notube-Verbindungen werden hart getrennt.'
    : 'Job wirklich abbrechen?\nBereits nach Telegram hochgeladene Teile werden wieder gelöscht.';
  if (!confirm(prompt)) {
    return;
  }
  const original = btn ? btn.innerText : '';
  if (btn) {
    btn.disabled = true;
    btn.innerText = '…';
  }
  try {
    const res = await fetch('/voduploader/api/jobs/cancel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key, force }),
    });
    if (res.status === 401) {
      window.location.href = '/voduploader';
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json().catch(() => ({}));
    showToast(
      data.status === 'force_cancelling' ? 'Erzwungener Abbruch ausgelöst.' : 'Abbruch angefordert.',
      'warn'
    );
    setTimeout(refreshStatus, 500);
  } catch (e) {
    if (btn) {
      btn.disabled = false;
      btn.innerText = original;
    }
    showToast(`Abbruch fehlgeschlagen (${e.message}).`, 'err');
  }
}

function buildTopicUrl(topicId) {
  if (channelUsername) {
    return `https://t.me/${encodeURIComponent(channelUsername)}/${encodeURIComponent(topicId)}`;
  }
  return `https://t.me/RippersArchiv/${encodeURIComponent(topicId)}`;
}

function renderHistory(history) {
  const tbody = document.getElementById('historyTableBody');
  const count = document.getElementById('historyCount');
  const hint = document.getElementById('historySummaryHint');
  const rows = Array.isArray(history) ? history : [];

  count.innerText = `${rows.length} Einträge`;
  if (hint) hint.innerText = `${rows.length} in dieser Session`;

  if (rows.length === 0) {
    tbody.innerHTML = '<tr><td colspan="6" class="table-empty">Noch keine VODs in dieser Session hochgeladen.</td></tr>';
    return;
  }

  tbody.innerHTML = rows.map(item => {
    let statusBadge = '<span class="status-pill status-pill-err">✗ Fehler</span>';
    if (item.status === 'success') statusBadge = '<span class="status-pill status-pill-ok">✓ Fertig</span>';
    else if (item.status === 'cancelled') statusBadge = '<span class="status-pill status-pill-warn">⊘ Abgebrochen</span>';

    const topicCell = item.topic_id
      ? `<a class="topic-link" href="${buildTopicUrl(item.topic_id)}" target="_blank" rel="noopener">${escapeHtml(item.topic_name || ('Topic #' + item.topic_id))}</a>`
      : '<span class="muted-sm">–</span>';

    return `
      <tr>
        <td data-label="Zeit" class="muted-sm">${escapeHtml(item.finished_at || '')}</td>
        <td data-label="Streamer" style="font-weight:600;color:var(--text);">${escapeHtml(item.streamer || '')}</td>
        <td data-label="Titel">${escapeHtml(item.title || '')}</td>
        <td data-label="Größe" class="muted-sm">${item.parts || 1}× · ${item.total_size_mb || '?'} MB</td>
        <td data-label="Ziel-Topic">${topicCell}</td>
        <td data-label="Status">${statusBadge}</td>
      </tr>
    `;
  }).join('');
}

function getVisibleLogs(logs) {
  const q = logSearchQuery.trim().toLowerCase();
  return logs.slice(clearedLogCount).filter(line => {
    if (logLevelFilter !== 'ALL' && (line.level || 'INFO').toUpperCase() !== logLevelFilter) {
      return false;
    }
    if (q) {
      const hay = `${line.time || ''} ${line.level || ''} ${line.message || ''}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function renderLogs(logs) {
  const safeLogs = Array.isArray(logs) ? logs : [];
  const sig = `${safeLogs.length}:${safeLogs.length ? safeLogs[safeLogs.length - 1].time + safeLogs[safeLogs.length - 1].message : ''}:${logLevelFilter}:${logSearchQuery}:${clearedLogCount}`;
  if (sig === lastLogsSignature) return;
  lastLogs = safeLogs;
  lastLogsSignature = sig;

  const errorCount = safeLogs.slice(clearedLogCount).filter(l => (l.level || '').toUpperCase() === 'ERROR').length;
  const errBadge = document.getElementById('tabBadgeErrors');
  if (errBadge) {
    errBadge.style.display = errorCount > 0 ? 'inline-flex' : 'none';
    errBadge.innerText = String(errorCount);
  }

  const consoleEl = document.getElementById('logsConsole');
  const autoScroll = document.getElementById('autoScrollToggle')?.checked ?? true;
  const visible = getVisibleLogs(safeLogs);

  if (visible.length === 0) {
    consoleEl.innerHTML = '<div class="log-placeholder">Keine Log-Einträge für diesen Filter.</div>';
    return;
  }

  consoleEl.innerHTML = visible.map(line => {
    const level = (line.level || 'INFO').toUpperCase();
    let lvlClass = 'log-info';
    if (level === 'WARNING') lvlClass = 'log-warning';
    if (level === 'ERROR') lvlClass = 'log-error';
    return `
      <div class="log-line">
        <span class="log-time">${escapeHtml(line.time || '')}</span>
        <span class="log-lvl ${lvlClass}">${escapeHtml(level)}</span>
        <span>${escapeHtml(line.message || '')}</span>
      </div>
    `;
  }).join('');

  if (autoScroll) {
    consoleEl.scrollTop = consoleEl.scrollHeight;
  }
}

function formatElapsed(startedAtSec) {
  if (!startedAtSec) return '';
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - Number(startedAtSec)));
  const h = Math.floor(diff / 3600);
  const m = Math.floor((diff % 3600) / 60);
  const s = diff % 60;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${s}s`;
  return `${s}s`;
}

let lastRssEnabled = null;

function renderRss(rss) {
  if (!rss) return;
  const counts = rss.counts || {};
  const feeds = rss.feeds || [];
  const badge = document.getElementById('rssBadge');
  lastRssEnabled = Boolean(rss.enabled);

  const toggleBtn = document.getElementById('rssToggleBtn');
  if (toggleBtn && !toggleBtn.disabled) {
    toggleBtn.innerText = rss.enabled ? 'Ausschalten' : 'Einschalten';
    toggleBtn.className = rss.enabled ? 'btn btn-ghost' : 'btn btn-primary';
    toggleBtn.title = rss.enabled
      ? 'RSS-Poller dauerhaft ausschalten (bricht laufende RSS-Jobs ab)'
      : 'RSS-Poller wieder einschalten';
  }
  const rssCheckBtn = document.getElementById('rssBtn');
  const rssBackfillBtn = document.getElementById('rssBackfillBtn');
  if (rssCheckBtn) rssCheckBtn.disabled = !rss.enabled;
  if (rssBackfillBtn) rssBackfillBtn.disabled = !rss.enabled;

  const abortBtn = document.getElementById('rssAbortBtn');
  const isBusy = Boolean(rss.running || rss.processing || rss.current_item);
  if (abortBtn) abortBtn.style.display = isBusy ? '' : 'none';

  const currentBox = document.getElementById('rssCurrentItem');
  if (currentBox) {
    const cur = rss.current_item;
    if (cur) {
      const elapsed = formatElapsed(cur.started_at);
      currentBox.style.display = '';
      currentBox.innerHTML = `
        <div class="status-row-left">
          <span class="status-dot status-dot-live"></span>
          <span class="status-row-name">${escapeHtml(cur.channel || 'RSS')}</span>
          <span class="status-row-tag">${escapeHtml(cur.stage || 'processing')}</span>
        </div>
        <span class="status-row-meta" title="${escapeHtml(cur.title || '')}">${escapeHtml(cur.title || '')}${elapsed ? ' · ' + elapsed : ''}</span>
      `;
    } else {
      currentBox.style.display = 'none';
      currentBox.innerHTML = '';
    }
  }

  document.getElementById('rssFeeds').innerText = feeds.length;
  document.getElementById('rssArchived').innerText = counts.archived || 0;
  document.getElementById('rssSkipped').innerText = counts.skipped || 0;
  document.getElementById('rssFailed').innerText = (counts.failed || 0) + (counts.retry || 0) + (counts.live || 0);
  document.getElementById('rssLastRun').innerText = formatTs(rss.last_poll_finished);

  const notube = rss.notube || {};
  const notubeFormat = notube.format ? `Format ${notube.format}` : '';

  if (!rss.enabled) {
    badge.className = 'badge badge-idle';
    badge.innerText = 'AUS';
  } else if (notube.cookies_file && notube.cookies_exists === false) {
    badge.className = 'badge badge-err';
    badge.innerText = 'COOKIE FEHLT';
    badge.title = notube.cookies_file;
  } else if (rss.blocked_until && rss.blocked_until > Date.now() / 1000) {
    badge.className = 'badge badge-warn';
    badge.innerText = 'PAUSE';
    badge.title = 'notube/YouTube-Pause aktiv – Cookies bzw. Limit prüfen';
  } else if (rss.running) {
    badge.className = 'badge badge-live';
    badge.innerText = rss.processing ? 'VERARBEITET' : 'LÄUFT';
    badge.title = notubeFormat;
  } else if (rss.last_error) {
    badge.className = 'badge badge-err';
    badge.innerText = 'FEHLER';
    badge.title = rss.last_error;
  } else if (notube.plus) {
    badge.className = 'badge badge-ok';
    badge.innerText = 'PLUS';
    badge.title = notubeFormat || 'Plus-Session aktiv';
  } else {
    badge.className = 'badge badge-idle';
    badge.innerText = 'FREE';
    badge.title = notube.last_error || notubeFormat || 'Kein Plus-Abo erkannt';
  }

  const list = document.getElementById('rssFeedList');
  if (!feeds.length) {
    list.innerHTML = '<div class="empty-state empty-compact"><div class="empty-sub">Keine RSS-Feeds geladen.</div></div>';
    return;
  }

  list.innerHTML = feeds.map(feed => {
    const dot = feed.error ? 'status-dot-err' : (feed.last_check ? 'status-dot-ok' : 'status-dot-idle');
    const info = feed.error
      ? escapeHtml(feed.error)
      : `${feed.items || 0} Items${feed.last_check ? ' · ' + formatTs(feed.last_check) : ''}`;
    return `
      <div class="status-row">
        <div class="status-row-left">
          <span class="status-dot ${dot}"></span>
          <span class="status-row-name">${escapeHtml(feed.title)}</span>
          ${feed.bundle ? '<span class="status-row-tag">Bundle</span>' : ''}
        </div>
        <span class="status-row-meta" title="${info}">${info}</span>
      </div>
    `;
  }).join('');
}

function renderStreamrecorder(sr) {
  if (!sr) return;
  const accounts = sr.accounts || [];
  const totals = sr.totals || {};

  document.getElementById('srAccounts').innerText = accounts.length;
  document.getElementById('srFound').innerText = totals.found || 0;
  document.getElementById('srEnqueued').innerText = totals.enqueued || 0;
  document.getElementById('srShadow').innerText = `${totals.shadow || 0} / ${totals.duplicates || 0}`;
  document.getElementById('srLastRun').innerText = formatTs(sr.last_poll_finished);

  const badge = document.getElementById('srBadge');
  const btn = document.getElementById('srBtn');
  if (btn) btn.title = sr.enabled ? 'Streamrecorder-Poller sofort starten' : 'STREAMRECORDER_ENABLED ist false';

  if (!sr.enabled) {
    badge.className = 'badge badge-idle';
    badge.innerText = 'AUS';
  } else if (sr.running) {
    badge.className = 'badge badge-live';
    badge.innerText = sr.shadow_mode ? 'SHADOW LÄUFT' : 'LÄUFT';
  } else if (sr.last_error) {
    badge.className = 'badge badge-err';
    badge.innerText = 'FEHLER';
    badge.title = sr.last_error;
  } else if (sr.shadow_mode) {
    badge.className = 'badge badge-warn';
    badge.innerText = 'SHADOW-MODE';
    badge.title = 'Loggt nur gefundene Videos – keine doppelten Uploads mit n8n.';
  } else {
    badge.className = 'badge badge-ok';
    badge.innerText = 'AKTIV';
  }

  const list = document.getElementById('srAccountList');
  if (!accounts.length) {
    list.innerHTML = '<div class="empty-state empty-compact"><div class="empty-sub">Keine Streamrecorder-Accounts konfiguriert.</div></div>';
    return;
  }

  list.innerHTML = accounts.map(acc => {
    const dot = acc.ok === false ? 'status-dot-err' : (acc.ok === true ? 'status-dot-ok' : 'status-dot-idle');
    const info = acc.error
      ? escapeHtml(acc.error)
      : `${acc.targets || 0} Targets${acc.checked_at ? ' · ' + formatTs(acc.checked_at) : ''}`;
    return `
      <div class="status-row">
        <div class="status-row-left">
          <span class="status-dot ${dot}"></span>
          <span class="status-row-name">${escapeHtml(acc.account)}</span>
        </div>
        <span class="status-row-meta" title="${info}">${info}</span>
      </div>
    `;
  }).join('');
}

function updatePollerSummary(data) {
  const el = document.getElementById('pollerSummaryHint');
  if (!el) return;
  const parts = [];
  if (data.streamrecorder?.enabled) {
    parts.push(data.streamrecorder.shadow_mode ? 'SR Shadow' : 'SR aktiv');
  } else {
    parts.push('SR aus');
  }
  if (data.rss?.enabled) parts.push('RSS aktiv');
  else parts.push('RSS aus');
  el.innerText = parts.join(' · ');
}

function renderN8nButtons(names) {
  if (n8nButtonsRendered || !Array.isArray(names) || names.length === 0) return;
  const box = document.getElementById('n8nButtons');
  if (!box) return;
  box.innerHTML = names.map(name => {
    const label = N8N_LABELS[name] || name;
    return `<button type="button" class="btn btn-ghost" data-n8n-name="${escapeHtml(name)}">${escapeHtml(label)}</button>`;
  }).join('');
  const card = document.getElementById('n8nCard');
  if (card) card.style.display = 'block';
  n8nButtonsRendered = true;
}

async function runActionButton(btn, url, options, messages) {
  if (!btn) return;
  const original = btn.innerText;
  btn.disabled = true;
  btn.innerText = 'Startet…';
  try {
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (res.status === 401) {
      showToast('Session abgelaufen – bitte neu anmelden.', 'err');
      setTimeout(() => { window.location.href = '/voduploader'; }, 900);
      return;
    }
    if (res.ok) {
      showToast(messages.ok(data), 'ok');
      setTimeout(refreshStatus, 500);
    } else if (res.status === 409 || data.status === 'busy') {
      showToast(messages.busy || 'Läuft bereits.', 'warn');
    } else if (res.status === 429) {
      showToast('Bitte kurz warten (Cooldown aktiv).', 'warn');
    } else if (res.status === 503 || data.status === 'disabled') {
      showToast(messages.disabled || 'Funktion ist deaktiviert.', 'warn');
    } else {
      showToast(data.error || `Fehler (HTTP ${res.status})`, 'err');
    }
  } catch (e) {
    console.error('Action failed:', url, e);
    showToast(`Verbindungsfehler (${e.message}).`, 'err');
  } finally {
    setTimeout(() => {
      btn.disabled = false;
      if (!messages.preserveLabel) btn.innerText = original;
    }, 600);
  }
}

function toggleRss() {
  const target = lastRssEnabled === null ? false : !lastRssEnabled;
  if (!target && !confirm('RSS-Poller wirklich ausschalten?\nLaufende RSS-Jobs und die RSS-Warteschlange werden sofort abgebrochen.')) {
    return;
  }
  return runActionButton(
    document.getElementById('rssToggleBtn'),
    '/voduploader/api/rss/toggle',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: target, abort_active: !target }),
    },
    {
      ok: d => d.enabled ? 'RSS-Poller eingeschaltet.' : 'RSS-Poller ausgeschaltet.',
      preserveLabel: true,
    }
  );
}

function abortRss() {
  if (!confirm('Laufenden RSS-Poll bzw. das hängende RSS-Item sofort abbrechen?')) {
    return;
  }
  return runActionButton(
    document.getElementById('rssAbortBtn'),
    '/voduploader/api/rss/abort',
    { method: 'POST' },
    {
      ok: () => 'RSS-Abbruch ausgeführt.',
    }
  );
}

function triggerRss() {
  return runActionButton(
    document.getElementById('rssBtn'),
    '/voduploader/rss/check',
    { method: 'POST' },
    {
      ok: () => 'RSS-Prüfung gestartet.',
      busy: 'RSS-Prüfung läuft bereits.',
      disabled: 'RSS-Archiv ist deaktiviert (RSS_ENABLED=false).',
    }
  );
}

function triggerRssBackfill() {
  return runActionButton(
    document.getElementById('rssBackfillBtn'),
    '/voduploader/rss/backfill?limit=10',
    { method: 'POST' },
    {
      ok: () => 'RSS-Backfill (10 Items) gestartet.',
      busy: 'RSS-Prüfung läuft bereits.',
      disabled: 'RSS-Archiv ist deaktiviert.',
    }
  );
}

function resetRssRetries() {
  return runActionButton(
    document.getElementById('rssRetryBtn'),
    '/voduploader/api/rss/retry',
    { method: 'POST' },
    {
      ok: d => `${d.reset || 0} Retry-Einträge zurückgesetzt.`,
      disabled: 'RSS-Archiv ist deaktiviert.',
    }
  );
}

function triggerStreamrecorder() {
  return runActionButton(
    document.getElementById('srBtn'),
    '/voduploader/api/streamrecorder/check',
    { method: 'POST' },
    {
      ok: () => 'Streamrecorder-Poller gestartet.',
      busy: 'Streamrecorder-Poller läuft bereits.',
      disabled: 'Streamrecorder-Poller ist deaktiviert (STREAMRECORDER_ENABLED=false).',
    }
  );
}

function triggerN8n(name, btn) {
  return runActionButton(
    btn,
    `/voduploader/n8n/run?name=${encodeURIComponent(name)}`,
    { method: 'POST' },
    {
      ok: () => `n8n-Workflow „${N8N_LABELS[name] || name}“ gestartet.`,
      disabled: 'n8n-Webhooks sind nicht konfiguriert.',
    }
  );
}

function renderDisk(disk) {
  const valEl = document.getElementById('diskFree');
  const hintEl = document.getElementById('diskHint');
  const barEl = document.getElementById('diskProgressFill');
  if (!valEl || !hintEl || !disk) return;
  const freeGb = Number(disk.free_gb || 0).toFixed(1);
  const usedPct = Math.max(0, Math.min(100, Number(disk.used_pct || 0)));
  valEl.innerText = `${freeGb} GiB`;
  valEl.className = 'kpi-value ' + (disk.low ? 'kpi-err' : (Number(disk.free_pct) < 20 ? 'kpi-warn' : 'kpi-ok'));
  hintEl.innerText = `${usedPct}% belegt · Min ${disk.min_free_gb ?? 5} GiB`;
  if (barEl) {
    barEl.style.width = `${usedPct}%`;
    barEl.className = 'kpi-bar-fill' + (disk.low ? ' is-err' : (Number(disk.free_pct) < 20 ? ' is-warn' : ''));
  }
}

function renderCookieSummary(summary) {
  const el = document.getElementById('cookieLightSummary');
  if (!el || !summary) return;
  const g = Number(summary.green || 0);
  const y = Number(summary.yellow || 0);
  const r = Number(summary.red || 0);
  el.innerHTML = `
    <span class="cookie-dots" title="Grün: ${g} · Gelb: ${y} · Rot: ${r}">
      <span class="cookie-dot-item"><span class="c-dot c-dot-green"></span>${g}</span>
      <span class="cookie-dot-item"><span class="c-dot c-dot-yellow"></span>${y}</span>
      <span class="cookie-dot-item"><span class="c-dot c-dot-red"></span>${r}</span>
    </span>
  `;
}

function renderJobsTable(jobs) {
  const list = Array.isArray(jobs) ? jobs : [];
  lastJobs = list;

  const q = jobSearchQuery.trim().toLowerCase();
  const filtered = list.filter(job => {
    const st = String(job.status || '').toLowerCase();
    if (jobStatusFilter === 'active' && !['queued', 'running'].includes(st)) return false;
    if (jobStatusFilter === 'failed' && !['failed', 'paused'].includes(st)) return false;
    if (jobSourceFilter !== 'ALL' && String(job.source || '').toLowerCase() !== jobSourceFilter) return false;
    if (q) {
      const hay = `${job.streamer || ''} ${job.title || ''} ${job.account || ''} ${job.job_id || ''}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const sig = JSON.stringify([jobStatusFilter, jobSourceFilter, q, filtered.map(j => [j.key, j.status, j.stage, j.error, j.uploaded_parts, j.total_parts, j.downloaded, j.attempts])]);
  if (sig === lastJobsSignature) return;
  lastJobsSignature = sig;

  const tbody = document.getElementById('jobsTableBody');
  if (!tbody) return;
  if (!filtered.length) {
    tbody.innerHTML = '<tr><td colspan="6" class="table-empty">Keine passenden offenen oder fehlgeschlagenen Jobs.</td></tr>';
    return;
  }

  tbody.innerHTML = filtered.map(job => {
    const st = String(job.status || '').toLowerCase();
    let badge = '<span class="status-pill status-pill-warn">Wartend</span>';
    if (st === 'running') badge = '<span class="badge badge-live">Läuft</span>';
    else if (st === 'paused') badge = '<span class="status-pill status-pill-warn">Pausiert</span>';
    else if (st === 'failed') badge = '<span class="status-pill status-pill-err">Fehler</span>';

    const progressParts = [];
    if (job.downloaded) progressParts.push('Download fertig');
    if (job.total_parts > 0) progressParts.push(`${job.uploaded_parts || 0}/${job.total_parts} Teile`);
    else if (job.uploaded_parts > 0) progressParts.push(`${job.uploaded_parts} hochgeladen`);
    if (job.attempts > 1) progressParts.push(`Versuch ${job.attempts}`);
    const progressText = progressParts.join(' · ') || job.stage || 'wartet';

    const srcLabel = escapeHtml(job.source || 'api') + (job.account ? ` · ${escapeHtml(job.account)}` : '');
    const errText = job.error || '';
    const errClass = st === 'paused' ? 'job-err-cell is-paused' : 'job-err-cell';

    let actionHtml = '';
    if (st === 'failed' || st === 'paused') {
      actionHtml = `<button type="button" class="btn btn-primary btn-sm" data-retry-key="${escapeHtml(job.key)}">↻ Retry</button>`;
    } else if (st === 'queued' || st === 'running') {
      actionHtml = `<button type="button" class="btn btn-danger btn-sm" data-cancel-key="${escapeHtml(job.key)}">Abbrechen</button>`;
    }

    return `
      <tr>
        <td data-label="Status">${badge}</td>
        <td data-label="Quelle" class="muted-sm">${srcLabel}</td>
        <td data-label="Streamer" style="font-weight:600;color:var(--text);">${escapeHtml(job.streamer || 'Unbekannt')}</td>
        <td data-label="Titel / Fortschritt">
          <div style="color:var(--text);">${escapeHtml(job.title || 'Kein Titel')}</div>
          <div class="muted-sm">${escapeHtml(progressText)}</div>
        </td>
        <td data-label="Hinweis / Fehler" class="${errClass}" title="${escapeHtml(errText)}">${escapeHtml(errText || '–')}</td>
        <td data-label="Aktion">${actionHtml}</td>
      </tr>
    `;
  }).join('');
}

async function retryJob(key, btn) {
  if (!key) return;
  const original = btn ? btn.innerText : '';
  if (btn) {
    btn.disabled = true;
    btn.innerText = '…';
  }
  try {
    const res = await fetch('/voduploader/api/jobs/retry', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key }),
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 401) {
      window.location.href = '/voduploader';
      return;
    }
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    showToast('Job erneut eingereiht – bereits erledigte Schritte werden übersprungen.', 'ok');
    lastJobsSignature = '';
    setTimeout(refreshStatus, 400);
  } catch (e) {
    if (btn) {
      btn.disabled = false;
      btn.innerText = original;
    }
    showToast(`Retry fehlgeschlagen (${e.message}).`, 'err');
  }
}

function applyDashboardData(data) {
  if (!data || typeof data !== 'object') return;
  if (data.channel_username) channelUsername = data.channel_username;
  if (data.user) document.getElementById('userName').innerText = data.user;
  if (data.queue_count !== undefined) document.getElementById('queueCount').innerText = `${data.queue_count} Jobs`;
  if (data.topic_count !== undefined) document.getElementById('topicCount').innerText = `${data.topic_count}`;
  if (data.disk !== undefined) renderDisk(data.disk);
  if (data.cookies !== undefined) renderCookieSummary(data.cookies);
  if (data.jobs !== undefined) renderJobsTable(data.jobs);
  if (data.active_job !== undefined) renderActiveJob(data.active_job);
  if (data.queue !== undefined) renderQueue(data.queue);
  if (data.history !== undefined) renderHistory(data.history);
  if (data.logs !== undefined) renderLogs(data.logs);
  if (data.rss !== undefined) renderRss(data.rss);
  if (data.streamrecorder !== undefined) renderStreamrecorder(data.streamrecorder);
  if (data.n8n_workflows !== undefined) renderN8nButtons(data.n8n_workflows);
  updatePollerSummary(data);
  updateViewBadges(data);
}

function updateViewBadges(data) {
  const jobs = Array.isArray(data.jobs) ? data.jobs : lastJobs;
  const failedCount = jobs.filter(j => ['failed', 'paused'].includes((j.status || '').toLowerCase())).length;
  const failedBadge = document.getElementById('tabBadgeFailed');
  if (failedBadge) {
    failedBadge.style.display = failedCount > 0 ? 'inline-flex' : 'none';
    failedBadge.innerText = String(failedCount);
  }
  const rssFailed = Number(data.rss?.counts?.failed || 0) + Number(data.rss?.counts?.retry || 0);
  const srcBadge = document.getElementById('tabBadgeSources');
  if (srcBadge) {
    srcBadge.style.display = rssFailed > 0 ? 'inline-flex' : 'none';
    srcBadge.innerText = String(rssFailed);
  }
}

function applyDashboardView(view) {
  const valid = ['ops', 'sources', 'logs', 'all'];
  currentView = valid.includes(view) ? view : 'ops';
  try {
    localStorage.setItem('vod_dashboard_view', currentView);
  } catch (e) {}

  document.querySelectorAll('.view-tab[data-view]').forEach(btn => {
    const active = btn.dataset.view === currentView;
    btn.classList.toggle('is-active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });

  document.querySelectorAll('[data-section]').forEach(sec => {
    const show = currentView === 'all' || sec.dataset.section === currentView;
    sec.classList.toggle('is-view-hidden', !show);
  });

  const logsPanel = document.getElementById('logsPanel');
  if (logsPanel) {
    logsPanel.classList.toggle('logs-expanded', currentView === 'logs');
  }
}

async function refreshStatus() {
  try {
    const res = await fetch('/voduploader/api/status', { cache: 'no-store' });
    if (res.status === 401) {
      window.location.href = '/voduploader';
      return;
    }
    if (!res.ok) return;
    const data = await res.json();
    applyDashboardData(data);
  } catch (e) {
    console.warn('Status-Refresh fehlgeschlagen:', e);
  }
}

function connectSSE() {
  if (sseSource) sseSource.close();
  setConnectionState('connecting', 'Verbindet…');
  sseSource = new EventSource('/voduploader/api/events');

  sseSource.onopen = function() {
    setConnectionState('live', 'Live');
  };

  sseSource.onmessage = function(e) {
    try {
      setConnectionState('live', 'Live');
      applyDashboardData(JSON.parse(e.data));
    } catch (err) {}
  };

  sseSource.onerror = function() {
    setConnectionState('offline', 'Neuverbindung…');
    sseSource.close();
    setTimeout(connectSSE, 3000);
  };
}

function bindEvents() {
  document.getElementById('logoutBtn')?.addEventListener('click', () => logout());
  document.getElementById('srBtn')?.addEventListener('click', triggerStreamrecorder);
  document.getElementById('rssBtn')?.addEventListener('click', triggerRss);
  document.getElementById('rssToggleBtn')?.addEventListener('click', toggleRss);
  document.getElementById('rssAbortBtn')?.addEventListener('click', abortRss);
  document.getElementById('rssBackfillBtn')?.addEventListener('click', triggerRssBackfill);
  document.getElementById('rssRetryBtn')?.addEventListener('click', resetRssRetries);

  document.getElementById('clearLogsBtn')?.addEventListener('click', () => {
    clearedLogCount = lastLogs.length;
    lastLogsSignature = '';
    renderLogs(lastLogs);
  });

  document.getElementById('copyLogsBtn')?.addEventListener('click', async () => {
    const visible = getVisibleLogs(lastLogs);
    const text = visible.map(l => `${l.time || ''} ${(l.level || 'INFO').toUpperCase()} ${l.message || ''}`).join('\n');
    if (!text) {
      showToast('Keine sichtbaren Logs zum Kopieren.', 'warn');
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      showToast(`${visible.length} Log-Zeilen kopiert.`, 'ok');
    } catch (e) {
      showToast('Kopieren fehlgeschlagen (Zwischenablage blockiert).', 'err');
    }
  });

  document.getElementById('logSearchInput')?.addEventListener('input', e => {
    logSearchQuery = e.target.value || '';
    lastLogsSignature = '';
    renderLogs(lastLogs);
  });

  document.querySelectorAll('.view-tab[data-view]').forEach(btn => {
    btn.addEventListener('click', () => applyDashboardView(btn.dataset.view || 'ops'));
  });

  document.querySelectorAll('.seg-btn[data-level]').forEach(btn => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('.seg-btn[data-level]').forEach(b => b.classList.remove('is-active'));
      btn.classList.add('is-active');
      logLevelFilter = btn.dataset.level || 'ALL';
      lastLogsSignature = '';
      renderLogs(lastLogs);
    });
  });

  document.querySelectorAll('.seg-btn[data-job-status]').forEach(btn => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('.seg-btn[data-job-status]').forEach(b => b.classList.remove('is-active'));
      btn.classList.add('is-active');
      jobStatusFilter = btn.dataset.jobStatus || 'ALL';
      lastJobsSignature = '';
      renderJobsTable(lastJobs);
    });
  });

  document.getElementById('jobSourceFilter')?.addEventListener('change', e => {
    jobSourceFilter = e.target.value || 'ALL';
    lastJobsSignature = '';
    renderJobsTable(lastJobs);
  });

  document.getElementById('jobSearchInput')?.addEventListener('input', e => {
    jobSearchQuery = e.target.value || '';
    lastJobsSignature = '';
    renderJobsTable(lastJobs);
  });

  // Delegierte Klicks für dynamisch gerenderte Cancel-, Retry- & n8n-Buttons
  document.addEventListener('click', e => {
    const retryBtn = e.target.closest('[data-retry-key]');
    if (retryBtn) {
      retryJob(retryBtn.dataset.retryKey, retryBtn);
      return;
    }
    const forceCancelBtn = e.target.closest('[data-force-cancel-key]');
    if (forceCancelBtn) {
      cancelJob(forceCancelBtn.dataset.forceCancelKey, forceCancelBtn, true);
      return;
    }
    const cancelBtn = e.target.closest('[data-cancel-key]');
    if (cancelBtn) {
      cancelJob(cancelBtn.dataset.cancelKey, cancelBtn, false);
      return;
    }
    const n8nBtn = e.target.closest('[data-n8n-name]');
    if (n8nBtn) {
      triggerN8n(n8nBtn.dataset.n8nName, n8nBtn);
    }
  });
}

// Globale Referenzen für Abwärtskompatibilität mit älteren Inline-Handlern
window.triggerStreamrecorder = triggerStreamrecorder;
window.triggerRss = triggerRss;
window.toggleRss = toggleRss;
window.abortRss = abortRss;
window.triggerRssBackfill = triggerRssBackfill;
window.resetRssRetries = resetRssRetries;
window.cancelJob = cancelJob;
window.triggerN8n = triggerN8n;

bindEvents();
try {
  applyDashboardView(localStorage.getItem('vod_dashboard_view') || 'ops');
} catch (e) {
  applyDashboardView('ops');
}
refreshStatus();
connectSSE();
