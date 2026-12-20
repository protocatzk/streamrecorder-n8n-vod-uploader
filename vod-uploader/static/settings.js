/* Schema-getriebene Einstellungsseite für Ripper VOD. */

let settingsPayload = { sections: [], settings: [], values: {}, runtime: {} };
let draftValues = {};
let cookiesPayload = { accounts: [], writable: true };
let cookieModalMode = 'update'; // 'update' | 'add'
let cookieModalAccount = '';
let toastTimer = null;

function showToast(message, type) {
  const el = document.getElementById('toast');
  if (!el) return;
  el.innerText = message;
  el.className = 'toast show' + (type === 'error' ? ' error' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(function() { el.className = 'toast'; }, 4500);
}

async function apiFetch(url, options) {
  const res = await fetch(url, options);
  if (res.status === 401) {
    window.location.href = '/voduploader';
    throw new Error('Nicht angemeldet.');
  }
  const data = await res.json().catch(function() { return {}; });
  if (!res.ok) {
    throw new Error(data.error || ('HTTP ' + res.status));
  }
  return data;
}

function formatTs(ts) {
  if (!ts) return '–';
  try {
    const d = typeof ts === 'number' ? new Date(ts * 1000) : new Date(ts);
    if (isNaN(d.getTime())) return '–';
    return d.toLocaleString('de-DE', {
      day: '2-digit',
      month: '2-digit',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  } catch (e) {
    return '–';
  }
}

function computeDirtyKeys() {
  const dirty = [];
  for (const spec of settingsPayload.settings || []) {
    const k = spec.key;
    if (String(draftValues[k]) !== String(settingsPayload.values[k])) {
      dirty.push(k);
    }
  }
  return dirty;
}

function updateSaveBar() {
  const bar = document.getElementById('saveBar');
  const label = document.getElementById('saveBarLabel');
  if (!bar) return;
  const dirty = computeDirtyKeys();
  if (!dirty.length) {
    bar.hidden = true;
    return;
  }
  bar.hidden = false;
  if (label) {
    label.innerText = dirty.length === 1
      ? '1 ungespeicherte Änderung'
      : dirty.length + ' ungespeicherte Änderungen';
  }
}

function renderControlHtml(spec, value) {
  const id = 'setting_' + escapeHtml(spec.key);
  if (spec.type === 'bool') {
    const checked = value ? 'checked' : '';
    return `
      <label class="switch" for="${id}">
        <input type="checkbox" id="${id}" data-setting-key="${escapeHtml(spec.key)}" data-setting-type="bool" ${checked}>
        <span class="switch-slider"></span>
      </label>
    `;
  }
  if (spec.type === 'int') {
    const min = spec.min !== undefined ? `min="${spec.min}"` : '';
    const max = spec.max !== undefined ? `max="${spec.max}"` : '';
    return `<input type="number" id="${id}" data-setting-key="${escapeHtml(spec.key)}" data-setting-type="int" value="${escapeHtml(value)}" ${min} ${max} step="1">`;
  }
  if (spec.type === 'select') {
    const opts = (spec.options || []).map(opt => {
      const selected = String(opt.value) === String(value) ? 'selected' : '';
      return `<option value="${escapeHtml(opt.value)}" ${selected}>${escapeHtml(opt.label)}</option>`;
    }).join('');
    return `<select id="${id}" data-setting-key="${escapeHtml(spec.key)}" data-setting-type="select">${opts}</select>`;
  }
  const placeholder = spec.placeholder ? `placeholder="${escapeHtml(spec.placeholder)}"` : '';
  const maxLen = spec.max_length ? `maxlength="${spec.max_length}"` : '';
  return `<input type="text" id="${id}" data-setting-key="${escapeHtml(spec.key)}" data-setting-type="str" value="${escapeHtml(value)}" ${placeholder} ${maxLen}>`;
}

function renderSectionActions(sectionId) {
  const rt = settingsPayload.runtime || {};
  if (sectionId === 'topic_index') {
    const ti = rt.topic_index || {};
    const statusText = ti.enabled
      ? `Aktiv · letzte ${ti.limit || 15} VODs pro Topic`
      : 'Deaktiviert';
    return `
      <div class="section-actions">
        <span class="section-status-text">${escapeHtml(statusText)}</span>
        <div class="section-action-btns">
          <button type="button" class="btn btn-ghost" id="refreshTopicsIndexBtn">Alle Topics jetzt aktualisieren</button>
        </div>
      </div>
    `;
  }
  if (sectionId === 'digest') {
    const dg = rt.digest || {};
    const parts = [dg.enabled ? 'Aktiv' : 'Deaktiviert'];
    if (dg.next_run_at) parts.push('Nächster Lauf: ' + formatTs(dg.next_run_at));
    if (dg.last_sent_at) parts.push('Zuletzt: ' + formatTs(dg.last_sent_at));
    return `
      <div class="section-actions">
        <span class="section-status-text">${escapeHtml(parts.join(' · '))}</span>
        <div class="section-action-btns">
          <button type="button" class="btn btn-ghost" id="digestPreviewBtn">Vorschau</button>
          <button type="button" class="btn btn-primary" id="digestSendBtn">Jetzt senden</button>
        </div>
      </div>
    `;
  }
  if (sectionId === 'disk_guard') {
    const d = rt.disk;
    if (!d) return '';
    const statusText = `${Number(d.free_gb || 0).toFixed(1)} GiB frei / ${Number(d.total_gb || 0).toFixed(1)} GiB gesamt (${d.used_pct}% belegt)`;
    return `
      <div class="section-actions">
        <span class="section-status-text">${escapeHtml(statusText)}</span>
      </div>
    `;
  }
  return '';
}

function formatDefaultHint(spec) {
  if (spec.type === 'bool') return spec.default ? 'Standard: An' : 'Standard: Aus';
  if (spec.type === 'select') {
    const found = (spec.options || []).find(o => String(o.value) === String(spec.default));
    return 'Standard: ' + (found ? found.label : spec.default);
  }
  if (spec.default === '' || spec.default === null || spec.default === undefined) {
    return 'Standard: (leer)';
  }
  return 'Standard: ' + spec.default;
}

function renderSettings() {
  const nav = document.getElementById('sectionNav');
  const form = document.getElementById('settingsForm');
  const backendInfo = document.getElementById('backendInfo');
  if (backendInfo) {
    backendInfo.innerText = 'Speicher: ' + (settingsPayload.backend === 'sqlite' ? 'SQLite' : 'JSON');
  }
  if (settingsPayload.user) {
    const userEl = document.getElementById('userName');
    if (userEl) userEl.innerText = settingsPayload.user;
  }

  const sections = settingsPayload.sections || [];
  const settings = settingsPayload.settings || [];

  if (nav) {
    nav.innerHTML =
      '<a class="section-pill" href="#sec-cookies">Cookies &amp; Accounts</a>' +
      sections.map(sec =>
        `<a class="section-pill" href="#sec-${escapeHtml(sec.id)}">${escapeHtml(sec.title)}</a>`
      ).join('');
  }

  if (!form) return;
  form.innerHTML = sections.map(sec => {
    const rows = settings.filter(s => s.section === sec.id);
    const rowsHtml = rows.map(spec => {
      const val = draftValues[spec.key];
      const badge = spec.overridden ? '<span class="override-pill">Geändert</span>' : '';
      return `
        <div class="setting-row">
          <div class="setting-info">
            <div class="setting-label-line">
              <label class="setting-label" for="setting_${escapeHtml(spec.key)}">${escapeHtml(spec.label)}</label>
              ${badge}
            </div>
            ${spec.description ? `<p class="setting-desc">${escapeHtml(spec.description)}</p>` : ''}
            <div class="setting-default-hint">${escapeHtml(formatDefaultHint(spec))}</div>
          </div>
          <div class="setting-control">
            ${renderControlHtml(spec, val)}
          </div>
        </div>
      `;
    }).join('');

    return `
      <section class="panel" id="sec-${escapeHtml(sec.id)}">
        <header class="panel-header">
          <div>
            <h2 class="panel-title">${escapeHtml(sec.title)}</h2>
            ${sec.description ? `<p class="settings-section-desc">${escapeHtml(sec.description)}</p>` : ''}
          </div>
        </header>
        <div class="settings-list">
          ${rowsHtml}
        </div>
        ${renderSectionActions(sec.id)}
      </section>
    `;
  }).join('');

  bindDynamicActions();
  updateSaveBar();
}

function bindDynamicActions() {
  document.querySelectorAll('[data-setting-key]').forEach(el => {
    const handler = () => {
      const key = el.dataset.settingKey;
      const type = el.dataset.settingType;
      if (type === 'bool') {
        draftValues[key] = Boolean(el.checked);
      } else if (type === 'int') {
        draftValues[key] = el.value === '' ? '' : Number(el.value);
      } else {
        draftValues[key] = el.value;
      }
      updateSaveBar();
    };
    el.addEventListener('change', handler);
    if (el.tagName === 'INPUT' && el.type !== 'checkbox') {
      el.addEventListener('input', handler);
    }
  });

  document.getElementById('refreshTopicsIndexBtn')?.addEventListener('click', refreshAllTopicIndexes);
  document.getElementById('digestPreviewBtn')?.addEventListener('click', previewDigest);
  document.getElementById('digestSendBtn')?.addEventListener('click', sendDigestNow);
}

async function loadSettings() {
  try {
    const data = await apiFetch('/voduploader/api/settings');
    settingsPayload = data;
    draftValues = Object.assign({}, data.values || {});
    renderSettings();
  } catch (err) {
    showToast('Fehler beim Laden: ' + err.message, 'error');
  }
}

async function saveSettings() {
  const dirty = computeDirtyKeys();
  if (!dirty.length) return;
  const patch = {};
  dirty.forEach(k => { patch[k] = draftValues[k]; });

  const btn = document.getElementById('saveBtn');
  if (btn) {
    btn.disabled = true;
    btn.innerText = 'Speichert…';
  }
  try {
    const data = await apiFetch('/voduploader/api/settings', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ values: patch }),
    });
    settingsPayload = Object.assign({}, settingsPayload, data);
    draftValues = Object.assign({}, data.values || {});
    renderSettings();
    const count = (data.changed || []).length;
    showToast(count ? `${count} Einstellung(en) gespeichert und direkt aktiviert.` : 'Keine Änderungen.');
  } catch (err) {
    showToast('Speichern fehlgeschlagen: ' + err.message, 'error');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerText = 'Änderungen speichern';
    }
  }
}

