(() => {
  "use strict";

  const state = {
    status: null,
    albums: [],
    immichPeople: [],
    peopleById: new Map(),
    immichAlbums: [],
    selectedPeople: [], // array of UUIDs or names
    cardBanners: new Map(), // albumKey -> html string
    deleteTarget: null,
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatDateShort(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString(undefined, {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function formatDateDay(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
    return d.toLocaleDateString(undefined, {
      year: "numeric",
      month: "short",
      day: "numeric",
    });
  }

  function toast(message, kind = "ok") {
    const el = document.createElement("div");
    el.className = `toast toast-${kind}`;
    el.textContent = message;
    $("toast-container").appendChild(el);
    setTimeout(() => el.remove(), 4500);
  }

  async function api(path, options = {}) {
    const opts = { ...options };
    if (opts.body && typeof opts.body !== "string") {
      opts.headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
      opts.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(path, opts);
    let data = null;
    try {
      data = await resp.json();
    } catch {
      data = { error: `HTTP ${resp.status}` };
    }
    if (!resp.ok) {
      const msg =
        (data && (data.error || (data.preview && data.preview.error))) ||
        `Request failed (HTTP ${resp.status})`;
      const err = new Error(msg);
      err.data = data;
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  function isUuid(val) {
    return /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(
      String(val || "")
    );
  }

  function personLabel(ref) {
    const found = state.peopleById.get(String(ref).toLowerCase());
    return found ? found.name : ref;
  }

  function personAvatarHtml(ref) {
    const found = state.peopleById.get(String(ref).toLowerCase());
    const name = found ? found.name : String(ref);
    const initial = (name.trim()[0] || "?").toUpperCase();
    if (found || isUuid(ref)) {
      const url = found
        ? found.thumbnailUrl
        : `/api/immich/people/${encodeURIComponent(ref)}/thumbnail`;
      return `<img class="avatar" src="${escapeHtml(url)}" alt="" loading="lazy" onerror="this.style.display='none'" />`;
    }
    return `<span class="avatar-fallback">${escapeHtml(initial)}</span>`;
  }

  function renderStatus() {
    const st = state.status;
    if (!st) return;

    $("app-version").textContent = `v${st.app_version || ""}`;
    const badge = $("immich-badge");
    if (st.immich && st.immich.connected) {
      badge.className = "status-badge status-ok";
      badge.innerHTML = `● Immich <a href="${escapeHtml(st.immich.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(st.immich.version || "connected")}</a>`;
    } else {
      badge.className = "status-badge status-err";
      const err = (st.immich && st.immich.error) || "Disconnected";
      badge.textContent = `● Immich unreachable`;
      badge.title = err;
    }

    if (st.settings) {
      $("sched-enabled").checked = Boolean(st.settings.schedule_enabled);
      $("sched-time").value = st.settings.schedule_time || "03:00";
      $("sched-startup").checked = Boolean(st.settings.run_on_startup);
    }
    $("sched-tz").textContent = st.timezone || "UTC";

    if (st.scheduler && st.scheduler.enabled && st.scheduler.next_run_at) {
      $("sched-next").textContent = `Next run: ${formatDateShort(st.scheduler.next_run_at)}`;
    } else {
      $("sched-next").textContent = "Daily schedule paused";
    }
  }

  function buildCriteriaPills(album) {
    const pills = [];
    const n = (album.people || []).length;
    const matchLabel = album.match_mode === "all" ? `All of ${n}` : `Any of ${n}`;
    pills.push(`${matchLabel} ${n === 1 ? "person" : "people"}`);

    if (album.media_type === "image") pills.push("Photos only");
    else if (album.media_type === "video") pills.push("Videos only");
    else pills.push("Photos & videos");

    if (!album.include_archived && !album.include_hidden) {
      pills.push("Skip archived & hidden");
    } else {
      if (!album.include_archived) pills.push("Skip archived");
      if (!album.include_hidden) pills.push("Skip hidden");
    }

    if (album.max_age_years == null) pills.push("All time");
    else pills.push(`Last ${album.max_age_years}y`);

    return pills.map((p) => `<span class="pill">${escapeHtml(p)}</span>`).join("");
  }

  function renderPreviewBannerHtml(res, isLive = false) {
    if (res.error) {
      return `<div class="card-banner banner-err"><strong>Error:</strong> ${escapeHtml(res.error)}</div>`;
    }

    const albumStatus = res.album_existed
      ? "Existing Immich album"
      : res.created_album
      ? "Created in Immich"
      : res.would_create
      ? "Will be created in Immich"
      : "Album ready";

    const addLabel = isLive
      ? `<strong>${res.added_count}</strong> added`
      : `<strong>${res.new_to_add_count}</strong> would be added`;

    let dateRange = "";
    if (res.oldest_new_date && res.newest_new_date) {
      dateRange = `<div class="muted small" style="margin-top:4px;">New photo dates: ${escapeHtml(
        formatDateDay(res.oldest_new_date)
      )} → ${escapeHtml(formatDateDay(res.newest_new_date))}</div>`;
    }

    let thumbsHtml = "";
    if (!isLive && Array.isArray(res.sample_new_assets) && res.sample_new_assets.length > 0) {
      const imgs = res.sample_new_assets
        .map(
          (a) =>
            `<img class="sample-thumb" src="${escapeHtml(a.thumbnailUrl)}" title="${escapeHtml(
              formatDateDay(a.date)
            )}" alt="" loading="lazy" />`
        )
        .join("");
      thumbsHtml = `<div class="sample-thumbs">${imgs}</div>`;
    }

    return `
      <div class="card-banner banner-ok">
        <div>
          <strong>${isLive ? "Sync complete" : "Dry-run preview"}</strong>
          <span class="muted">(${escapeHtml(albumStatus)})</span>
        </div>
        <div style="margin-top:4px;">
          Matched <strong>${res.matched_count}</strong> ·
          Already in album <strong>${res.already_in_album_count ?? res.skipped_existing_count}</strong> ·
          Previously removed <strong>${res.skipped_ledger_count}</strong> ·
          ${addLabel}
        </div>
        ${dateRange}
        ${thumbsHtml}
      </div>
    `;
  }

  function renderAlbums() {
    const grid = $("albums-grid");
    const empty = $("albums-empty");
    if (!state.albums.length) {
      grid.innerHTML = "";
      empty.classList.remove("hidden");
      return;
    }
    empty.classList.add("hidden");

    grid.innerHTML = state.albums
      .map((album) => {
        const lastRun = album.last_run;
        const lastStatus = lastRun
          ? `${lastRun.status === "ok" ? "OK" : lastRun.status} (${formatDateShort(lastRun.finished_at)})`
          : "Never synced";
        const lastAdded = lastRun
          ? `+${lastRun.added_count} / ${lastRun.skipped_ledger_count} skipped`
          : "—";
        const chipsHtml = (album.people || [])
          .map(
            (ref) =>
              `<span class="person-chip">${personAvatarHtml(ref)}<span>${escapeHtml(
                personLabel(ref)
              )}</span></span>`
          )
          .join("");
        const bannerHtml = state.cardBanners.get(album.key) || "";

        return `
          <article class="album-card ${album.enabled ? "" : "is-disabled"}" data-key="${escapeHtml(
          album.key
        )}">
            <div class="card-header">
              <div>
                <h2 class="card-title">${escapeHtml(album.name)}</h2>
                <div class="card-key">${escapeHtml(album.key)}</div>
              </div>
              <label class="switch">
                <input type="checkbox" class="toggle-album-enabled" data-key="${escapeHtml(
                  album.key
                )}" ${album.enabled ? "checked" : ""} />
                <span>${album.enabled ? "Enabled" : "Paused"}</span>
              </label>
            </div>

            <div class="pill-row">${buildCriteriaPills(album)}</div>
            <div class="people-chips">${chipsHtml}</div>

            <div class="stats-row">
              <div>
                <span class="stat-label">Tracked in Ledger</span>
                <span class="stat-value">${album.tracked_count ?? 0}</span>
              </div>
              <div>
                <span class="stat-label">Last Run</span>
                <span class="stat-value">${escapeHtml(lastStatus)}</span>
              </div>
              <div>
                <span class="stat-label">Last Added / Skipped</span>
                <span class="stat-value">${escapeHtml(lastAdded)}</span>
              </div>
            </div>

            <div class="card-actions">
              <button class="btn btn-secondary btn-sm action-dry-run" data-key="${escapeHtml(
                album.key
              )}" type="button">Dry-Run Preview</button>
              <button class="btn btn-accent btn-sm action-sync" data-key="${escapeHtml(
                album.key
              )}" type="button">Sync Now</button>
              <button class="btn btn-ghost btn-sm action-edit" data-key="${escapeHtml(
                album.key
              )}" type="button">Edit</button>
              <button class="btn btn-ghost btn-sm action-history" data-key="${escapeHtml(
                album.key
              )}" type="button">History</button>
              <button class="btn btn-danger btn-sm action-delete" data-key="${escapeHtml(
                album.key
              )}" type="button">Delete</button>
            </div>

            ${bannerHtml}
          </article>
        `;
      })
      .join("");
  }

  async function loadStatus() {
    try {
      state.status = await api("/api/status");
      renderStatus();
    } catch (err) {
      toast(`Failed to load status: ${err.message}`, "err");
    }
  }

  async function loadAlbums() {
    try {
      const data = await api("/api/albums");
      state.albums = data.albums || [];
      renderAlbums();
    } catch (err) {
      toast(`Failed to load smart albums: ${err.message}`, "err");
    }
  }

  async function loadImmichPeople(refresh = false) {
    const picker = $("people-picker");
    if (picker && !state.immichPeople.length) {
      picker.innerHTML = `<div class="picker-placeholder">Loading people from Immich…</div>`;
    }
    try {
      const data = await api(`/api/immich/people${refresh ? "?refresh=1" : ""}`);
      state.immichPeople = data.people || [];
      state.peopleById = new Map();
      for (const p of state.immichPeople) {
        state.peopleById.set(p.id.toLowerCase(), p);
      }
      renderPeoplePicker();
      renderSelectedPeopleChips();
      renderAlbums();
    } catch (err) {
      if (picker) {
        picker.innerHTML = `<div class="picker-placeholder">Could not load people: ${escapeHtml(
          err.message
        )}</div>`;
      }
    }
  }

  async function loadImmichAlbums() {
    try {
      const data = await api("/api/immich/albums");
      state.immichAlbums = data.albums || [];
      populateExistingAlbumSelect($("form-album-id").value);
    } catch {
      // Non-fatal; user can still enter any album name manually.
    }
  }

  function populateExistingAlbumSelect(selectedId = "") {
    const sel = $("form-existing-album");
    sel.innerHTML = `<option value="">— Create new or match by name —</option>`;
    for (const a of state.immichAlbums) {
      const opt = document.createElement("option");
      opt.value = a.id;
      opt.textContent = `${a.albumName} (${a.assetCount} assets)`;
      if (a.id === selectedId) opt.selected = true;
      sel.appendChild(opt);
    }
  }

  function renderSelectedPeopleChips() {
    const container = $("selected-people-chips");
    $("selected-people-count").textContent = `(${state.selectedPeople.length} selected)`;
    if (!state.selectedPeople.length) {
      container.innerHTML = `<span class="muted small">No people selected yet. Click people below to add them.</span>`;
      return;
    }
    container.innerHTML = state.selectedPeople
      .map(
        (ref) => `
        <span class="person-chip">
          ${personAvatarHtml(ref)}
          <span>${escapeHtml(personLabel(ref))}</span>
          <button class="chip-remove" type="button" data-remove-person="${escapeHtml(
            ref
          )}" aria-label="Remove">×</button>
        </span>
      `
      )
      .join("");
  }

  function renderPeoplePicker() {
    const picker = $("people-picker");
    const query = ($("people-search").value || "").trim().toLowerCase();
    const selectedSet = new Set(state.selectedPeople.map((p) => p.toLowerCase()));

    const filtered = state.immichPeople.filter(
      (p) => !query || p.name.toLowerCase().includes(query)
    );
    if (!filtered.length) {
      picker.innerHTML = `<div class="picker-placeholder">No matching people found.</div>`;
      return;
    }

    picker.innerHTML = filtered
      .map((p) => {
        const isSel = selectedSet.has(p.id.toLowerCase());
        return `
          <button type="button" class="person-option ${isSel ? "selected" : ""}" data-person-id="${escapeHtml(
          p.id
        )}">
            <img class="avatar" src="${escapeHtml(p.thumbnailUrl)}" alt="" loading="lazy" onerror="this.style.display='none'" />
            <span class="person-name">${escapeHtml(p.name)}</span>
            <span>${isSel ? "✓" : "+"}</span>
          </button>
        `;
      })
      .join("");
  }

  function openModal(id) {
    $(id).classList.remove("hidden");
  }

  function closeModal(id) {
    $(id).classList.add("hidden");
  }

  function collectAlbumFormPayload() {
    const rawAge = $("form-max-age").value.trim();
    const albumId = $("form-album-id").value.trim();
    const key = $("form-key").value.trim();
    const payload = {
      name: $("form-name").value.trim(),
      album_id: albumId || null,
      people: [...state.selectedPeople],
      match_mode: $("form-match").value,
      media_type: $("form-media").value,
      include_archived: !$("form-skip-archived").checked,
      include_hidden: !$("form-skip-hidden").checked,
      create_if_missing: $("form-create-missing").checked,
      enabled: $("form-enabled").checked,
      max_age_years: rawAge === "" ? null : Number(rawAge),
    };
    if (key) payload.key = key;
    return payload;
  }

  function openAlbumModal(album = null) {
    $("form-error").classList.add("hidden");
    $("modal-preview-result").classList.add("hidden");
    $("modal-preview-result").innerHTML = "";
    $("people-search").value = "";

    if (album) {
      $("modal-title").textContent = `Edit Smart Album — ${album.name}`;
      $("form-key").value = album.key;
      $("form-name").value = album.name;
      $("form-album-id").value = album.album_id || "";
      $("form-match").value = album.match_mode || "any";
      $("form-media").value = album.media_type || "image";
      $("form-max-age").value = album.max_age_years == null ? "" : String(album.max_age_years);
      $("form-skip-archived").checked = !album.include_archived;
      $("form-skip-hidden").checked = !album.include_hidden;
      $("form-create-missing").checked = Boolean(album.create_if_missing);
      $("form-enabled").checked = Boolean(album.enabled);
      state.selectedPeople = [...(album.people || [])];
    } else {
      $("modal-title").textContent = "New Smart Album";
      $("form-key").value = "";
      $("form-name").value = "";
      $("form-album-id").value = "";
      $("form-match").value = "any";
      $("form-media").value = "image";
      $("form-max-age").value = "10";
      $("form-skip-archived").checked = true;
      $("form-skip-hidden").checked = true;
      $("form-create-missing").checked = true;
      $("form-enabled").checked = true;
      state.selectedPeople = [];
    }

    updateAlbumIdHint();
    populateExistingAlbumSelect($("form-album-id").value);
    renderSelectedPeopleChips();
    renderPeoplePicker();
    openModal("album-modal");
    loadImmichAlbums();
    if (!state.immichPeople.length) loadImmichPeople(false);
  }

  function updateAlbumIdHint() {
    const aid = $("form-album-id").value.trim();
    const hint = $("form-album-id-hint");
    if (aid) {
      hint.textContent = `Linked to existing Immich album ID: ${aid}`;
      hint.classList.remove("hidden");
    } else {
      hint.classList.add("hidden");
    }
  }

  async function openHistoryModal(albumKey = "") {
    const filter = $("history-album-filter");
    filter.innerHTML = `<option value="">All albums</option>`;
    for (const a of state.albums) {
      const opt = document.createElement("option");
      opt.value = a.key;
      opt.textContent = `${a.name} (${a.key})`;
      if (a.key === albumKey) opt.selected = true;
      filter.appendChild(opt);
    }
    updateDangerZone(albumKey);
    openModal("history-modal");
    await loadRuns(albumKey);
  }

  function updateDangerZone(albumKey) {
    const dz = $("danger-zone");
    const album = state.albums.find((a) => a.key === albumKey);
    if (album) {
      $("danger-album-name").textContent = album.name;
      dz.dataset.key = album.key;
      dz.classList.remove("hidden");
    } else {
      dz.classList.add("hidden");
    }
  }

  async function loadRuns(albumKey = "") {
    const tbody = $("history-tbody");
    tbody.innerHTML = `<tr><td colspan="7" class="muted">Loading history…</td></tr>`;
    try {
      const qs = albumKey
        ? `?album_key=${encodeURIComponent(albumKey)}&limit=50`
        : "?limit=50";
      const data = await api(`/api/runs${qs}`);
      const runs = data.runs || [];
      if (!runs.length) {
        tbody.innerHTML = `<tr><td colspan="7" class="muted">No sync runs recorded yet.</td></tr>`;
        return;
      }
      tbody.innerHTML = runs
        .map((r) => {
          const statusText = r.error ? `${r.status}: ${r.error}` : r.status;
          return `
            <tr>
              <td>${escapeHtml(formatDateShort(r.finished_at))}</td>
              <td>${escapeHtml(r.album_key)}</td>
              <td>${r.matched_count}</td>
              <td>${r.added_count}</td>
              <td>${r.skipped_ledger_count}</td>
              <td>${r.skipped_existing_count}</td>
              <td>${escapeHtml(statusText)}</td>
            </tr>
          `;
        })
        .join("");
    } catch (err) {
      tbody.innerHTML = `<tr><td colspan="7" class="muted">Failed to load runs: ${escapeHtml(
        err.message
      )}</td></tr>`;
    }
  }

  function setButtonLoading(btn, loading, label) {
    if (!btn) return;
    btn.disabled = loading;
    if (loading) {
      btn.dataset.origText = btn.textContent;
      btn.innerHTML = `<span class="spinner"></span> ${escapeHtml(label)}`;
    } else {
      btn.textContent = btn.dataset.origText || label;
    }
  }

  // Event wiring
  document.addEventListener("click", async (ev) => {
    const closeId = ev.target.closest("[data-close]")?.dataset.close;
    if (closeId) {
      closeModal(closeId);
      return;
    }

    const personBtn = ev.target.closest("[data-person-id]");
    if (personBtn) {
      const pid = personBtn.dataset.personId;
      const idx = state.selectedPeople.findIndex(
        (x) => x.toLowerCase() === pid.toLowerCase()
      );
      if (idx >= 0) state.selectedPeople.splice(idx, 1);
      else state.selectedPeople.push(pid);
      renderSelectedPeopleChips();
      renderPeoplePicker();
      return;
    }

    const removeBtn = ev.target.closest("[data-remove-person]");
    if (removeBtn) {
      const ref = removeBtn.dataset.removePerson;
      state.selectedPeople = state.selectedPeople.filter((x) => x !== ref);
      renderSelectedPeopleChips();
      renderPeoplePicker();
      return;
    }

    const dryBtn = ev.target.closest(".action-dry-run");
    if (dryBtn) {
      const key = dryBtn.dataset.key;
      setButtonLoading(dryBtn, true, "Previewing…");
      try {
        const data = await api(`/api/albums/${encodeURIComponent(key)}/dry-run`, {
          method: "POST",
        });
        state.cardBanners.set(key, renderPreviewBannerHtml(data.result, false));
        renderAlbums();
      } catch (err) {
        state.cardBanners.set(
          key,
          `<div class="card-banner banner-err">${escapeHtml(err.message)}</div>`
        );
        renderAlbums();
      }
      return;
    }

    const syncBtn = ev.target.closest(".action-sync");
    if (syncBtn) {
      const key = syncBtn.dataset.key;
      setButtonLoading(syncBtn, true, "Syncing…");
      try {
        const data = await api(`/api/albums/${encodeURIComponent(key)}/sync`, {
          method: "POST",
        });
        state.cardBanners.set(key, renderPreviewBannerHtml(data.result, true));
        toast(
          data.result.error
            ? `Sync finished with errors: ${data.result.error}`
            : `Synced "${data.result.album_name}": +${data.result.added_count} added`,
          data.result.error ? "err" : "ok"
        );
        await loadAlbums();
      } catch (err) {
        toast(`Sync failed: ${err.message}`, "err");
        setButtonLoading(syncBtn, false, "Sync Now");
      }
      return;
    }

    const editBtn = ev.target.closest(".action-edit");
    if (editBtn) {
      const album = state.albums.find((a) => a.key === editBtn.dataset.key);
      if (album) openAlbumModal(album);
      return;
    }

    const histBtn = ev.target.closest(".action-history");
    if (histBtn) {
      openHistoryModal(histBtn.dataset.key);
      return;
    }

    const delBtn = ev.target.closest(".action-delete");
    if (delBtn) {
      const album = state.albums.find((a) => a.key === delBtn.dataset.key);
      if (album) {
        state.deleteTarget = album;
        $("delete-album-name").textContent = album.name;
        $("delete-clear-ledger").checked = false;
        openModal("delete-modal");
      }
    }
  });

  document.addEventListener("change", async (ev) => {
    if (ev.target.classList.contains("toggle-album-enabled")) {
      const key = ev.target.dataset.key;
      const enabled = ev.target.checked;
      try {
        await api(`/api/albums/${encodeURIComponent(key)}`, {
          method: "PUT",
          body: { enabled },
        });
        toast(`${enabled ? "Enabled" : "Paused"} smart album`);
        await loadAlbums();
      } catch (err) {
        ev.target.checked = !enabled;
        toast(`Failed to update album: ${err.message}`, "err");
      }
    }
  });

  $("btn-new-album").addEventListener("click", () => openAlbumModal(null));
  $("btn-empty-new").addEventListener("click", () => openAlbumModal(null));
  $("btn-all-history").addEventListener("click", () => openHistoryModal(""));

  $("people-search").addEventListener("input", renderPeoplePicker);
  $("btn-refresh-people").addEventListener("click", () => loadImmichPeople(true));

  $("form-existing-album").addEventListener("change", (ev) => {
    const selectedId = ev.target.value;
    $("form-album-id").value = selectedId;
    if (selectedId) {
      const found = state.immichAlbums.find((a) => a.id === selectedId);
      if (found) $("form-name").value = found.albumName;
    }
    updateAlbumIdHint();
  });

  $("form-name").addEventListener("input", () => {
    // If user edits the album name manually away from a picked existing album, unlink album_id.
    const linkedId = $("form-album-id").value;
    if (linkedId) {
      const found = state.immichAlbums.find((a) => a.id === linkedId);
      if (!found || found.albumName !== $("form-name").value.trim()) {
        $("form-album-id").value = "";
        $("form-existing-album").value = "";
        updateAlbumIdHint();
      }
    }
  });

  $("btn-modal-preview").addEventListener("click", async () => {
    const btn = $("btn-modal-preview");
    const box = $("modal-preview-result");
    $("form-error").classList.add("hidden");
    setButtonLoading(btn, true, "Scanning…");
    try {
      const payload = collectAlbumFormPayload();
      const data = await api("/api/albums/preview", { method: "POST", body: payload });
      box.innerHTML = renderPreviewBannerHtml(data.preview, false);
      box.classList.remove("hidden");
    } catch (err) {
      box.innerHTML = `<div class="error-banner">${escapeHtml(err.message)}</div>`;
      box.classList.remove("hidden");
    } finally {
      setButtonLoading(btn, false, "Preview Matches (Dry Run)");
    }
  });

  $("album-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const errBox = $("form-error");
    errBox.classList.add("hidden");
    const saveBtn = $("btn-save-album");
    setButtonLoading(saveBtn, true, "Saving…");

    try {
      const payload = collectAlbumFormPayload();
      const existingKey = $("form-key").value.trim();
      if (existingKey) {
        await api(`/api/albums/${encodeURIComponent(existingKey)}`, {
          method: "PUT",
          body: payload,
        });
        toast(`Updated "${payload.name}"`);
      } else {
        await api("/api/albums", { method: "POST", body: payload });
        toast(`Created "${payload.name}"`);
      }
      closeModal("album-modal");
      await loadAlbums();
    } catch (err) {
      errBox.textContent = err.message;
      errBox.classList.remove("hidden");
    } finally {
      setButtonLoading(saveBtn, false, "Save Smart Album");
    }
  });

  $("btn-save-schedule").addEventListener("click", async () => {
    const btn = $("btn-save-schedule");
    setButtonLoading(btn, true, "Saving…");
    try {
      await api("/api/settings", {
        method: "PUT",
        body: {
          schedule_enabled: $("sched-enabled").checked,
          schedule_time: $("sched-time").value || "03:00",
          run_on_startup: $("sched-startup").checked,
        },
      });
      toast("Daily schedule saved");
      await loadStatus();
    } catch (err) {
      toast(`Failed to save schedule: ${err.message}`, "err");
    } finally {
      setButtonLoading(btn, false, "Save Schedule");
    }
  });

  $("btn-sync-all").addEventListener("click", async () => {
    const btn = $("btn-sync-all");
    setButtonLoading(btn, true, "Syncing all…");
    try {
      const data = await api("/api/sync-all", { method: "POST" });
      for (const r of data.results || []) {
        state.cardBanners.set(r.album_key, renderPreviewBannerHtml(r, true));
      }
      toast(
        `Sync complete: ${data.succeeded}/${data.total_albums} album(s) succeeded`,
        data.failed > 0 ? "err" : "ok"
      );
      await loadAlbums();
      await loadStatus();
    } catch (err) {
      toast(`Sync all failed: ${err.message}`, "err");
    } finally {
      setButtonLoading(btn, false, "Sync All Enabled");
    }
  });

  $("history-album-filter").addEventListener("change", (ev) => {
    const key = ev.target.value;
    updateDangerZone(key);
    loadRuns(key);
  });

  $("btn-refresh-history").addEventListener("click", () => {
    loadRuns($("history-album-filter").value);
  });

  $("btn-reset-ledger").addEventListener("click", async () => {
    const key = $("danger-zone").dataset.key;
    const name = $("danger-album-name").textContent;
    if (!key) return;
    const ok = window.confirm(
      `Reset tracked ledger for "${name}"?\n\nPhotos you previously removed from this album in Immich may be re-added on the next sync.`
    );
    if (!ok) return;
    try {
      const data = await api(`/api/albums/${encodeURIComponent(key)}/reset-ledger`, {
        method: "POST",
        body: { confirm: true },
      });
      toast(`Cleared ${data.removed_count} tracked asset(s) from ledger`);
      await loadAlbums();
    } catch (err) {
      toast(`Reset ledger failed: ${err.message}`, "err");
    }
  });

  $("btn-confirm-delete").addEventListener("click", async () => {
    if (!state.deleteTarget) return;
    const key = state.deleteTarget.key;
    const clearLedger = $("delete-clear-ledger").checked;
    try {
      await api(
        `/api/albums/${encodeURIComponent(key)}?clear_ledger=${clearLedger ? "true" : "false"}`,
        { method: "DELETE" }
      );
      state.cardBanners.delete(key);
      closeModal("delete-modal");
      toast(`Deleted "${state.deleteTarget.name}"`);
      state.deleteTarget = null;
      await loadAlbums();
    } catch (err) {
      toast(`Delete failed: ${err.message}`, "err");
    }
  });

  // Initial load
  (async function init() {
    await Promise.all([loadStatus(), loadAlbums()]);
    loadImmichPeople(false);
  })();
})();
