let currentChat = '';
let topicsData = { topics: [], chats: [] };
let editingTopic = null;
let toastTimer = null;
let selectedTopicIds = new Set();
let mergePreviewData = null;
let mergePollTimer = null;

function showToast(message, type) {
  const el = document.getElementById('toast');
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

function currentTopics() {
  const query = document.getElementById('searchInput').value.trim().toLowerCase();
  if (!query) return topicsData.topics;
  return topicsData.topics.filter(function(topic) {
    if (String(topic.topic_id).indexOf(query) !== -1) return true;
    if (topic.name.toLowerCase().indexOf(query) !== -1) return true;
    return topic.aliases.some(function(alias) {
      return alias.toLowerCase().indexOf(query) !== -1;
    });
  });
}

function updateMergeSelectionUi() {
  const btn = document.getElementById('openMergeBtn');
  if (btn) {
    btn.innerText = 'Zusammenführen (' + selectedTopicIds.size + ')';
    btn.disabled = selectedTopicIds.size < 2;
  }
  const selectAll = document.getElementById('selectAllTopics');
  if (selectAll) {
    const visible = currentTopics();
    selectAll.checked = visible.length > 0 && visible.every(function(t) { return selectedTopicIds.has(t.topic_id); });
  }
}

function toggleSelectTopic(topicId, checked) {
  if (checked) selectedTopicIds.add(topicId);
  else selectedTopicIds.delete(topicId);
  updateMergeSelectionUi();
}

function toggleSelectAllTopics(checked) {
  currentTopics().forEach(function(topic) {
    if (checked) selectedTopicIds.add(topic.topic_id);
    else selectedTopicIds.delete(topic.topic_id);
  });
  renderTopics();
}

function renderTopics() {
  const topics = currentTopics();
  const body = document.getElementById('topicsBody');
  const emptyState = document.getElementById('emptyState');
  const tableWrap = document.getElementById('tableWrap');
  const totalAliases = topicsData.topics.reduce(function(sum, topic) {
    return sum + topic.aliases.length;
  }, 0);

  // Entferne nicht mehr vorhandene Topic-IDs aus der Auswahl
  const validIds = new Set(topicsData.topics.map(function(t) { return t.topic_id; }));
  Array.from(selectedTopicIds).forEach(function(id) {
    if (!validIds.has(id)) selectedTopicIds.delete(id);
  });
  updateMergeSelectionUi();

  document.getElementById('summary').innerText =
    topicsData.topics.length + ' Topics · ' + totalAliases + ' Aliase' +
    (topics.length !== topicsData.topics.length ? ' · ' + topics.length + ' Treffer' : '');

  if (!topics.length) {
    body.innerHTML = '';
    tableWrap.hidden = true;
    emptyState.hidden = false;
    document.getElementById('emptyHint').innerText = topicsData.topics.length
      ? 'Kein Topic passt zur Suche.'
      : 'Füge oben ein Topic hinzu.';
    return;
  }

  tableWrap.hidden = false;
  emptyState.hidden = true;

  body.innerHTML = topics.map(function(topic) {
    const checked = selectedTopicIds.has(topic.topic_id);
    const shown = topic.aliases.slice(0, 4).map(function(alias) {
      return '<span class="chip">' + escapeHtml(alias) + '</span>';
    }).join('');
    const rest = topic.aliases.length > 4
      ? '<span class="chip chip-more">+' + (topic.aliases.length - 4) + '</span>'
      : '';

    return '<tr class="' + (checked ? 'is-selected' : '') + '">' +
      '<td data-label="Auswahl"><input type="checkbox" ' + (checked ? 'checked' : '') +
        ' aria-label="Topic ' + escapeHtml(topic.name) + ' auswählen" onchange="toggleSelectTopic(' + topic.topic_id + ', this.checked)"></td>' +
      '<td data-label="Topic"><div class="topic-name">' + escapeHtml(topic.name) + '</div></td>' +
      '<td data-label="Topic-ID"><span class="topic-id">#' + topic.topic_id + '</span></td>' +
      '<td data-label="Aliase"><div class="chips">' + shown + rest + '</div></td>' +
      '<td data-label="Aktionen">' +
        '<div class="row-actions">' +
          '<a class="btn btn-ghost btn-sm" href="' + escapeHtml(topic.link) + '" target="_blank" rel="noopener">Öffnen</a>' +
          '<button class="btn btn-ghost btn-sm" type="button" onclick="openEdit(' + topic.topic_id + ')">Bearbeiten</button>' +
          '<button class="btn btn-danger btn-sm" type="button" onclick="deleteTopic(' + topic.topic_id + ')">Löschen</button>' +
        '</div>' +
      '</td>' +
    '</tr>';
  }).join('');
  updateMergeSelectionUi();
}

function renderChats() {
  const wrap = document.getElementById('chatSelectWrap');
  const select = document.getElementById('chatSelect');
  const chats = topicsData.chats || [];
  if (chats.length <= 1) {
    wrap.hidden = true;
    return;
  }
  wrap.hidden = false;
  select.innerHTML = chats.map(function(chat) {
    return '<option value="' + escapeHtml(chat) + '"' +
      (String(chat) === String(topicsData.chat_id) ? ' selected' : '') + '>' +
      escapeHtml(chat) + (String(chat) === String(topicsData.forum_chat_id) ? ' (Forum)' : '') +
      '</option>';
  }).join('');
}

async function loadTopics() {
  try {
    const url = '/voduploader/api/topics' + (currentChat ? '?chat_id=' + encodeURIComponent(currentChat) : '');
    const data = await apiFetch(url);
    topicsData = data;
    currentChat = data.chat_id;
    document.getElementById('chatInfo').innerText = 'Chat: ' + data.chat_id;
    renderChats();
    renderTopics();
    loadMergeStatus();
  } catch (err) {
    showToast('Topics konnten nicht geladen werden: ' + err.message, 'error');
    document.getElementById('summary').innerText = 'Fehler beim Laden.';
  }
}

function onChatChange() {
  currentChat = document.getElementById('chatSelect').value;
  selectedTopicIds.clear();
  loadTopics();
}

async function openMergeModal() {
  if (selectedTopicIds.size < 2) return;
  const firstId = Array.from(selectedTopicIds)[0];
  const first = topicsData.topics.find(function(t) { return t.topic_id === firstId; });
  document.getElementById('mergeTargetTitle').value = first ? first.name : '';
  document.getElementById('mergeModal').hidden = false;
  await refreshMergePreview();
}

function closeMergeModal() {
  document.getElementById('mergeModal').hidden = true;
  mergePreviewData = null;
}

async function refreshMergePreview() {
  const box = document.getElementById('mergePreviewBox');
  const startBtn = document.getElementById('startMergeBtn');
  startBtn.disabled = true;
  box.innerHTML = '<p class="form-hint">Prüfe Quell-Topics…</p>';
  try {
    const data = await apiFetch('/voduploader/api/topics/merge/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        chat_id: currentChat,
        source_topic_ids: Array.from(selectedTopicIds),
        target_title: document.getElementById('mergeTargetTitle').value.trim(),
      })
    });
    mergePreviewData = data;
    if (!document.getElementById('mergeTargetTitle').value.trim() && data.suggested_title) {
      document.getElementById('mergeTargetTitle').value = data.suggested_title;
    }
    const sourcesHtml = (data.source_topics || []).map(function(s) {
      return '<div class="merge-src-row">' +
        '<strong>' + escapeHtml(s.name) + '</strong> <span class="topic-id">#' + s.topic_id + '</span>' +
        '<span class="merge-src-meta">' + s.vod_count + ' VODs · ' + s.message_count + ' Nachrichten</span>' +
      '</div>';
    }).join('');
    const aliasesHtml = (data.merged_aliases || []).map(function(a) {
      return '<span class="chip">' + escapeHtml(a) + '</span>';
    }).join('');
    const warnsHtml = (data.warnings || []).map(function(w) {
      return '<div class="merge-warn">' + escapeHtml(w) + '</div>';
    }).join('');
    box.innerHTML =
      '<div class="merge-summary-grid">' +
        '<div class="merge-stat"><strong>' + data.source_topics.length + '</strong><span>Quell-Topics</span></div>' +
        '<div class="merge-stat"><strong>' + data.total_vods + '</strong><span>VODs</span></div>' +
        '<div class="merge-stat"><strong>' + data.total_messages + '</strong><span>Nachrichten</span></div>' +
      '</div>' +
      '<div class="merge-src-list">' + sourcesHtml + '</div>' +
      '<div style="margin-top:0.65rem;"><label>Gebündelte Aliase (' + data.merged_aliases.length + ')</label><div class="chips" style="margin-top:0.35rem;">' + aliasesHtml + '</div></div>' +
      warnsHtml;
    startBtn.disabled = !data.can_merge || !document.getElementById('mergeTargetTitle').value.trim();
  } catch (err) {
    box.innerHTML = '<div class="merge-warn">' + escapeHtml(err.message) + '</div>';
  }
}