async function resetAllSettings() {
  if (!confirm('Alle Einstellungen auf die .env-Standardwerte zurücksetzen?')) return;
  try {
    const data = await apiFetch('/voduploader/api/settings/reset', { method: 'POST' });
    settingsPayload = Object.assign({}, settingsPayload, data);
    draftValues = Object.assign({}, data.values || {});
    renderSettings();
    showToast('Alle Einstellungen auf Standardwerte zurückgesetzt.');
  } catch (err) {
    showToast('Zurücksetzen fehlgeschlagen: ' + err.message, 'error');
  }
}

async function refreshAllTopicIndexes() {
  const btn = document.getElementById('refreshTopicsIndexBtn');
  if (btn) {
    btn.disabled = true;
    btn.innerText = 'Aktualisiert…';
  }
  try {
    const data = await apiFetch('/voduploader/api/topics/index/refresh', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
    const parts = [
      (data.created || 0) + ' erstellt',
      (data.updated || 0) + ' aktualisiert',
      (data.unchanged || 0) + ' unverändert',
    ];
    if (data.errors) parts.push(data.errors + ' Fehler');
    showToast('Topic-Übersichten: ' + parts.join(', ') + '.', data.errors ? 'error' : '');
  } catch (err) {
    showToast('Aktualisierung fehlgeschlagen: ' + err.message, 'error');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerText = 'Alle Topics jetzt aktualisieren';
    }
  }
}

