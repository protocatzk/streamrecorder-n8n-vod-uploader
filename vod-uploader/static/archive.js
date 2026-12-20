(() => {
  const PAGE_SIZE = 30;
  const st = {
    tab: 'duplicates',
    scope: 'cross',
    status: 'open',
    offset: 0,
    total: 0,
    scanTimer: null,
    wasRunning: false,
    topics: [],
    chatId: '',
  };

  const esc = s => String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');

  const fmtSize = mb => {
    const n = Number(mb || 0);
    if (!n) return '–';
    if (n >= 1024) return (n / 1024).toFixed(2).replace('.', ',') + ' GB';
    return Math.round(n) + ' MB';
  };

  const fmtNum = n => Number(n || 0).toLocaleString('de-DE');

  function srcPill(src) {
    if (src === 'streamrecorder') return '<span class="pill-tag pill-sr">SR</span>';
    if (src === 'rss') return '<span class="pill-tag pill-rss">RSS</span>';
    if (src === 'legacy') return '<span class="pill-tag pill-legacy">Legacy</span>';
    if (src === 'manual') return '<span class="pill-tag">Manuell</span>';
    return '<span class="pill-tag">–</span>';
  }

  function toast(msg, isErr = false) {
    const wrap = document.getElementById('toasts');
    const el = document.createElement('div');
    el.className = 'toast' + (isErr ? ' err' : '');
    el.textContent = msg;
    wrap.appendChild(el);
    setTimeout(() => el.remove(), 3200);
  }

  async function apiJson(url, opts = {}) {
    const res = await fetch(url, opts);
    if (res.status === 401) {
      window.location.href = '/voduploader';
      throw new Error('Unauthorized');
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  function setTab(tab) {
    st.tab = tab;
    document.querySelectorAll('.arc-tab').forEach(b => b.classList.toggle('is-active', b.dataset.tab === tab));
    document.getElementById('tabDuplicates').hidden = tab !== 'duplicates';
    document.getElementById('tabUnmapped').hidden = tab !== 'unmapped';
    if (tab === 'duplicates') loadDuplicates();
    else loadUnmapped();
  }

  async function pollScanStatus() {
    try {
      const s = await apiJson('/voduploader/api/archive/duplicates/status');
      const pill = document.getElementById('scanStatusPill');
      const btn = document.getElementById('scanBtn');
      btn.disabled = Boolean(s.running);
      btn.textContent = s.running ? 'Scan läuft…' : 'Scannen';
      if (s.running) {
        pill.textContent = 'Scan läuft…';
        st.wasRunning = true;
        clearTimeout(st.scanTimer);
        st.scanTimer = setTimeout(pollScanStatus, 1200);
        return;
      }
      if (s.last_error) {
        pill.textContent = `Fehler: ${s.last_error}`;
      } else if (s.last_result) {
        const ts = (s.finished_at || '').slice(0, 16).replace('T', ' ');
        pill.textContent = `${fmtNum(s.last_result.total_pairs)} Paare · ${ts || 'OK'}`;
      } else {
        pill.textContent = 'Kein Scan';
      }
      if (st.wasRunning) {
        st.wasRunning = false;
        toast('Scan abgeschlossen');
        loadDuplicates();
      }
    } catch (_) {}
  }

  async function startScan() {
    const crossOnly = document.getElementById('scanCrossOnly').checked;
    try {
      await apiJson('/voduploader/api/archive/duplicates/scan', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ cross_source_only: crossOnly }),
      });
      st.wasRunning = true;
      toast('Scan gestartet');
      pollScanStatus();
    } catch (err) {
      toast(err.message, true);
    }
  }

  function renderSide(pairId, sideKey, v, isOpen) {
    const linkStart = v.url ? `<a class="dup-title" href="${esc(v.url)}" target="_blank" rel="noopener">` : '<span class="dup-title">';
    const linkEnd = v.url ? ' ↗</a>' : '</span>';
    const meta = [v.date_ymd, v.duration, fmtSize(v.size_mb), `#${v.message_id}`].filter(Boolean).join(' · ');
    const actions = isOpen ? `
      <div class="dup-side-actions">
        <button type="button" class="btn btn-ghost btn-xs" data-rm="${pairId}" data-side="${sideKey}" data-tg="0">Index löschen</button>
        <button type="button" class="btn btn-danger-soft btn-xs" data-rm="${pairId}" data-side="${sideKey}" data-tg="1">TG + Index</button>
      </div>` : '';
    return `
      <div class="dup-side">
        <div class="dup-badges">
          ${srcPill(v.source)}
          ${v.platform ? `<span class="pill-tag">${esc(v.platform)}</span>` : ''}
          ${v.topic_id > 0 ? `<span class="pill-tag">Topic #${v.topic_id}</span>` : '<span class="pill-tag">Ohne Topic</span>'}
        </div>
        ${linkStart}${esc(v.title || 'VOD')}${linkEnd}
        <div class="dup-info">${esc(meta)}</div>
        ${actions}
      </div>`;
  }

  async function loadDuplicates() {
    const qs = new URLSearchParams({
      scope: st.scope,
      status: st.status,
      offset: String(st.offset),
      limit: String(PAGE_SIZE),
    });
    try {
      const data = await apiJson(`/voduploader/api/archive/duplicates?${qs}`);
      st.total = Number(data.total || 0);
      const c = data.counts || {};
      document.getElementById('dupSummary').textContent =
        `${fmtNum(c.open_cross)} Cross · ${fmtNum(c.open_all)} offen · ${fmtNum(c.ignored)} ignoriert`;

      const host = document.getElementById('dupList');
      const rows = data.results || [];
      if (!rows.length) {
        host.innerHTML = '<div class="panel empty-state"><div class="empty-title">Keine Paare</div></div>';
        document.getElementById('dupPager').hidden = true;
        return;
      }

      host.innerHTML = rows.map(g => {
        const isOpen = g.status === 'open';
        const diff = `Δ ${g.diff_hours}h` + (g.diff_sec !== null ? ` · Δ ${Math.round(g.diff_sec)}s` : '');
        return `
          <article class="dup-card">
            <div class="dup-head">
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                <strong>${esc(g.streamer)}</strong>
                ${g.cross_source ? '<span class="pill-tag pill-legacy">Cross-Source</span>' : '<span class="pill-tag">Gleiche Quelle</span>'}
                <span class="pill-tag">${esc(g.reason || 'match')}</span>
              </div>
              <div class="dup-meta">
                <span>${esc(diff)}</span>
                ${isOpen ? `<button type="button" class="btn btn-ghost btn-xs" data-ign="${g.id}">Ignorieren</button>` : `<span class="pill-tag">${esc(g.status)}</span>`}
              </div>
            </div>
            <div class="dup-grid">
              ${renderSide(g.id, 'a', g.a || {}, isOpen)}
              ${renderSide(g.id, 'b', g.b || {}, isOpen)}
            </div>
          </article>`;
      }).join('');

      host.querySelectorAll('[data-ign]').forEach(btn => {
        btn.addEventListener('click', async () => {
          try {
            await apiJson(`/voduploader/api/archive/duplicates/${btn.dataset.ign}/ignore`, { method: 'POST' });
            toast('Ignoriert');
            loadDuplicates();
          } catch (err) { toast(err.message, true); }
        });
      });

      host.querySelectorAll('[data-rm]').forEach(btn => {
        btn.addEventListener('click', async () => {
          const deleteTg = btn.dataset.tg === '1';
          if (deleteTg && !confirm('Telegram-Nachricht(en) und Index-Eintrag wirklich löschen?')) return;
          if (!deleteTg && !confirm('Eintrag nur aus vod_index entfernen?')) return;
          try {
            const res = await apiJson(`/voduploader/api/archive/duplicates/${btn.dataset.rm}/remove`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ side: btn.dataset.side, delete_telegram: deleteTg }),
            });
            if (res.telegram_error) toast(`Index gelöscht, TG-Fehler: ${res.telegram_error}`, true);
            else toast(deleteTg ? 'TG + Index gelöscht' : 'Aus Index entfernt');
            loadDuplicates();
          } catch (err) { toast(err.message, true); }
        });
      });

      const pager = document.getElementById('dupPager');
      pager.hidden = st.total <= PAGE_SIZE;
      const from = st.offset + 1;
      const to = st.offset + rows.length;
      document.getElementById('dupPagerInfo').textContent = `${fmtNum(from)}–${fmtNum(to)} / ${fmtNum(st.total)}`;
      document.getElementById('dupPrevBtn').disabled = st.offset <= 0;
      document.getElementById('dupNextBtn').disabled = !data.has_more;
    } catch (err) {
      toast(err.message, true);
    }
  }

  async function loadUnmapped() {
    try {
      const data = await apiJson('/voduploader/api/archive/unmapped?limit=100');
      st.topics = data.topics || [];
      st.chatId = data.chat_id || '';
      document.getElementById('unmappedSummary').textContent =
        `${fmtNum(data.total_unmapped_vods)} VODs · ${fmtNum(data.unique_streamers)} Streamer`;

      const rows = data.results || [];
      const body = document.getElementById('unmappedBody');
      const empty = document.getElementById('unmappedEmpty');
      if (!rows.length) {
        body.innerHTML = '';
        empty.hidden = false;
        return;
      }
      empty.hidden = true;
      const optionsHtml = selectedId =>
        '<option value="">Topic wählen…</option>' +
        st.topics.map(t => `<option value="${t.topic_id}" ${t.topic_id === selectedId ? 'selected' : ''}>${esc(t.display_name)} (#${t.topic_id})</option>`).join('');

      body.innerHTML = rows.map((r, idx) => {
        const sugId = r.suggested_topic ? r.suggested_topic.topic_id : 0;
        const exactTag = r.suggested_topic && r.suggested_topic.exact ? ' <span class="pill-tag pill-exact">Exakt</span>' : '';
        return `
          <tr>
            <td>${r.sample_url ? `<a class="dup-title" href="${esc(r.sample_url)}" target="_blank" rel="noopener">${esc(r.name)} ↗</a>` : `<strong>${esc(r.name)}</strong>`}${exactTag}</td>
            <td>${fmtNum(r.count)}</td>
            <td>${esc(fmtSize(r.size_mb))}</td>
            <td>${(r.platforms || []).map(p => `<span class="pill-tag">${esc(p)}</span>`).join(' ')}</td>
            <td><select class="arc-select" data-sel="${idx}">${optionsHtml(sugId)}</select></td>
            <td style="text-align:right;"><button type="button" class="btn btn-primary btn-xs" data-map="${idx}" data-alias="${esc(r.name)}">Zuordnen</button></td>
          </tr>`;
      }).join('');

      body.querySelectorAll('[data-map]').forEach(btn => {
        btn.addEventListener('click', async () => {
          const sel = body.querySelector(`[data-sel="${btn.dataset.map}"]`);
          const topicId = Number(sel?.value || 0);
          if (!topicId) {
            toast('Bitte Topic wählen', true);
            return;
          }
          btn.disabled = true;
          try {
            const res = await apiJson('/voduploader/api/archive/unmapped/map', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ chat_id: st.chatId, alias: btn.dataset.alias, topic_id: topicId }),
            });
            toast(`${res.updated_vods} VODs zugeordnet`);
            loadUnmapped();
          } catch (err) {
            btn.disabled = false;
            toast(err.message, true);
          }
        });
      });
    } catch (err) {
      toast(err.message, true);
    }
  }

  // Bindings
  document.querySelectorAll('.arc-tab').forEach(b => b.addEventListener('click', () => setTab(b.dataset.tab)));
  document.querySelectorAll('.seg-btn').forEach(b => b.addEventListener('click', () => {
    st.scope = b.dataset.scope;
    st.offset = 0;
    document.querySelectorAll('.seg-btn').forEach(x => x.classList.toggle('is-active', x === b));
    loadDuplicates();
  }));
  document.getElementById('dupStatusSelect').addEventListener('change', e => {
    st.status = e.target.value;
    st.offset = 0;
    loadDuplicates();
  });
  document.getElementById('scanBtn').addEventListener('click', startScan);
  document.getElementById('dupPrevBtn').addEventListener('click', () => {
    st.offset = Math.max(0, st.offset - PAGE_SIZE);
    loadDuplicates();
  });
  document.getElementById('dupNextBtn').addEventListener('click', () => {
    st.offset += PAGE_SIZE;
    loadDuplicates();
  });
  document.getElementById('refreshUnmappedBtn').addEventListener('click', loadUnmapped);
  document.getElementById('logoutBtn').addEventListener('click', async () => {
    await fetch('/voduploader/api/logout', { method: 'POST' });
    window.location.href = '/voduploader';
  });

  pollScanStatus();
  loadDuplicates();
})();