async function startMerge() {
  const title = document.getElementById('mergeTargetTitle').value.trim();
  if (!title || selectedTopicIds.size < 2) return;
  const btn = document.getElementById('startMergeBtn');
  btn.disabled = true;
  btn.innerText = 'Starte Merge…';
  try {
    await apiFetch('/voduploader/api/topics/merge', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        chat_id: currentChat,
        source_topic_ids: Array.from(selectedTopicIds),
        target_title: title,
      })
    });
    showToast("Merge gestartet: neues Topic '" + title + "' wird befüllt.");
    selectedTopicIds.clear();
    closeMergeModal();
    renderTopics();
    await loadMergeStatus();
  } catch (err) {
    showToast(err.message, 'error');
  } finally {
    btn.disabled = false;
    btn.innerText = 'Neues Topic erstellen & zusammenführen';
  }
}

function renderMergeStatus(data) {
  const panel = document.getElementById('mergeStatusPanel');
  const badge = document.getElementById('mergeStatusBadge');
  const body = document.getElementById('mergeStatusBody');
  const recent = (data && data.recent) || [];
  const relevant = recent.filter(function(j) {
    return j.status === 'running' || j.status === 'failed' ||
      (j.status === 'completed' && (j.cleanup_status === 'pending' || j.cleanup_status === 'partial'));
  });
  if (!relevant.length) {
    panel.hidden = true;
    clearTimeout(mergePollTimer);
    return;
  }
  panel.hidden = false;
  const hasRunning = relevant.some(function(j) { return j.status === 'running'; });
  badge.innerText = hasRunning ? 'Läuft…' : relevant.length + ' offen';

  body.innerHTML = relevant.map(function(j) {
    const pct = j.total_vods > 0 ? Math.min(100, Math.round((j.forwarded_vods / j.total_vods) * 100)) : (j.status === 'completed' ? 100 : 0);
    const srcText = (j.source_topic_ids || []).map(function(id) { return '#' + id; }).join(', ');
    let actions = '';
    if (j.status === 'running') {
      actions = '<button class="btn btn-danger btn-sm" type="button" onclick="abortMergeJob(' + j.id + ')">Abbrechen</button>';
    } else if (j.status === 'failed') {
      actions =
        '<button class="btn btn-primary btn-sm" type="button" onclick="resumeMergeJob(' + j.id + ')">Fortsetzen</button>' +
        '<button class="btn btn-danger btn-sm" type="button" onclick="abortMergeJob(' + j.id + ')">Verwerfen</button>';
    } else if (j.status === 'completed') {
      actions =
        '<button class="btn btn-ghost btn-sm" type="button" onclick="cleanupMergeJob(' + j.id + ', \'close\')">Alte Topics schließen</button>' +
        '<button class="btn btn-danger btn-sm" type="button" onclick="cleanupMergeJob(' + j.id + ', \'delete\')">Alte Topics löschen</button>';
    }
    return '<div class="merge-job-card">' +
      '<div class="merge-job-head">' +
        '<div><strong>' + escapeHtml(j.target_title) + '</strong> <span class="topic-id">#' + j.target_topic_id + '</span>' +
        ' <span class="merge-src-meta">aus ' + escapeHtml(srcText) + ' · ' + j.forwarded_vods + '/' + j.total_vods + ' VODs (' + pct + '%)</span></div>' +
        '<div class="row-actions">' + actions + '</div>' +
      '</div>' +
      '<div class="merge-bar"><div class="merge-bar-fill" style="width:' + pct + '%;"></div></div>' +
      (j.error ? '<div class="merge-warn" style="margin-top:0.45rem;">' + escapeHtml(j.error) + '</div>' : '') +
    '</div>';
  }).join('');

  clearTimeout(mergePollTimer);
  if (hasRunning) {
    mergePollTimer = setTimeout(async function() {
      const prevRunning = hasRunning;
      const latest = await loadMergeStatus();
      const stillRunning = latest && latest.active;
      if (prevRunning && !stillRunning) loadTopics();
    }, 2000);
  }
}