function sanitizeDigestPreviewHtml(rawHtml) {
  // Erlaubt nur einfache Telegram-Tags (b, i, code, br) für die Vorschau.
  const escaped = escapeHtml(String(rawHtml || ''));
  return escaped
    .replace(/&lt;(\/?)(b|i|code)&gt;/g, '<$1$2>')
    .replace(/\n/g, '<br>');
}

async function previewDigest() {
  const btn = document.getElementById('digestPreviewBtn');
  if (btn) {
    btn.disabled = true;
    btn.innerText = 'Lädt…';
  }
  try {
    const data = await apiFetch('/voduploader/api/digest/send?dry_run=1', { method: 'POST' });
    const modal = document.getElementById('previewModal');
    const content = document.getElementById('previewContent');
    if (content) content.innerHTML = sanitizeDigestPreviewHtml(data.message || '');
    if (modal) modal.hidden = false;
  } catch (err) {
    showToast('Vorschau fehlgeschlagen: ' + err.message, 'error');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerText = 'Vorschau';
    }
  }
}

async function sendDigestNow() {
  if (!confirm('Digest jetzt sofort per Telegram versenden?')) return;
  const btn = document.getElementById('digestSendBtn');
  if (btn) {
    btn.disabled = true;
    btn.innerText = 'Sendet…';
  }
  try {
    const data = await apiFetch('/voduploader/api/digest/send', { method: 'POST' });
    showToast('Digest an ' + (data.sent || 0) + ' Empfänger gesendet.');
    loadSettings();
  } catch (err) {
    showToast('Versand fehlgeschlagen: ' + err.message, 'error');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerText = 'Jetzt senden';
    }
  }
}

