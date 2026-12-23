(() => {
  const state = {
    boot: null,
    activeTab: "discover",
    searchMode: "all",
    activeKidId: null,
    parentSubtab: "approvals",
    adminSubtab: "families",
    requests: [],
    lastSearchResults: [],
    lastRecsResults: [],
    bulkPreview: null,
    activeAlbum: null,
    pollTimer: null,
    syncManifest: [],
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toast(msg, kind = "ok") {
    const stack = $("toastStack");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  function artSrc(url, reqId = null) {
    if (reqId) return `/api/requests/${reqId}/artwork`;
    if (url) return `/api/artwork?url=${encodeURIComponent(url)}`;
    return "/static/icons/icon-192.png";
  }

  function fmtBytes(bytes) {
    if (!bytes) return "";
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function activeKid() {
    const kids = state.boot?.family?.kids || [];
    return kids.find((k) => k.id === state.activeKidId) || kids[0] || null;
  }

  // ------------------------------------------------------------------
  // 30-Second Audio Preview Bar
  // ------------------------------------------------------------------
  function playPreview({ url, title, artist, artwork }) {
    if (!url) {
      toast("No 30-second preview available for this track", "err");
      return;
    }
    $("previewArt").src = artSrc(artwork);
    $("previewTitle").textContent = title || "Preview";
    $("previewArtist").textContent = artist || "";
    const audio = $("previewAudio");
    audio.src = url;
    $("previewBar").classList.remove("hidden");
    audio.play().catch(() => {});
  }

  $("closePreviewBtn").addEventListener("click", () => {
    const audio = $("previewAudio");
    audio.pause();
    audio.src = "";
    $("previewBar").classList.add("hidden");
  });

  // ------------------------------------------------------------------
  // Bootstrap & Navigation
  // ------------------------------------------------------------------
  async function loadBootstrap() {
    try {
      const data = await API.bootstrap();
      state.boot = data;
      $("authGate").classList.add("hidden");
      $("appShell").classList.remove("hidden");

      $("appTitle").textContent = data.app_name || "PocketTunes";
      $("familySubtitle").textContent = `${data.family.name} • ${data.user.email}`;
      $("devModeBadge").classList.toggle("hidden", data.user.auth_mode !== "dev");

      // Family Switcher (Super-Admin or multi-family)
      const famSel = $("familySwitcher");
      if (data.available_families && data.available_families.length > 1) {
        famSel.innerHTML = data.available_families
          .map(
            (f) =>
              `<option value="${f.id}" ${f.id === data.family.id ? "selected" : ""}>🏠 ${esc(f.name)}</option>`
          )
          .join("");
        famSel.classList.remove("hidden");
      } else {
        famSel.classList.add("hidden");
      }

      // Kid Switcher
      const kids = data.family.kids || [];
      if (!kids.some((k) => k.id === state.activeKidId)) {
        state.activeKidId = kids[0]?.id ?? null;
      }
      const kidOptions = kids
        .map(
          (k) =>
            `<option value="${k.id}" ${k.id === state.activeKidId ? "selected" : ""}>🎧 ${esc(k.name)} (${esc(k.age_tier)})</option>`
        )
        .join("");
      $("kidSwitcher").innerHTML = kidOptions;
      $("bulkKidSelect").innerHTML = kidOptions;
      $("syncKidFilter").innerHTML =
        `<option value="">All Kids (${esc(data.family.name)})</option>` + kidOptions;

      // Badges
      updateBadge("navPendingCount", data.pending_approval_count);
      updateBadge("subtabPendingCount", data.pending_approval_count);
      updateBadge("navSyncCount", data.unsynced_count);
      updateBadge("navLibraryCount", data.completed_count);

      // Parent lock state
      $("parentQuickBtn").textContent = data.parent_authenticated ? "🔓 Parent" : "🔒 Parent";
      $("parentLockCard").classList.toggle("hidden", data.parent_authenticated);
      $("parentPanel").classList.toggle("hidden", !data.parent_authenticated);
      $("parentPinWarning").textContent = data.parent_pin_is_default
        ? "⚠️ Your household Parent PIN is still 1234 — change it under Safety & Kids."
        : `Signed in as ${data.user.email}`;

      // Super-Admin tab visibility
      $("navAdminTab").classList.toggle("hidden", data.user.role !== "super_admin");

      if (data.parent_authenticated) {
        hydrateParentSettings(data.family);
      }

      if (window.location.hash === "#approvals") {
        switchTab("parent");
        switchParentSubtab("approvals");
      } else if (window.location.hash === "#sync") {
        switchTab("sync");
      }
    } catch (err) {
      $("appShell").classList.add("hidden");
      $("authGate").classList.remove("hidden");
      if (err.status === 403) {
        $("authGateTitle").textContent = "Family Access Pending";
        $("authGateMessage").textContent = err.message;
      } else {
        $("authGateTitle").textContent = "Cloudflare Access Required";
        $("authGateMessage").textContent =
          err.message || "Please sign in with your approved email code.";
      }
    }
  }

  function updateBadge(id, count) {
    const el = $(id);
    if (!el) return;
    el.textContent = String(count || 0);
    el.classList.toggle("hidden", !count);
  }

  function switchTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll("#mainNav .nav-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tab);
    });
    ["discover", "library", "sync", "parent", "admin"].forEach((t) => {
      const sec = $(`tab-${t}`);
      if (sec) sec.classList.toggle("hidden", t !== tab);
    });
    if (tab === "library") loadLibrary();
    if (tab === "sync") loadSyncManifest();
    if (tab === "parent" && state.boot?.parent_authenticated) {
      loadApprovals();
      hydrateParentSettings(state.boot.family);
    }
    if (tab === "admin" && state.boot?.user?.role === "super_admin") {
      loadAdminPanel();
    }
  }

  document.querySelectorAll("#mainNav .nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  $("parentQuickBtn").addEventListener("click", () => switchTab("parent"));

  $("familySwitcher").addEventListener("change", async (e) => {
    await API.selectFamily(e.target.value);
    await loadBootstrap();
    if (state.activeTab === "library") loadLibrary();
    if (state.activeTab === "sync") loadSyncManifest();
  });

  $("kidSwitcher").addEventListener("change", (e) => {
    state.activeKidId = Number(e.target.value) || null;
  });

  // ------------------------------------------------------------------
  // TAB 1: DISCOVER (Title / Artist / Lyrics / Albums + Recommendations)
  // ------------------------------------------------------------------
  document.querySelectorAll("#searchModePills .mode-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.searchMode = btn.dataset.mode;
      document.querySelectorAll("#searchModePills .mode-pill").forEach((b) =>
        b.classList.toggle("active", b === btn)
      );
      const q = $("searchInput").value.trim();
      if (q) runSearch(q);
    });
  });

  $("searchForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const q = $("searchInput").value.trim();
    if (q) runSearch(q);
  });

  function renderSafetyTag(safety) {
    if (!safety) return "";
    if (safety.blocked) return `<span class="tag tag-red">⛔ Blocked</span>`;
    if (safety.requires_approval) return `<span class="tag tag-amber">🛡️ Parent Approval</span>`;
    if (safety.verdict === "cleaned_edit") return `<span class="tag tag-clean">✨ Clean Edit</span>`;
    return `<span class="tag tag-clean">✓ Clean</span>`;
  }

  function renderTrackCard(item, idx, listType = "search") {
    const { track, safety } = item;
    const hasCleanAlt = Boolean(safety?.blocked && (safety.clean_alternative || track.clean_alternative));
    const snippetHtml = track.lyric_snippet
      ? `<div class="lyric-snippet">“${esc(track.lyric_snippet)}”</div>`
      : "";
    const reasonTag = track.matched_by_lyrics
      ? `<span class="tag tag-cyan">📝 Lyrics Match</span>`
      : track.recommendation_reason
      ? `<span class="tag tag-purple">✨ ${esc(track.recommendation_reason)}</span>`
      : "";

    let actionBtn = "";
    if (safety?.blocked) {
      if (hasCleanAlt) {
        actionBtn = `<button class="btn btn-sm btn-green" data-action="req-clean" data-list="${listType}" data-idx="${idx}">✨ Request Clean Edit</button>`;
      } else {
        actionBtn = `<button class="btn btn-sm" disabled title="${esc((safety.reasons || []).join('; '))}">Blocked</button>`;
      }
    } else if (safety?.requires_approval) {
      actionBtn = `<button class="btn btn-sm btn-amber" data-action="req" data-list="${listType}" data-idx="${idx}">🙋 Ask Parent</button>`;
    } else {
      actionBtn = `<button class="btn btn-sm btn-primary" data-action="req" data-list="${listType}" data-idx="${idx}">➕ Add Song</button>`;
    }

    const previewBtn = track.preview_url
      ? `<button class="btn btn-sm" data-action="preview" data-list="${listType}" data-idx="${idx}">▶ 30s</button>`
      : "";

    return `
      <div class="track-card">
        <img class="track-art" src="${artSrc(track.artwork_url)}" alt="" loading="lazy" />
        <div class="track-body">
          <div class="track-title" title="${esc(track.title)}">${esc(track.title)}</div>
          <div class="track-meta">${esc(track.artist)}${track.album ? ` • ${esc(track.album)}` : ""}</div>
          <div>${renderSafetyTag(safety)}${reasonTag}</div>
          ${snippetHtml}
          <div class="track-actions">
            ${actionBtn}
            ${previewBtn}
            <button class="btn btn-sm" data-action="similar" data-list="${listType}" data-idx="${idx}">✨ Similar</button>
          </div>
        </div>
      </div>`;
  }

  async function runSearch(query) {
    $("searchStatus").textContent =
      state.searchMode === "lyrics"
        ? `Searching lyrics for “${query}”...`
        : `Searching for “${query}”...`;
    $("searchResults").innerHTML = "";
    try {
      if (state.searchMode === "albums") {
        const albums = await API.searchAlbums(query, state.activeKidId);
        $("searchStatus").textContent = `${albums.length} album${albums.length === 1 ? "" : "s"} found`;
        $("searchResults").innerHTML = albums
          .map(
            (item, i) => `
          <div class="track-card">
            <img class="track-art" src="${artSrc(item.album.artwork_url)}" alt="" loading="lazy" />
            <div class="track-body">
              <div class="track-title">${esc(item.album.title)}</div>
              <div class="track-meta">${esc(item.album.artist)} • ${item.album.track_count || "?"} tracks ${item.album.year ? `(${esc(item.album.year)})` : ""}</div>
              <div>${renderSafetyTag(item.safety)}</div>
              <div class="track-actions">
                <button class="btn btn-sm btn-primary" data-album-provider="${esc(item.album.provider)}" data-album-id="${esc(item.album.album_id)}">💿 View Tracks</button>
              </div>
            </div>
          </div>`
          )
          .join("");
        $("searchResults").querySelectorAll("[data-album-id]").forEach((btn) => {
          btn.addEventListener("click", () =>
            openAlbumModal(btn.dataset.albumProvider, btn.dataset.albumId)
          );
        });
        return;
      }

      const items = await API.searchTracks(query, state.searchMode, state.activeKidId);
      state.lastSearchResults = items;
      $("searchStatus").textContent = items.length
        ? `${items.length} result${items.length === 1 ? "" : "s"} for “${query}”`
        : `No matches found for “${query}”. Try searching by lyrics or artist name!`;
      $("searchResults").innerHTML = items.map((it, i) => renderTrackCard(it, i, "search")).join("");
      bindTrackCardActions($("searchResults"));
    } catch (err) {
      $("searchStatus").textContent = `Search failed: ${err.message}`;
    }
  }

  function bindTrackCardActions(container) {
    container.querySelectorAll("[data-action]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const list = btn.dataset.list === "recs" ? state.lastRecsResults : state.lastSearchResults;
        const item = list[Number(btn.dataset.idx)];
        if (!item) return;
        const action = btn.dataset.action;

        if (action === "preview") {
          playPreview({
            url: item.track.preview_url,
            title: item.track.title,
            artist: item.track.artist,
            artwork: item.track.artwork_url,
          });
          return;
        }
        if (action === "similar") {
          await loadRecommendations(item.track);
          return;
        }
        if (action === "req" || action === "req-clean") {
          btn.disabled = true;
          const kid = activeKid();
          try {
            const rec = await API.createRequest({
              query: `${item.track.title} by ${item.track.artist}`,
              requester_name: kid?.name || "Kids",
              kid_id: kid?.id || null,
              source: "web",
              catalog_track: item.track,
              use_clean_alternative: action === "req-clean",
            });
            if (rec.status === "pending_approval") {
              toast(`Sent “${rec.title}” to Parent Approval!`, "ok");
            } else if (rec.status === "blocked") {
              toast(`Blocked: ${rec.status_detail}`, "err");
            } else {
              toast(`Queued “${rec.title}” for download!`, "ok");
            }
            loadBootstrap();
            loadRecommendations(item.track);
          } catch (err) {
            toast(err.message, "err");
            btn.disabled = false;
          }
        }
      });
    });
  }

  async function loadRecommendations(track) {
    $("recsSection").classList.remove("hidden");
    $("recsTitle").textContent = `✨ Songs Like “${track.title}”`;
    $("recsSubtitle").textContent = `Finding kid-safe recommendations based on ${track.artist}...`;
    $("recsResults").innerHTML = "";
    try {
      const items = await API.getRecommendations({
        artist: track.artist,
        title: track.title,
        genre: track.genre || "",
        kidId: state.activeKidId,
        limit: 10,
      });
      state.lastRecsResults = items;
      $("recsSubtitle").textContent = items.length
        ? `${items.length} kid-safe suggestions pre-filtered for your profile`
        : "No additional suggestions found for this track.";
      $("recsResults").innerHTML = items.map((it, i) => renderTrackCard(it, i, "recs")).join("");
      bindTrackCardActions($("recsResults"));
      $("recsSection").scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
      $("recsSubtitle").textContent = `Could not load suggestions: ${err.message}`;
    }
  }

  $("closeRecsBtn").addEventListener("click", () => $("recsSection").classList.add("hidden"));

  // Album Modal
  async function openAlbumModal(provider, albumId) {
    $("albumModal").classList.remove("hidden");
    $("albumModalTitle").textContent = "Loading album...";
    $("albumModalTracks").innerHTML = "";
    try {
      const data = await API.getAlbumDetails(provider, albumId, state.activeKidId);
      state.activeAlbum = data;
      $("albumModalArt").src = artSrc(data.album.artwork_url);
      $("albumModalTitle").textContent = data.album.title;
      $("albumModalMeta").textContent = `${data.album.artist} • ${data.tracks.length} tracks`;
      $("albumModalTracks").innerHTML = data.tracks
        .map(
          (item, i) => `
          <div class="list-row">
            <div style="min-width:0;flex:1;">
              <div class="track-title">${i + 1}. ${esc(item.track.title)}</div>
              <div>${renderSafetyTag(item.safety)}</div>
            </div>
            <div style="display:flex;gap:6px;">
              ${item.track.preview_url ? `<button class="btn btn-sm" data-aprev="${i}">▶</button>` : ""}
              ${!item.safety.blocked ? `<button class="btn btn-sm btn-primary" data-areq="${i}">➕</button>` : ""}
            </div>
          </div>`
        )
        .join("");
      $("albumModalTracks").querySelectorAll("[data-aprev]").forEach((b) => {
        b.addEventListener("click", () => {
          const t = data.tracks[Number(b.dataset.aprev)].track;
          playPreview({ url: t.preview_url, title: t.title, artist: t.artist, artwork: t.artwork_url });
        });
      });
      $("albumModalTracks").querySelectorAll("[data-areq]").forEach((b) => {
        b.addEventListener("click", async () => {
          b.disabled = true;
          const t = data.tracks[Number(b.dataset.areq)].track;
          const kid = activeKid();
          await API.createRequest({
            query: `${t.title} by ${t.artist}`,
            requester_name: kid?.name || "Kids",
            kid_id: kid?.id || null,
            source: "web",
            catalog_track: t,
          });
          toast(`Requested “${t.title}”`, "ok");
          loadBootstrap();
        });
      });
    } catch (err) {
      $("albumModalTitle").textContent = `Error: ${err.message}`;
    }
  }

  $("closeAlbumModalBtn").addEventListener("click", () => $("albumModal").classList.add("hidden"));
  $("requestWholeAlbumBtn").addEventListener("click", async () => {
    if (!state.activeAlbum) return;
    const kid = activeKid();
    try {
      const res = await API.createAlbumRequest({
        provider: state.activeAlbum.album.provider,
        album_id: state.activeAlbum.album.album_id,
        requester_name: kid?.name || "Kids",
        kid_id: kid?.id || null,
        source: "web",
        skip_explicit: true,
      });
      toast(`Album submitted: ${res.queued_count} queued, ${res.pending_count} awaiting parent, ${res.skipped_explicit_count} explicit skipped.`);
      $("albumModal").classList.add("hidden");
      loadBootstrap();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // ------------------------------------------------------------------
  // TAB 2: MY MUSIC & REQUESTS
  // ------------------------------------------------------------------
  function statusBadge(rec) {
    const map = {
      completed: ["tag-clean", "✓ Ready"],
      pending_approval: ["tag-amber", "⏳ Waiting for Parent"],
      queued: ["tag-purple", "⏱ Queued"],
      searching_lidarr: ["tag-cyan", "🎛️ Lidarr Searching"],
      downloading: ["tag-cyan", "⬇️ Downloading"],
      tagging: ["tag-cyan", "🏷️ Tagging MP3"],
      blocked: ["tag-red", "⛔ Blocked"],
      declined: ["tag-red", "✕ Declined"],
      failed: ["tag-red", "⚠️ Failed"],
    };
    const [cls, label] = map[rec.status] || ["tag-purple", rec.status];
    const syncTag =
      rec.status === "completed"
        ? rec.synced_to_player_at
          ? `<span class="tag tag-clean">🎧 Synced</span>`
          : `<span class="tag tag-cyan">✨ New for MP3</span>`
        : "";
    return `<span class="tag ${cls}">${label}</span>${syncTag}`;
  }

  async function loadLibrary() {
    const statusFilter = $("libraryStatusFilter").value;
    try {
      const recs = await API.listRequests({ status: statusFilter || undefined, limit: 200 });
      state.requests = recs;
      const list = $("libraryList");
      if (!recs.length) {
        list.innerHTML = `<p class="muted">No songs yet. Search in the Discover tab to add music!</p>`;
        return;
      }
      list.innerHTML = recs
        .map(
          (r) => `
        <div class="list-row">
          <div style="display:flex;gap:12px;align-items:center;min-width:0;flex:1;">
            <img class="track-art" style="width:52px;height:52px;" src="${artSrc(r.artwork_url, r.id)}" alt="" loading="lazy" />
            <div style="min-width:0;">
              <div class="track-title">${esc(r.title || r.query)}</div>
              <div class="track-meta">${esc(r.artist || "Unknown")} • For ${esc(r.requester_name)}${r.acquisition_source ? ` • via ${esc(r.acquisition_source)}` : ""}</div>
              <div>${statusBadge(r)}</div>
              ${r.status_detail ? `<div class="muted" style="font-size:12px;margin-top:3px;">${esc(r.status_detail)}</div>` : ""}
            </div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            ${r.status === "completed" ? `<a class="btn btn-sm btn-cyan" href="/api/export/track/${r.id}" download>⬇ MP3</a>` : ""}
            ${r.artist ? `<button class="btn btn-sm" data-lib-sim="${r.id}">✨ Similar</button>` : ""}
          </div>
        </div>`
        )
        .join("");

      list.querySelectorAll("[data-lib-sim]").forEach((b) => {
        b.addEventListener("click", () => {
          const rec = recs.find((x) => x.id === Number(b.dataset.libSim));
          if (rec) {
            switchTab("discover");
            loadRecommendations({ title: rec.title, artist: rec.artist, genre: rec.genre });
          }
        });
      });
    } catch (err) {
      toast(err.message, "err");
    }
  }

  $("libraryStatusFilter").addEventListener("change", loadLibrary);
  $("refreshLibraryBtn").addEventListener("click", () => {
    loadBootstrap();
    loadLibrary();
  });

  // ------------------------------------------------------------------
  // TAB 3: OFFLINE MP3 PLAYER SYNC (USB File System Access API + ZIP)
  // ------------------------------------------------------------------
  async function loadSyncManifest() {
    const kidId = $("syncKidFilter").value || null;
    const unsyncedOnly = $("syncUnsyncedOnlyToggle").checked;
    try {
      const [allItems, newItems] = await Promise.all([
        API.exportManifest({ kidId, unsyncedOnly: false }),
        API.exportManifest({ kidId, unsyncedOnly: true }),
      ]);
      state.syncManifest = unsyncedOnly ? newItems : allItems;
      const totalBytes = newItems.reduce((acc, i) => acc + (i.file_size_bytes || 0), 0);
      $("syncHeroSummary").textContent = `${newItems.length} new song${newItems.length === 1 ? "" : "s"} ready to sync (${fmtBytes(totalBytes) || "0 KB"}) • ${allItems.length} total completed`;

      const fam = state.boot?.family;
      $("syncLayoutInfo").textContent = fam
        ? `Folder layout: ${fam.export_layout.toUpperCase()} • ${fam.mp3_bitrate}kbps CBR ID3v2.3 MP3`
        : "";

      const supportsUsb = typeof window.showDirectoryPicker === "function";
      $("usbSyncNewBtn").disabled = !supportsUsb || newItems.length === 0;
      if (!supportsUsb) {
        $("usbSyncHint").textContent =
          "Direct USB Sync requires Chrome or Edge on desktop. On Safari/Firefox/mobile, use Download New Songs (ZIP) or Desktop WebDAV!";
      }

      const list = $("syncManifestList");
      if (!state.syncManifest.length) {
        list.innerHTML = `<p class="muted">${unsyncedOnly ? "All caught up! No new unsynced songs right now." : "No completed songs ready yet."}</p>`;
        return;
      }
      list.innerHTML = state.syncManifest
        .map(
          (item) => `
        <div class="list-row">
          <div style="min-width:0;flex:1;">
            <div class="track-title">${esc(item.title)} — ${esc(item.artist)}</div>
            <div class="track-meta">📁 ${esc(item.relative_path)} • ${fmtBytes(item.file_size_bytes)} • For ${esc(item.requester_name)}</div>
          </div>
          <div style="display:flex;gap:8px;align-items:center;">
            ${item.synced ? `<span class="tag tag-clean">✓ Synced</span>` : `<span class="tag tag-cyan">✨ New</span>`}
            <a class="btn btn-sm" href="${item.download_url}" download>⬇ MP3</a>
          </div>
        </div>`
        )
        .join("");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  $("syncKidFilter").addEventListener("change", loadSyncManifest);
  $("syncUnsyncedOnlyToggle").addEventListener("change", loadSyncManifest);

  async function writeRelativeFile(rootDirHandle, relativePath, blob) {
    const parts = relativePath.split("/").filter(Boolean);
    let dir = rootDirHandle;
    for (let i = 0; i < parts.length - 1; i++) {
      dir = await dir.getDirectoryHandle(parts[i], { create: true });
    }
    const fileHandle = await dir.getFileHandle(parts[parts.length - 1], { create: true });
    const writable = await fileHandle.createWritable();
    await writable.write(blob);
    await writable.close();
  }

  $("usbSyncNewBtn").addEventListener("click", async () => {
    if (typeof window.showDirectoryPicker !== "function") {
      toast("Use Chrome or Edge desktop for one-click USB folder sync", "err");
      return;
    }
    const kidId = $("syncKidFilter").value || null;
    try {
      const items = await API.exportManifest({ kidId, unsyncedOnly: true });
      if (!items.length) {
        toast("No new songs to sync!");
        return;
      }
      const dirHandle = await window.showDirectoryPicker({ mode: "readwrite" });
      $("usbProgressWrap").classList.remove("hidden");
      const syncedIds = [];
      for (let i = 0; i < items.length; i++) {
        const item = items[i];
        const pct = Math.round(((i + 1) / items.length) * 100);
        $("usbProgressLabel").textContent = `Copying (${i + 1}/${items.length}): ${item.relative_path}`;
        $("usbProgressPct").textContent = `${pct}%`;
        $("usbProgressFill").style.width = `${pct}%`;

        const resp = await fetch(item.download_url, { credentials: "same-origin" });
        if (!resp.ok) throw new Error(`Failed downloading ${item.title}`);
        const blob = await resp.blob();
        await writeRelativeFile(dirHandle, item.relative_path, blob);

        if (item.lrc_download_url && item.lrc_relative_path) {
          const lrcResp = await fetch(item.lrc_download_url, { credentials: "same-origin" });
          if (lrcResp.ok) {
            await writeRelativeFile(dirHandle, item.lrc_relative_path, await lrcResp.blob());
          }
        }
        syncedIds.push(item.request_id);
      }
      await API.markSynced(syncedIds, true);
      toast(`Synced ${syncedIds.length} new MP3${syncedIds.length === 1 ? "" : "s"} straight to the MP3 player!`, "ok");
      await loadBootstrap();
      await loadSyncManifest();
    } catch (err) {
      if (err.name !== "AbortError") toast(`USB Sync error: ${err.message}`, "err");
    } finally {
      setTimeout(() => $("usbProgressWrap").classList.add("hidden"), 2200);
    }
  });

  $("zipDownloadNewBtn").addEventListener("click", () => {
    const kidId = $("syncKidFilter").value;
    const qs = new URLSearchParams({ unsynced_only: "true", mark_synced: "false" });
    if (kidId) qs.set("kid_id", kidId);
    window.location.href = `/api/export/zip?${qs}`;
  });

  $("zipDownloadAllBtn").addEventListener("click", () => {
    const kidId = $("syncKidFilter").value;
    const qs = new URLSearchParams({ unsynced_only: "false", mark_synced: "false" });
    if (kidId) qs.set("kid_id", kidId);
    window.location.href = `/api/export/zip?${qs}`;
  });

  $("markAllSyncedBtn").addEventListener("click", async () => {
    const kidId = $("syncKidFilter").value || null;
    const items = await API.exportManifest({ kidId, unsyncedOnly: true });
    if (!items.length) return toast("Nothing new to mark as synced");
    await API.markSynced(items.map((i) => i.request_id), true);
    toast(`Marked ${items.length} songs as synced!`);
    await loadBootstrap();
    await loadSyncManifest();
  });

  $("resetSyncBtn").addEventListener("click", async () => {
    const kidId = $("syncKidFilter").value || null;
    const items = await API.exportManifest({ kidId, unsyncedOnly: false });
    if (!items.length) return;
    await API.markSynced(items.map((i) => i.request_id), false);
    toast(`Reset sync status for ${items.length} songs`);
    await loadBootstrap();
    await loadSyncManifest();
  });

  // ------------------------------------------------------------------
  // TAB 4: PARENT MODE
  // ------------------------------------------------------------------
  $("parentPinForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await API.parentLogin($("parentPinInput").value.trim());
      $("parentPinInput").value = "";
      toast("Parent Mode unlocked");
      await loadBootstrap();
      loadApprovals();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("parentLockBtn").addEventListener("click", async () => {
    await API.parentLogout();
    toast("Parent Mode locked");
    await loadBootstrap();
  });

  function switchParentSubtab(name) {
    state.parentSubtab = name;
    document.querySelectorAll("#parentSubtabs .subtab").forEach((b) =>
      b.classList.toggle("active", b.dataset.subtab === name)
    );
    ["approvals", "bulk", "safety", "export", "notifications"].forEach((s) => {
      $(`psub-${s}`).classList.toggle("hidden", s !== name);
    });
    if (name === "approvals") loadApprovals();
  }

  document.querySelectorAll("#parentSubtabs .subtab").forEach((btn) => {
    btn.addEventListener("click", () => switchParentSubtab(btn.dataset.subtab));
  });

  // Approvals & Flagged Lyrics Inspector
  async function loadApprovals() {
    if (!state.boot?.parent_authenticated) return;
    const includeBlocked = $("showBlockedToggle").checked;
    try {
      const pending = await API.listRequests({ status: "pending_approval", limit: 200 });
      const blocked = includeBlocked
        ? await API.listRequests({ status: "blocked", limit: 100 })
        : [];
      const items = [...pending, ...blocked];
      const box = $("approvalsList");
      if (!items.length) {
        box.innerHTML = `<p class="muted">🎉 No songs waiting for approval right now!</p>`;
        return;
      }
      box.innerHTML = items
        .map(
          (r) => `
        <div class="card" style="padding:14px;margin-bottom:12px;">
          <div style="display:flex;gap:12px;align-items:flex-start;flex-wrap:wrap;">
            <img class="track-art" style="width:58px;height:58px;" src="${artSrc(r.artwork_url, r.id)}" alt="" />
            <div style="flex:1;min-width:200px;">
              <div class="track-title">${esc(r.title || r.query)}</div>
              <div class="track-meta">${esc(r.artist || "Unknown")} • Requested by <strong>${esc(r.requester_name)}</strong></div>
              <div>${statusBadge(r)}</div>
              ${r.safety_reasons?.length ? `<div class="muted" style="color:#fcd34d;margin-top:4px;">⚠️ ${esc(r.safety_reasons.join(" • "))}</div>` : ""}
              ${r.flagged_words?.length ? `<div class="muted" style="color:#fca5a5;margin-top:2px;">Flagged terms: ${esc(r.flagged_words.join(", "))}</div>` : ""}
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              ${r.preview_url ? `<button class="btn btn-sm" data-app-prev="${r.id}">▶ Preview</button>` : ""}
              <button class="btn btn-sm" data-app-lyrics="${r.id}">📝 Inspect Lyrics</button>
              <button class="btn btn-sm btn-green" data-app-ok="${r.id}">✓ Approve</button>
              ${r.status === "blocked" ? `<button class="btn btn-sm btn-amber" data-app-override="${r.id}">⚠️ Override &amp; Approve</button>` : ""}
              <button class="btn btn-sm btn-red" data-app-no="${r.id}">✕ Decline</button>
            </div>
          </div>
          <div id="lyrics-slot-${r.id}" class="hidden"></div>
        </div>`
        )
        .join("");

      box.querySelectorAll("[data-app-prev]").forEach((b) => {
        b.addEventListener("click", () => {
          const r = items.find((x) => x.id === Number(b.dataset.appPrev));
          if (r) playPreview({ url: r.preview_url, title: r.title, artist: r.artist, artwork: r.artwork_url });
        });
      });

      box.querySelectorAll("[data-app-lyrics]").forEach((b) => {
        b.addEventListener("click", async () => {
          const id = Number(b.dataset.appLyrics);
          const slot = $(`lyrics-slot-${id}`);
          if (!slot.classList.contains("hidden")) {
            slot.classList.add("hidden");
            return;
          }
          slot.classList.remove("hidden");
          slot.innerHTML = `<div class="lyrics-panel">Loading lyrics...</div>`;
          try {
            const data = await API.getRequestLyrics(id);
            if (!data.lyrics) {
              slot.innerHTML = `<div class="lyrics-panel">No lyrics found in LRCLIB for this track.</div>`;
              return;
            }
            let safeLyrics = esc(data.lyrics);
            (data.flagged_lines || []).forEach((line) => {
              const eLine = esc(line);
              safeLyrics = safeLyrics.replaceAll(eLine, `<mark>${eLine}</mark>`);
            });
            const header = data.flagged_words?.length
              ? `<div style="margin-bottom:8px;color:#fca5a5;font-weight:700;">Flagged: ${esc(data.flagged_words.join(", "))}</div>`
              : `<div style="margin-bottom:8px;color:#6ee7b7;font-weight:700;">No flagged profanity detected in lyrics.</div>`;
            slot.innerHTML = `<div class="lyrics-panel">${header}${safeLyrics}</div>`;
          } catch (err) {
            slot.innerHTML = `<div class="lyrics-panel">Could not fetch lyrics: ${esc(err.message)}</div>`;
          }
        });
      });

      box.querySelectorAll("[data-app-ok]").forEach((b) => {
        b.addEventListener("click", async () => {
          await API.approveRequest(Number(b.dataset.appOk), {});
          toast("Approved and queued for download!");
          await loadBootstrap();
          loadApprovals();
        });
      });

      box.querySelectorAll("[data-app-override]").forEach((b) => {
        b.addEventListener("click", async () => {
          await API.approveRequest(Number(b.dataset.appOverride), { override_explicit: true });
          toast("Approved with Parent Override!");
          await loadBootstrap();
          loadApprovals();
        });
      });

      box.querySelectorAll("[data-app-no]").forEach((b) => {
        b.addEventListener("click", async () => {
          await API.declineRequest(Number(b.dataset.appNo), "Not approved by parent");
          toast("Request declined");
          await loadBootstrap();
          loadApprovals();
        });
      });
    } catch (err) {
      toast(err.message, "err");
    }
  }

  $("showBlockedToggle").addEventListener("change", loadApprovals);

  // Bulk Import
  $("bulkPreviewBtn").addEventListener("click", async () => {
    const raw = $("bulkRawText").value.trim();
    if (!raw) return toast("Paste a song list or playlist URL first", "err");
    $("bulkPreviewBtn").disabled = true;
    $("bulkPreviewResults").innerHTML = `<p class="muted">Matching tracks and running safety checks...</p>`;
    try {
      const res = await API.bulkPreview({
        raw_text: raw,
        kid_id: Number($("bulkKidSelect").value) || null,
        max_items: Number($("bulkMaxItems").value) || 40,
      });
      state.bulkPreview = res;
      const matched = res.items.filter((i) => i.matched && i.track);
      $("bulkCommitBtn").classList.toggle("hidden", matched.length === 0);
      $("bulkPreviewResults").innerHTML = res.items
        .map(
          (it) => `
        <div class="list-row">
          <div>
            <div class="track-title">${it.matched ? `${esc(it.track.title)} — ${esc(it.track.artist)}` : esc(it.raw_line)}</div>
            <div class="track-meta">${it.matched ? esc(it.track.album || "") : esc(it.error || "Not matched")}</div>
          </div>
          <div>${it.matched ? renderSafetyTag(it.safety) : `<span class="tag tag-red">Unmatched</span>`}</div>
        </div>`
        )
        .join("");
    } catch (err) {
      toast(err.message, "err");
      $("bulkPreviewResults").innerHTML = "";
    } finally {
      $("bulkPreviewBtn").disabled = false;
    }
  });

  $("bulkCommitBtn").addEventListener("click", async () => {
    if (!state.bulkPreview) return;
    const tracks = state.bulkPreview.items.filter((i) => i.matched && i.track).map((i) => i.track);
    if (!tracks.length) return;
    $("bulkCommitBtn").disabled = true;
    try {
      const kidId = Number($("bulkKidSelect").value) || null;
      const kid = (state.boot?.family?.kids || []).find((k) => k.id === kidId);
      const res = await API.bulkCommit({
        kid_id: kidId,
        requester_name: kid?.name || "Parent",
        tracks,
        skip_explicit: true,
        use_clean_alternatives: true,
      });
      toast(`Bulk import queued ${res.queued_count} tracks (${res.skipped_count} explicit skipped)!`);
      $("bulkRawText").value = "";
      $("bulkPreviewResults").innerHTML = "";
      $("bulkCommitBtn").classList.add("hidden");
      loadBootstrap();
    } catch (err) {
      toast(err.message, "err");
    } finally {
      $("bulkCommitBtn").disabled = false;
    }
  });

  // Hydrate Parent Settings (Safety, Kids, Export/WebDAV, Notifications)
  function hydrateParentSettings(fam) {
    if (!fam) return;
    $("famPolicyMode").value = fam.policy_mode;
    $("famAgeTier").value = fam.default_age_tier;
    $("famAutoSubClean").checked = Boolean(fam.auto_substitute_clean_edit);
    $("famBlockedWords").value = (fam.blocked_words || []).join(", ");
    $("famBlockedArtists").value = (fam.blocked_artists || []).join(", ");

    $("famExportLayout").value = fam.export_layout;
    $("famMp3Bitrate").value = String(fam.mp3_bitrate || 320);
    $("famIncludeLrc").checked = Boolean(fam.include_lrc_on_export);
    $("famWebdavEnabled").checked = Boolean(fam.webdav_enabled);

    const p = fam.notification_prefs || {};
    $("notifApprovalMode").value = p.approval_mode || "daily_digest";
    $("notifDigestTime").value = p.digest_time_hhmm || "19:00";
    $("notifDigestTz").value = p.digest_timezone || "America/Los_Angeles";
    $("notifEmailRecipients").value = (p.email_recipients || fam.parent_emails || []).join(", ");
    $("notifReadyEmail").checked = Boolean(p.notify_ready_to_sync);
    $("notifWebPushEnabled").checked = Boolean(p.web_push_enabled);
    $("notifWebPushPending").checked = p.web_push_on_pending !== false;
    $("notifWebPushReady").checked = p.web_push_on_ready !== false;
    $("notifWebhookType").value = p.webhook_type || "none";
    $("notifWebhookUrl").value = p.webhook_url || "";
    $("notifWebhookPending").checked = p.webhook_on_pending !== false;
    $("notifWebhookReady").checked = p.webhook_on_ready !== false;

    renderKidsManager(fam.kids || []);
  }

  function renderKidsManager(kids) {
    $("kidsManagerList").innerHTML = kids
      .map(
        (k) => `
      <div class="list-row">
        <div>
          <strong>${esc(k.name)}</strong>
          <span class="tag tag-purple">${esc(k.age_tier)}</span>
          ${k.export_layout ? `<span class="tag tag-cyan">${esc(k.export_layout)}</span>` : ""}
        </div>
        <div>
          ${kids.length > 1 ? `<button class="btn btn-sm btn-red" data-del-kid="${k.id}">Remove</button>` : ""}
        </div>
      </div>`
      )
      .join("");
    $("kidsManagerList").querySelectorAll("[data-del-kid]").forEach((b) => {
      b.addEventListener("click", async () => {
        await API.deleteKid(Number(b.dataset.delKid));
        toast("Removed kid profile");
        loadBootstrap();
      });
    });
  }

  $("saveSafetyBtn").addEventListener("click", async () => {
    try {
      await API.updateFamily({
        policy_mode: $("famPolicyMode").value,
        default_age_tier: $("famAgeTier").value,
        auto_substitute_clean_edit: $("famAutoSubClean").checked,
        blocked_words: $("famBlockedWords").value.split(",").map((s) => s.trim()).filter(Boolean),
        blocked_artists: $("famBlockedArtists").value.split(",").map((s) => s.trim()).filter(Boolean),
      });
      toast("Saved safety settings");
      loadBootstrap();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("addKidForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await API.addKid({
        name: $("newKidName").value.trim(),
        age_tier: $("newKidAge").value,
        export_layout: $("newKidLayout").value || null,
      });
      $("newKidName").value = "";
      toast("Added kid profile!");
      loadBootstrap();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("changePinForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await API.changePin($("curPinInput").value, $("newPinInput").value);
      $("curPinInput").value = "";
      $("newPinInput").value = "";
      toast("Parent PIN updated!");
      loadBootstrap();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("saveExportPrefsBtn").addEventListener("click", async () => {
    try {
      await API.updateFamily({
        export_layout: $("famExportLayout").value,
        mp3_bitrate: Number($("famMp3Bitrate").value),
        include_lrc_on_export: $("famIncludeLrc").checked,
        webdav_enabled: $("famWebdavEnabled").checked,
      });
      toast("Saved MP3 export preferences");
      loadBootstrap();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("rotateWebdavBtn").addEventListener("click", async () => {
    try {
      const creds = await API.rotateWebdav();
      $("webdavCredsBox").classList.remove("hidden");
      $("webdavCredsText").textContent =
        `WebDAV URL: ${creds.webdav_url}\nUsername:   ${creds.username}\nPassword:   ${creds.password}`;
      $("famWebdavEnabled").checked = true;
      toast("Generated new WebDAV password!");
      loadBootstrap();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("saveNotifBtn").addEventListener("click", async () => {
    try {
      await API.updateFamily({
        notification_prefs: {
          approval_mode: $("notifApprovalMode").value,
          digest_time_hhmm: $("notifDigestTime").value || "19:00",
          digest_timezone: $("notifDigestTz").value.trim() || "America/Los_Angeles",
          notify_ready_to_sync: $("notifReadyEmail").checked,
          email_recipients: $("notifEmailRecipients").value.split(",").map((s) => s.trim()).filter(Boolean),
          web_push_enabled: $("notifWebPushEnabled").checked,
          web_push_on_pending: $("notifWebPushPending").checked,
          web_push_on_ready: $("notifWebPushReady").checked,
          webhook_type: $("notifWebhookType").value,
          webhook_url: $("notifWebhookUrl").value.trim(),
          webhook_on_pending: $("notifWebhookPending").checked,
          webhook_on_ready: $("notifWebhookReady").checked,
        },
      });
      toast("Saved notification preferences!");
      loadBootstrap();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  function urlBase64ToUint8Array(base64String) {
    const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
    const raw = atob(base64);
    return Uint8Array.from([...raw].map((c) => c.charCodeAt(0)));
  }

  $("enableWebPushBtn").addEventListener("click", async () => {
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      return toast("Web Push is not supported in this browser (add to Home Screen on iOS 16.4+)", "err");
    }
    try {
      const perm = await Notification.requestPermission();
      if (perm !== "granted") return toast("Notification permission denied", "err");
      const reg = await navigator.serviceWorker.ready;
      const sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(state.boot.vapid_public_key),
      });
      const json = sub.toJSON();
      await API.subscribePush({ endpoint: json.endpoint, keys: json.keys });
      $("notifWebPushEnabled").checked = true;
      toast("Subscribed this device to PocketTunes Push alerts!");
      loadBootstrap();
    } catch (err) {
      toast(`Push subscribe failed: ${err.message}`, "err");
    }
  });

  $("testEmailBtn").addEventListener("click", async () => {
    try {
      const r = await API.testEmail();
      toast(`Test email sent to ${r.recipients.join(", ")}`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("sendDigestNowBtn").addEventListener("click", async () => {
    try {
      const r = await API.sendDigestNow();
      toast(r.sent_count ? `Sent wrap-up email with ${r.sent_count} pending requests!` : "No pending requests to include right now");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("testWebhookBtn").addEventListener("click", async () => {
    try {
      await API.testWebhook();
      toast("Webhook test delivered!");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // ------------------------------------------------------------------
  // TAB 5: SUPER-ADMIN PANEL
  // ------------------------------------------------------------------
  document.querySelectorAll("#adminSubtabs .subtab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.adminSubtab = btn.dataset.asub;
      document.querySelectorAll("#adminSubtabs .subtab").forEach((b) =>
        b.classList.toggle("active", b === btn)
      );
      ["families", "arr", "smtp", "google"].forEach((s) => {
        $(`asub-${s}`).classList.toggle("hidden", s !== state.adminSubtab);
      });
    });
  });

  async function loadAdminPanel() {
    try {
      const [families, cfg] = await Promise.all([API.adminListFamilies(), API.adminGetSettings()]);
      $("adminFamiliesList").innerHTML = families
        .map(
          (f) => `
        <div class="list-row">
          <div>
            <strong>${esc(f.name)}</strong> <span class="tag tag-purple">${esc(f.slug)}</span>
            <span class="tag tag-cyan">${esc(f.policy_mode)}</span>
            <div class="track-meta">Emails: ${esc((f.parent_emails || []).join(", ") || "none")} • Kids: ${esc((f.kids || []).map((k) => k.name).join(", "))}</div>
          </div>
          <div style="display:flex;gap:6px;">
            <button class="btn btn-sm" data-switch-fam="${f.id}">Switch</button>
            ${families.length > 1 ? `<button class="btn btn-sm btn-red" data-del-fam="${f.id}">Delete</button>` : ""}
          </div>
        </div>`
        )
        .join("");

      $("adminFamiliesList").querySelectorAll("[data-switch-fam]").forEach((b) => {
        b.addEventListener("click", async () => {
          await API.selectFamily(Number(b.dataset.switchFam));
          toast("Switched active family");
          loadBootstrap();
        });
      });
      $("adminFamiliesList").querySelectorAll("[data-del-fam]").forEach((b) => {
        b.addEventListener("click", async () => {
          if (!confirm("Delete this family and all its request history?")) return;
          await API.adminDeleteFamily(Number(b.dataset.delFam));
          toast("Family deleted");
          loadBootstrap();
          loadAdminPanel();
        });
      });

      $("admLidarrEnabled").checked = Boolean(cfg.lidarr_enabled);
      $("admLidarrUrl").value = cfg.lidarr_url || "";
      $("admLidarrQp").value = cfg.lidarr_quality_profile_id || 1;
      $("admLidarrMp").value = cfg.lidarr_metadata_profile_id || 1;
      $("admLidarrRoot").value = cfg.lidarr_root_folder || "/music";
      $("admLidarrTimeout").value = cfg.lidarr_timeout_sec || 180;

      $("admPlexUrl").value = cfg.plex_url || "";
      $("admPlexSection").value = cfg.plex_music_section_id || "";
      $("admPlexPrefix").value = cfg.plex_library_path_prefix || "";

      $("admPublicUrl").value = cfg.public_base_url || "";
      $("admSmtpHost").value = cfg.smtp_host || "";
      $("admSmtpPort").value = cfg.smtp_port || 587;
      $("admSmtpUser").value = cfg.smtp_user || "";
      $("admSmtpFrom").value = cfg.smtp_from || "";
      $("admSmtpTls").checked = cfg.smtp_use_tls !== false;
      $("admSmtpSsl").checked = Boolean(cfg.smtp_use_ssl);

      $("admKeepEnabled").checked = Boolean(cfg.google_keep_enabled);
      $("admKeepEmail").value = cfg.google_keep_email || "";
      $("admKeepList").value = cfg.google_keep_list_name || "Music Requests";
      $("admCastEnabled").checked = Boolean(cfg.google_cast_enabled);
      $("admCastDevices").value = (cfg.google_cast_devices || []).join(", ");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  $("createFamilyForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await API.adminCreateFamily({
        name: $("newFamName").value.trim(),
        parent_emails: $("newFamEmails").value.split(",").map((s) => s.trim()).filter(Boolean),
        initial_kids: $("newFamKids").value.split(",").map((s) => s.trim()).filter(Boolean),
        parent_pin: $("newFamPin").value.trim(),
        policy_mode: $("newFamPolicy").value,
      });
      $("newFamName").value = "";
      $("newFamEmails").value = "";
      toast("Family created! Add their email to your Cloudflare Access policy too.");
      loadBootstrap();
      loadAdminPanel();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("admSaveArrBtn").addEventListener("click", async () => {
    try {
      await API.adminUpdateSettings({
        lidarr_enabled: $("admLidarrEnabled").checked,
        lidarr_url: $("admLidarrUrl").value.trim(),
        lidarr_api_key: $("admLidarrKey").value.trim(),
        lidarr_quality_profile_id: Number($("admLidarrQp").value) || 1,
        lidarr_metadata_profile_id: Number($("admLidarrMp").value) || 1,
        lidarr_root_folder: $("admLidarrRoot").value.trim() || "/music",
        lidarr_timeout_sec: Number($("admLidarrTimeout").value) || 180,
        plex_url: $("admPlexUrl").value.trim(),
        plex_token: $("admPlexToken").value.trim(),
        plex_music_section_id: $("admPlexSection").value.trim(),
        plex_library_path_prefix: $("admPlexPrefix").value.trim(),
      });
      $("admLidarrKey").value = "";
      $("admPlexToken").value = "";
      toast("Saved Lidarr & Plex settings!");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("admTestLidarrBtn").addEventListener("click", async () => {
    $("admLidarrTestResult").textContent = "Testing...";
    try {
      const res = await API.adminTestLidarr();
      const qps = (res.quality_profiles || []).map((p) => `${p.id}:${p.name}`).join(", ");
      $("admLidarrTestResult").textContent = `✓ Connected to Lidarr v${res.version} (Quality Profiles: ${qps || "none"})`;
    } catch (err) {
      $("admLidarrTestResult").textContent = `✕ ${err.message}`;
    }
  });

  $("admTestPlexBtn").addEventListener("click", async () => {
    $("admPlexTestResult").textContent = "Testing...";
    try {
      const res = await API.adminTestPlex();
      const secs = (res.sections || []).map((s) => `${s.id}:${s.title}`).join(", ");
      $("admPlexTestResult").textContent = `✓ Connected! Music sections: ${secs || "none"}`;
    } catch (err) {
      $("admPlexTestResult").textContent = `✕ ${err.message}`;
    }
  });

  $("admSaveSmtpBtn").addEventListener("click", async () => {
    try {
      await API.adminUpdateSettings({
        public_base_url: $("admPublicUrl").value.trim(),
        smtp_host: $("admSmtpHost").value.trim(),
        smtp_port: Number($("admSmtpPort").value) || 587,
        smtp_user: $("admSmtpUser").value.trim(),
        smtp_password: $("admSmtpPass").value,
        smtp_from: $("admSmtpFrom").value.trim(),
        smtp_use_tls: $("admSmtpTls").checked,
        smtp_use_ssl: $("admSmtpSsl").checked,
        lastfm_api_key: $("admLastfmKey").value.trim(),
      });
      $("admSmtpPass").value = "";
      $("admLastfmKey").value = "";
      toast("Saved SMTP & Discovery settings!");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("admSaveGoogleBtn").addEventListener("click", async () => {
    try {
      await API.adminUpdateSettings({
        google_keep_enabled: $("admKeepEnabled").checked,
        google_keep_email: $("admKeepEmail").value.trim(),
        google_keep_master_token: $("admKeepToken").value.trim(),
        google_keep_list_name: $("admKeepList").value.trim() || "Music Requests",
        google_cast_enabled: $("admCastEnabled").checked,
        google_cast_devices: $("admCastDevices").value.split(",").map((s) => s.trim()).filter(Boolean),
      });
      $("admKeepToken").value = "";
      toast("Saved Google Home settings!");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("admPollKeepBtn").addEventListener("click", async () => {
    try {
      const r = await API.adminPollKeep();
      toast(`Google Keep imported ${r.imported_count} requests`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("admScanLibraryBtn").addEventListener("click", async () => {
    try {
      const r = await API.adminScanLibrary();
      toast(`Indexed ${r.indexed_tracks} local tracks${r.plex_scanned ? " & triggered Plex scan" : ""}`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // ------------------------------------------------------------------
  // Init & Background Polling
  // ------------------------------------------------------------------
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }

  loadBootstrap();
  state.pollTimer = setInterval(() => {
    if (document.hidden || !state.boot) return;
    if (state.activeTab === "library") loadLibrary();
  }, 7000);
})();