async function loadMergeStatus() {
  try {
    const url = '/voduploader/api/topics/merge/status' + (currentChat ? '?chat_id=' + encodeURIComponent(currentChat) : '');
    const data = await apiFetch(url);
    renderMergeStatus(data);
    return data;
  } catch (_) {
    return null;
  }
}

async function resumeMergeJob(id) {
  try {
    await apiFetch('/voduploader/api/topics/merge/' + id + '/resume', { method: 'POST' });
    showToast('Merge #' + id + ' wird fortgesetzt.');
    await loadMergeStatus();
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function abortMergeJob(id) {
  if (!confirm('Merge #' + id + ' abbrechen und das unfertige neue Ziel-Topic verwerfen?\nDie alten Quell-Topics bleiben unverändert.')) return;
  try {
    await apiFetch('/voduploader/api/topics/merge/' + id + '/abort', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ delete_target_topic: true })
    });
    showToast('Merge #' + id + ' abgebrochen.');
    await loadTopics();
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function cleanupMergeJob(id, action) {
  const verb = action === 'delete' ? 'endgültig in Telegram löschen' : 'in Telegram schließen';
  if (!confirm('Alte Quell-Topics aus Merge #' + id + ' wirklich ' + verb + '?')) return;
  try {
    const res = await apiFetch('/voduploader/api/topics/merge/' + id + '/cleanup', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: action })
    });
    const failed = (res.results || []).filter(function(r) { return !r.ok; });
    if (failed.length) showToast('Teilweise fehlgeschlagen (' + failed.length + ' Fehler).', 'error');
    else showToast(action === 'delete' ? 'Alte Quell-Topics gelöscht.' : 'Alte Quell-Topics geschlossen.');
    await loadMergeStatus();
  } catch (err) {
    showToast(err.message, 'error');
  }
}