function renderCookies() {
  const list = document.getElementById('cookieList');
  const writablePill = document.getElementById('cookiesWritablePill');
  if (writablePill) {
    if (cookiesPayload.writable) {
      writablePill.innerText = 'Mount: beschreibbar';
      writablePill.className = 'muted-pill pill-ok';
    } else {
      writablePill.innerText = 'Mount: read-only!';
      writablePill.className = 'muted-pill pill-warn';
    }
  }
  if (!list) return;
  const accounts = cookiesPayload.accounts || [];
  if (!accounts.length) {
    list.innerHTML = '<div class="empty-state empty-compact"><div class="empty-sub">Keine Accounts konfiguriert.</div></div>';
    return;
  }

  list.innerHTML = accounts.map(acc => {
    const lightClass = acc.light === 'green' ? 'light-green' : (acc.light === 'red' ? 'light-red' : 'light-yellow');
    const metaParts = [acc.filename || ''];
    if (acc.exists) {
      metaParts.push(`${acc.matching_domain_count || 0}/${acc.cookie_count || 0} Cookies`);
      if (acc.age_human && acc.age_human !== '–') metaParts.push(acc.age_human);
      if (acc.mode) metaParts.push(`chmod ${acc.mode}`);
      if (acc.expires_at) metaParts.push('Ablauf: ' + formatTs(acc.expires_at));
    }
    if (acc.check?.checked_at) {
      metaParts.push('Check: ' + formatTs(acc.check.checked_at));
    }

    return `
      <div class="cookie-row">
        <div class="cookie-row-main">
          <span class="light-dot ${lightClass}" title="${escapeHtml(acc.status_text || '')}"></span>
          <div class="cookie-info">
            <div class="cookie-name-line">
              <span class="cookie-name">${escapeHtml(acc.account)}</span>
              <span class="cookie-kind-tag">${escapeHtml(acc.kind === 'notube' ? 'notube.cc' : 'streamrecorder.io')}</span>
            </div>
            <div class="cookie-status-msg">${escapeHtml(acc.status_text || '')}</div>
            <div class="cookie-meta-line">${escapeHtml(metaParts.filter(Boolean).join(' · '))}</div>
          </div>
        </div>
        <div class="cookie-row-actions">
          <button type="button" class="btn btn-ghost btn-sm" data-cookie-check="${escapeHtml(acc.account)}">Prüfen</button>
          <button type="button" class="btn btn-primary btn-sm" data-cookie-edit="${escapeHtml(acc.account)}">Ersetzen</button>
          ${acc.removable ? `<button type="button" class="btn btn-danger btn-sm" data-cookie-remove="${escapeHtml(acc.account)}">Entfernen</button>` : ''}
        </div>
      </div>
    `;
  }).join('');
}

