/**
 * Shared helpers for muse2api Cookie Import (popup + MV3 background service worker).
 *
 * Cookies are read on demand from chrome.cookies and NEVER persisted in extension storage.
 */

"use strict";

(() => {
  const STORE_KEY = "muse2api_ext_cfg";
  const STATUS_KEY = "muse2api_sync_status";
  const DIGESTS_KEY = "muse2api_sync_digests";

  // Core httpOnly cookies required for generation.
  // hatch_gw / hatch_vml are optional: muse.ai no longer sets them for every session.
  const ESSENTIAL = ["hatch_sess", "hatch_native_auth_device"];
  const WATCHED_COOKIES = ["hatch_sess", "hatch_native_auth_device", "hatch_vml"];

  const SYNC_ALARM = "muse2api-auto-sync";
  const DEBOUNCE_ALARM = "muse2api-cookie-debounce";
  const DEFAULT_SYNC_MINUTES = 360;

  function normBase(v) {
    let str = String(v || "").trim();
    if (!str) return "";
    if (!/^https?:\/\//i.test(str)) str = "https://" + str;
    return str.replace(/\/+$/, "").replace(/\/v1$/i, "");
  }

  function labelKey(label) {
    const clean = String(label || "").trim().toLowerCase();
    return clean || "__default__";
  }

  function safeMap(obj) {
    const out = Object.create(null);
    if (!obj || typeof obj !== "object") return out;
    for (const [k, v] of Object.entries(obj)) {
      if (k === "__proto__" || k === "constructor" || k === "prototype") continue;
      out[k] = v;
    }
    return out;
  }

  function safeGet(obj, key) {
    if (!obj || typeof obj !== "object") return undefined;
    if (key === "__proto__" || key === "constructor" || key === "prototype") return undefined;
    return Object.prototype.hasOwnProperty.call(obj, key) ? obj[key] : undefined;
  }

  function setOwn(obj, key, value) {
    if (key === "__proto__" || key === "constructor" || key === "prototype") return;
    Object.defineProperty(obj, key, {
      value,
      enumerable: true,
      configurable: true,
      writable: true,
    });
  }

  async function getSavedDigest(label) {
    const o = await chrome.storage.local.get(DIGESTS_KEY);
    const map = safeMap(o[DIGESTS_KEY]);
    return safeGet(map, labelKey(label)) || null;
  }

  async function setSavedDigest(label, digest) {
    const o = await chrome.storage.local.get(DIGESTS_KEY);
    const map = Object.assign({}, safeMap(o[DIGESTS_KEY]));
    setOwn(map, labelKey(label), digest);
    await chrome.storage.local.set({ [DIGESTS_KEY]: map });
  }

  function clampIntervalMinutes(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n <= 0) return DEFAULT_SYNC_MINUTES;
    return Math.min(1440, Math.max(15, Math.round(n)));
  }

  // muse.ai ends a login 30 days after sign-in: the earlier expiry of the two login
  // cookies. hatch_vml (48h, re-issued on every renewal) is only a fallback.
  function loginExpiry(expires) {
    if (!expires || typeof expires !== "object") return null;
    const login = ESSENTIAL
      .map((k) => expires[k])
      .filter((v) => typeof v === "number" && v > 0);
    if (login.length) return Math.min(...login);
    const vml = expires["hatch_vml"];
    return typeof vml === "number" && vml > 0 ? vml : null;
  }

  async function readStoreCookies(storeId) {
    const query = { url: "https://muse.ai/api/session" };
    if (storeId) query.storeId = storeId;
    const all = await chrome.cookies.getAll(query);
    const cookies = Object.create(null);
    const expires = Object.create(null);
    for (const c of all) {
      if (!c || !c.name || !c.value) continue;
      if (Object.prototype.hasOwnProperty.call(cookies, c.name)) continue;
      cookies[c.name] = c.value;
      if (c.expirationDate) expires[c.name] = Math.floor(c.expirationDate);
    }
    return { cookies, expires };
  }

  async function digestCookies(cookies, expires) {
    const keys = Object.keys(cookies).sort();
    const canonical = keys.map((k) => [k, cookies[k], (expires && expires[k]) || 0]);
    const bytes = new TextEncoder().encode(JSON.stringify(canonical));
    const buf = await crypto.subtle.digest("SHA-256", bytes);
    return Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, "0")).join("");
  }

  async function uploadCookies({ base, key, label, cookies, expires, upsert = true, accountId = null }) {
    const payload = {
      label: String(label || "").trim(),
      cookies,
      cookie_expires: expires || {},
      upsert: Boolean(upsert),
    };
    if (payload.upsert && accountId) {
      payload.account_id = accountId;
    }

    const res = await fetch(base + "/admin/accounts", {
      method: "POST",
      credentials: "include",
      redirect: "manual",
      headers: {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + key,
      },
      body: JSON.stringify(payload),
    });

    if (res.type === "opaqueredirect" || (res.status >= 300 && res.status < 400)) {
      return { ok: false, kind: "cf_access", status: res.status };
    }

    const contentType = res.headers.get("content-type") || "";
    const text = await res.text();
    let data = null;
    try { data = JSON.parse(text); } catch (_e) { data = null; }

    if (res.ok && (!contentType.includes("application/json") || !data || typeof data !== "object")) {
      return { ok: false, kind: "cf_access", status: res.status };
    }

    if (res.status === 401) {
      return { ok: false, kind: "bad_key", status: 401 };
    }

    if (!res.ok) {
      const detail = data && typeof data.detail === "string" ? data.detail : text.slice(0, 300);
      return { ok: false, kind: "http_error", status: res.status, detail };
    }

    return { ok: true, status: res.status, data: data || {} };
  }

  globalThis.MuseSync = {
    STORE_KEY,
    STATUS_KEY,
    DIGESTS_KEY,
    ESSENTIAL,
    WATCHED_COOKIES,
    SYNC_ALARM,
    DEBOUNCE_ALARM,
    DEFAULT_SYNC_MINUTES,
    normBase,
    labelKey,
    safeMap,
    safeGet,
    setOwn,
    getSavedDigest,
    setSavedDigest,
    clampIntervalMinutes,
    loginExpiry,
    readStoreCookies,
    digestCookies,
    uploadCookies,
  };
})();