document.getElementById('newCreate').addEventListener('change', function() {
  document.getElementById('newTopicId').disabled = this.checked;
});

document.getElementById('addForm').addEventListener('submit', async function(event) {
  event.preventDefault();
  const name = document.getElementById('newName').value.trim();
  const create = document.getElementById('newCreate').checked;
  const topicIdRaw = document.getElementById('newTopicId').value.trim();

  if (!name) {
    showToast('Bitte einen Namen eingeben.', 'error');
    return;
  }
  if (!create && !topicIdRaw) {
    showToast('Bitte eine Topic-ID angeben oder „Im Telegram-Forum erstellen“ aktivieren.', 'error');
    return;
  }

  const btn = document.getElementById('addBtn');
  btn.disabled = true;
  btn.innerText = 'Speichere…';
  try {
    const body = { chat_id: currentChat, name: name, create: create };
    if (!create) body.topic_id = topicIdRaw;
    await apiFetch('/voduploader/api/topics', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    showToast("Topic '" + name + "' hinzugefügt.");
    document.getElementById('newName').value = '';
    document.getElementById('newTopicId').value = '';
    document.getElementById('newCreate').checked = false;
    document.getElementById('newTopicId').disabled = false;
    await loadTopics();
  } catch (err) {
    showToast(err.message, 'error');
  } finally {
    btn.disabled = false;
    btn.innerText = 'Hinzufügen';
  }
});

function openEdit(topicId) {
  const topic = topicsData.topics.find(function(item) {
    return item.topic_id === topicId;
  });
  if (!topic) return;
  editingTopic = topic;
  document.getElementById('editTitle').innerText = topic.name;
  document.getElementById('editSub').innerText =
    topic.aliases.length + ' Alias(e) · Topic #' + topic.topic_id;
  document.getElementById('editTopicId').value = topic.topic_id;
  document.getElementById('aliasName').value = '';
  renderEditAliases();
  document.getElementById('editModal').hidden = false;
}

function renderEditAliases() {
  if (!editingTopic) return;
  const list = document.getElementById('editAliasList');
  list.innerHTML = editingTopic.aliases.map(function(alias) {
    return '<span class="alias-row">' + escapeHtml(alias) +
      '<button type="button" class="alias-remove" title="Alias entfernen" data-alias="' +
      escapeHtml(alias) + '">×</button></span>';
  }).join('');
  list.querySelectorAll('.alias-remove').forEach(function(button) {
    button.addEventListener('click', function() {
      removeAlias(button.getAttribute('data-alias'));
    });
  });
}

function closeEdit() {
  document.getElementById('editModal').hidden = true;
  editingTopic = null;
}

async function saveEdit() {
  if (!editingTopic) return;
  const newTopicId = document.getElementById('editTopicId').value.trim();
  if (!/^[0-9]+$/.test(newTopicId) || parseInt(newTopicId, 10) <= 0) {
    showToast('Topic-ID muss eine positive Ganzzahl sein.', 'error');
    return;
  }
  const btn = document.getElementById('saveEditBtn');
  btn.disabled = true;
  btn.innerText = 'Speichere…';
  try {
    await apiFetch('/voduploader/api/topics', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        chat_id: currentChat,
        topic_id: editingTopic.topic_id,
        new_topic_id: newTopicId
      })
    });
    showToast('Topic-ID aktualisiert.');
    closeEdit();
    await loadTopics();
  } catch (err) {
    showToast(err.message, 'error');
  } finally {
    btn.disabled = false;
    btn.innerText = 'Speichern';
  }
}