async function loadCookies() {
  try {
    cookiesPayload = await apiFetch('/voduploader/api/cookies');
    renderCookies();
  } catch (err) {
    showToast('Cookie-Status konnte nicht geladen werden: ' + err.message, 'error');
  }
}

function openCookieModal(mode, account) {
  cookieModalMode = mode;
  cookieModalAccount = account || '';
  const modal = document.getElementById('cookieModal');
  const title = document.getElementById('cookieModalTitle');
  const wrap = document.getElementById('cookieAccountFieldWrap');
  const nameInput = document.getElementById('cookieAccountNameInput');
  const textInput = document.getElementById('cookieContentInput');
  const fileInput = document.getElementById('cookieFileInput');
  const saveBtn = document.getElementById('saveCookieBtn');

  if (textInput) textInput.value = '';
  if (fileInput) fileInput.value = '';
  if (nameInput) nameInput.value = '';

  if (mode === 'add') {
    if (title) title.innerText = 'Neuen Streamrecorder-Account hinzufügen';
    if (wrap) wrap.hidden = false;
    if (saveBtn) saveBtn.innerText = 'Account anlegen';
  } else {
    if (title) title.innerText = 'Cookies aktualisieren: ' + cookieModalAccount;
    if (wrap) wrap.hidden = true;
    if (saveBtn) saveBtn.innerText = 'Speichern & prüfen';
  }
  if (modal) modal.hidden = false;
}

function closeCookieModal() {
  const modal = document.getElementById('cookieModal');
  if (modal) modal.hidden = true;
}

async function saveCookieFromModal() {
  const content = (document.getElementById('cookieContentInput')?.value || '').trim();
  const runCheck = Boolean(document.getElementById('cookieRunCheckToggle')?.checked ?? true);
  const saveBtn = document.getElementById('saveCookieBtn');
  if (saveBtn) {
    saveBtn.disabled = true;
    saveBtn.innerText = 'Speichert…';
  }
  try {
    if (cookieModalMode === 'add') {
      const account = (document.getElementById('cookieAccountNameInput')?.value || '').trim().toLowerCase();
      if (!account) throw new Error('Bitte einen Account-Namen eingeben.');
      const data = await apiFetch('/voduploader/api/cookies/accounts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ account, content }),
      });
      if (data.cookies) cookiesPayload = data.cookies;
      renderCookies();
      closeCookieModal();
      const checkInfo = data.check ? ` (${data.check.message})` : '';
      showToast(`Account '${data.account}' angelegt${checkInfo}.`, data.check && data.check.ok === false ? 'error' : '');
    } else {
      if (!content) throw new Error('Bitte Cookie-Inhalt einfügen oder eine Datei auswählen.');
      const data = await apiFetch('/voduploader/api/cookies/upload', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ account: cookieModalAccount, content, check: runCheck }),
      });
      if (data.cookies) cookiesPayload = data.cookies;
      renderCookies();
      closeCookieModal();
      const checkMsg = data.check ? ` · Check: ${data.check.message}` : '';
      showToast(`Cookies für '${data.account}' gespeichert${checkMsg}`, data.check && data.check.ok === false ? 'error' : '');
    }
  } catch (err) {
    showToast('Fehler: ' + err.message, 'error');
  } finally {
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.innerText = cookieModalMode === 'add' ? 'Account anlegen' : 'Speichern & prüfen';
    }
  }
}

async function checkCookies(account, btn) {
  const original = btn ? btn.innerText : '';
  if (btn) {
    btn.disabled = true;
    btn.innerText = 'Prüft…';
  }
  try {
    const data = await apiFetch('/voduploader/api/cookies/check', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(account ? { account } : {}),
    });
    if (data.cookies) cookiesPayload = data.cookies;
    renderCookies();
    if (account && data.results && data.results[account]) {
      const r = data.results[account];
      showToast(`${account}: ${r.message}`, r.ok === false ? 'error' : '');
    } else {
      showToast('Cookie-Prüfung abgeschlossen.');
    }
  } catch (err) {
    showToast('Prüfung fehlgeschlagen: ' + err.message, 'error');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerText = original;
    }
  }
}

