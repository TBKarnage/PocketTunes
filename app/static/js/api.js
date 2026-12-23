const API = {
  async request(path, options = {}) {
    const opts = {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    };
    const resp = await fetch(path, opts);
    if (resp.status === 204) return null;
    const text = await resp.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch (_) {
      data = { detail: text };
    }
    if (!resp.ok) {
      const err = new Error(
        (data && (typeof data.detail === "string" ? data.detail : data.detail?.message)) ||
          `HTTP ${resp.status}`
      );
      err.status = resp.status;
      err.payload = data;
      throw err;
    }
    return data;
  },

  bootstrap: () => API.request("/api/bootstrap"),
  selectFamily: (id) => API.request(`/api/family/select/${id}`, { method: "POST" }),

  parentLogin: (pin) => API.request("/api/parent/login", { method: "POST", body: JSON.stringify({ pin }) }),
  parentLogout: () => API.request("/api/parent/logout", { method: "POST" }),
  changePin: (current_pin, new_pin) =>
    API.request("/api/parent/pin", { method: "POST", body: JSON.stringify({ current_pin, new_pin }) }),

  searchTracks: (q, mode = "all", kidId = null) => {
    const params = new URLSearchParams({ q, mode });
    if (kidId) params.set("kid_id", String(kidId));
    return API.request(`/api/search?${params}`);
  },
  searchAlbums: (q, kidId = null) => {
    const params = new URLSearchParams({ q });
    if (kidId) params.set("kid_id", String(kidId));
    return API.request(`/api/search/albums?${params}`);
  },
  getAlbumDetails: (provider, albumId, kidId = null) => {
    const params = new URLSearchParams();
    if (kidId) params.set("kid_id", String(kidId));
    const suffix = params.toString() ? `?${params}` : "";
    return API.request(`/api/albums/${provider}/${encodeURIComponent(albumId)}${suffix}`);
  },
  getRecommendations: ({ artist, title = "", genre = "", kidId = null, limit = 10 }) => {
    const params = new URLSearchParams({ artist, title, genre, limit: String(limit) });
    if (kidId) params.set("kid_id", String(kidId));
    return API.request(`/api/recommendations?${params}`);
  },

  listRequests: (params = {}) => {
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "") qs.set(k, String(v));
    });
    const s = qs.toString();
    return API.request(`/api/requests${s ? "?" + s : ""}`);
  },
  createRequest: (payload) =>
    API.request("/api/requests", { method: "POST", body: JSON.stringify(payload) }),
  createAlbumRequest: (payload) =>
    API.request("/api/requests/album", { method: "POST", body: JSON.stringify(payload) }),
  getRequestLyrics: (id) => API.request(`/api/requests/${id}/lyrics`),
  approveRequest: (id, payload = {}) =>
    API.request(`/api/requests/${id}/approve`, { method: "POST", body: JSON.stringify(payload) }),
  declineRequest: (id, reason) =>
    API.request(`/api/requests/${id}/decline`, { method: "POST", body: JSON.stringify({ reason }) }),
  retryRequest: (id) => API.request(`/api/requests/${id}/retry`, { method: "POST" }),
  deleteRequest: (id) => API.request(`/api/requests/${id}`, { method: "DELETE" }),
  cleanupRequests: (scope) =>
    API.request("/api/requests/cleanup", { method: "POST", body: JSON.stringify({ scope }) }),

  bulkPreview: (payload) =>
    API.request("/api/bulk/preview", { method: "POST", body: JSON.stringify(payload) }),
  bulkCommit: (payload) =>
    API.request("/api/bulk/commit", { method: "POST", body: JSON.stringify(payload) }),

  exportManifest: ({ kidId = null, unsyncedOnly = false } = {}) => {
    const qs = new URLSearchParams({ unsynced_only: String(unsyncedOnly) });
    if (kidId) qs.set("kid_id", String(kidId));
    return API.request(`/api/export/manifest?${qs}`);
  },
  markSynced: (request_ids, synced = true) =>
    API.request("/api/export/mark-synced", { method: "POST", body: JSON.stringify({ request_ids, synced }) }),

  getFamily: () => API.request("/api/family"),
  updateFamily: (payload) =>
    API.request("/api/family", { method: "PUT", body: JSON.stringify(payload) }),
  addKid: (payload) =>
    API.request("/api/family/kids", { method: "POST", body: JSON.stringify(payload) }),
  updateKid: (id, payload) =>
    API.request(`/api/family/kids/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteKid: (id) => API.request(`/api/family/kids/${id}`, { method: "DELETE" }),
  rotateWebdav: () => API.request("/api/family/webdav/rotate", { method: "POST" }),

  subscribePush: (sub) =>
    API.request("/api/notifications/push/subscribe", { method: "POST", body: JSON.stringify(sub) }),
  testEmail: () => API.request("/api/notifications/test-email", { method: "POST" }),
  testWebhook: () => API.request("/api/notifications/test-webhook", { method: "POST" }),
  sendDigestNow: () => API.request("/api/notifications/send-digest-now", { method: "POST" }),

  // Super-Admin
  adminListFamilies: () => API.request("/api/admin/families"),
  adminCreateFamily: (payload) =>
    API.request("/api/admin/families", { method: "POST", body: JSON.stringify(payload) }),
  adminDeleteFamily: (id) => API.request(`/api/admin/families/${id}`, { method: "DELETE" }),
  adminListRequests: () => API.request("/api/admin/requests"),
  adminGetSettings: () => API.request("/api/admin/settings"),
  adminUpdateSettings: (payload) =>
    API.request("/api/admin/settings", { method: "PUT", body: JSON.stringify(payload) }),
  adminTestLidarr: () => API.request("/api/admin/lidarr/test", { method: "POST" }),
  adminTestPlex: () => API.request("/api/admin/plex/test", { method: "POST" }),
  adminScanLibrary: () => API.request("/api/admin/library/scan", { method: "POST" }),
  adminPollKeep: () => API.request("/api/admin/keep/poll", { method: "POST" }),
  adminAnnounceCast: (message) =>
    API.request("/api/admin/cast/announce", { method: "POST", body: JSON.stringify({ message }) }),
};