async function addAlias() {
  if (!editingTopic) return;
  const input = document.getElementById('aliasName');
  const name = input.value.trim();
  if (!name) {
    showToast('Bitte einen Alias eingeben.', 'error');
    return;
  }
  try {
    await apiFetch('/voduploader/api/topics/alias', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        chat_id: currentChat,
        name: name,
        topic_id: editingTopic.topic_id
      })
    });
    showToast("Alias '" + name + "' hinzugefügt.");
    input.value = '';
    await reloadEditedTopic();
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function removeAlias(alias) {
  if (!editingTopic) return;
  if (!confirm("Alias '" + alias + "' entfernen?")) return;
  try {
    await apiFetch('/voduploader/api/topics/alias?chat_id=' +
      encodeURIComponent(currentChat) + '&name=' + encodeURIComponent(alias), {
      method: 'DELETE'
    });
    showToast("Alias '" + alias + "' entfernt.");
    await reloadEditedTopic();
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function reloadEditedTopic() {
  const id = editingTopic ? editingTopic.topic_id : null;
  const fallbackName = editingTopic ? editingTopic.name : '';
  await loadTopics();
  if (id === null) return;
  let updated = topicsData.topics.find(function(item) {
    return item.topic_id === id;
  });
  if (!updated) {
    updated = topicsData.topics.find(function(item) {
      return item.aliases.indexOf(fallbackName) !== -1;
    });
  }
  if (updated) openEdit(updated.topic_id);
  else closeEdit();
}

async function deleteTopic(topicId) {
  const topic = topicsData.topics.find(function(item) {
    return item.topic_id === topicId;
  });
  if (!topic) return;
  const message = "Topic '" + topic.name + "' (#" + topicId + ") mit " +
    topic.aliases.length + " Alias(en) löschen?\n\n" +
    'Beim nächsten Upload wird gegebenenfalls ein neues Telegram-Topic erstellt.';
  if (!confirm(message)) return;
  try {
    await apiFetch('/voduploader/api/topics?chat_id=' +
      encodeURIComponent(currentChat) + '&topic_id=' + encodeURIComponent(topicId), {
      method: 'DELETE'
    });
    showToast("Topic '" + topic.name + "' gelöscht.");
    closeEdit();
    await loadTopics();
  } catch (err) {
    showToast(err.message, 'error');
  }
}

document.addEventListener('keydown', function(event) {
  if (event.key === 'Escape') {
    if (!document.getElementById('editModal').hidden) closeEdit();
    if (!document.getElementById('mergeModal').hidden) closeMergeModal();
  }
});

loadTopics();