async function removeCookieAccount(account) {
  if (!confirm(`Streamrecorder-Account '${account}' wirklich entfernen?`)) return;
  const deleteFile = confirm(`Soll die zugehörige Cookie-Datei von '${account}' ebenfalls gelöscht werden?`);
  try {
    const data = await apiFetch('/voduploader/api/cookies/accounts', {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ account, delete_file: deleteFile }),
    });
    if (data.cookies) cookiesPayload = data.cookies;
    renderCookies();
    showToast(`Account '${account}' entfernt.`);
  } catch (err) {
    showToast('Entfernen fehlgeschlagen: ' + err.message, 'error');
  }
}

function readFileIntoCookieTextarea(file) {
  if (!file) return;
  if (file.size > 256 * 1024) {
    showToast('Datei zu groß (max. 256 KiB).', 'error');
    return;
  }
  const reader = new FileReader();
  reader.onload = () => {
    const area = document.getElementById('cookieContentInput');
    if (area) area.value = String(reader.result || '');
    showToast(`Datei '${file.name}' geladen.`);
  };
  reader.readAsText(file);
}

document.getElementById('saveBtn')?.addEventListener('click', saveSettings);
document.getElementById('discardBtn')?.addEventListener('click', () => {
  draftValues = Object.assign({}, settingsPayload.values || {});
  renderSettings();
});
document.getElementById('resetAllBtn')?.addEventListener('click', resetAllSettings);
document.getElementById('closePreviewBtn')?.addEventListener('click', () => {
  document.getElementById('previewModal').hidden = true;
});
document.getElementById('previewModal')?.addEventListener('click', e => {
  if (e.target.id === 'previewModal') e.target.hidden = true;
});

document.getElementById('addAccountBtn')?.addEventListener('click', () => openCookieModal('add', ''));
document.getElementById('checkAllCookiesBtn')?.addEventListener('click', e => checkCookies('', e.currentTarget));
document.getElementById('closeCookieModalBtn')?.addEventListener('click', closeCookieModal);
document.getElementById('cookieModal')?.addEventListener('click', e => {
  if (e.target.id === 'cookieModal') closeCookieModal();
});
document.getElementById('saveCookieBtn')?.addEventListener('click', saveCookieFromModal);
document.getElementById('pickCookieFileBtn')?.addEventListener('click', () => {
  document.getElementById('cookieFileInput')?.click();
});
document.getElementById('cookieFileInput')?.addEventListener('change', e => {
  const f = e.target.files?.[0];
  readFileIntoCookieTextarea(f);
});

const dropzone = document.getElementById('cookieDropzone');
if (dropzone) {
  ['dragenter', 'dragover'].forEach(evt => {
    dropzone.addEventListener(evt, e => {
      e.preventDefault();
      dropzone.classList.add('is-dragover');
    });
  });
  ['dragleave', 'drop'].forEach(evt => {
    dropzone.addEventListener(evt, e => {
      e.preventDefault();
      dropzone.classList.remove('is-dragover');
    });
  });
  dropzone.addEventListener('drop', e => {
    const f = e.dataTransfer?.files?.[0];
    readFileIntoCookieTextarea(f);
  });
}

document.addEventListener('click', e => {
  const checkBtn = e.target.closest('[data-cookie-check]');
  if (checkBtn) {
    checkCookies(checkBtn.dataset.cookieCheck, checkBtn);
    return;
  }
  const editBtn = e.target.closest('[data-cookie-edit]');
  if (editBtn) {
    openCookieModal('update', editBtn.dataset.cookieEdit);
    return;
  }
  const removeBtn = e.target.closest('[data-cookie-remove]');
  if (removeBtn) {
    removeCookieAccount(removeBtn.dataset.cookieRemove);
  }
});

loadCookies();
loadSettings();
