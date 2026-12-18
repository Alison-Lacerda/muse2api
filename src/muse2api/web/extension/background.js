/**
 * muse2api Cookie Import — MV3 background auto-sync service worker.
 *
 * Watches muse.ai core session cookies in the user's configured regular browser
 * store and periodically syncs them to POST {base}/admin/accounts with upsert=true.
 */

"use strict";

importScripts("sync.js");

let syncInFlight = null;

async function loadCfg() {
  const o = await chrome.storage.local.get(MuseSync.STORE_KEY);
  return o[MuseSync.STORE_KEY] || {};
}

async function saveStatus(status) {
  await chrome.storage.local.set({ [MuseSync.STATUS_KEY]: status });
}

async function setBadge(state) {
  if (!chrome.action || !chrome.action.setBadgeText) return;
  if (state === "ok") {
    await chrome.action.setBadgeText({ text: "" });
  } else if (state === "bad_key") {
    await chrome.action.setBadgeBackgroundColor({ color: "#f85149" });
    await chrome.action.setBadgeText({ text: "401" });
  } else {
    await chrome.action.setBadgeBackgroundColor({ color: "#d29922" });
    await chrome.action.setBadgeText({ text: "!" });
  }
}

async function getLastDigest() {
  if (!chrome.storage.session) return null;
  const o = await chrome.storage.session.get(MuseSync.SESSION_DIGEST_KEY);
  return o[MuseSync.SESSION_DIGEST_KEY] || null;
}

async function setLastDigest(digest) {
  if (!chrome.storage.session) return;
  await chrome.storage.session.set({ [MuseSync.SESSION_DIGEST_KEY]: digest });
}

async function reschedule() {
  const cfg = await loadCfg();
  const base = MuseSync.normBase(cfg.base);
  const key = String(cfg.key || "").trim();
  const enabled = Boolean(cfg.autoSync && base && key && cfg.storeId);

  if (!enabled) {
    await chrome.alarms.clear(MuseSync.SYNC_ALARM);
    await chrome.alarms.clear(MuseSync.DEBOUNCE_ALARM);
    return { scheduled: false };
  }

  const periodInMinutes = MuseSync.clampIntervalMinutes(cfg.syncIntervalMinutes);
  await chrome.alarms.create(MuseSync.SYNC_ALARM, {
    delayInMinutes: periodInMinutes,
    periodInMinutes,
  });
  return { scheduled: true, periodInMinutes };
}

async function runSync(trigger) {
  const cfg = await loadCfg();
  const base = MuseSync.normBase(cfg.base);
  const key = String(cfg.key || "").trim();
  const label = String(cfg.label || "").trim();
  const storeId = cfg.storeId;

  if (!cfg.autoSync || !base || !key || !storeId) {
    return { ok: false, skipped: true, reason: "disabled" };
  }

  let origin;
  try {
    origin = new URL(base).origin + "/*";
  } catch (_e) {
    const status = { at: Date.now(), ok: false, error: "invalid_base", trigger };
    await saveStatus(status);
    await setBadge("warn");
    return status;
  }

  const allowed = await chrome.permissions.contains({ origins: [origin] });
  if (!allowed) {
    const status = { at: Date.now(), ok: false, error: "permission_missing", trigger };
    await saveStatus(status);
    await setBadge("warn");
    return status;
  }

  const stores = await chrome.cookies.getAllCookieStores();
  if (!stores.some((s) => s.id === storeId)) {
    const status = { at: Date.now(), ok: false, error: "store_missing", trigger };
    await saveStatus(status);
    await setBadge("warn");
    return status;
  }

  const { cookies, expires } = await MuseSync.readStoreCookies(storeId);
  const missing = MuseSync.ESSENTIAL.filter((n) => !(n in cookies));
  if (missing.length) {
    const status = {
      at: Date.now(),
      ok: false,
      error: "not_logged_in",
      missing,
      trigger,
    };
    await saveStatus(status);
    await setBadge("warn");
    return status;
  }

  const digest = await MuseSync.digestCookies(cookies, expires);
  if (trigger === "cookie_change") {
    const lastDigest = await getLastDigest();
    if (lastDigest && lastDigest === digest) {
      return { ok: true, skipped: true, reason: "unchanged" };
    }
  }

  const idsMap = cfg.accountIdsByLabel && typeof cfg.accountIdsByLabel === "object"
    ? cfg.accountIdsByLabel
    : {};
  const accountId = idsMap[MuseSync.labelKey(label)] || null;

  try {
    const res = await MuseSync.uploadCookies({
      base,
      key,
      label,
      cookies,
      expires,
      upsert: true,
      accountId,
    });

    if (!res.ok) {
      const status = {
        at: Date.now(),
        ok: false,
        accountId,
        label,
        error: res.kind,
        httpStatus: res.status || null,
        detail: res.detail || null,
        expiresAt: MuseSync.loginExpiry(expires),
        trigger,
      };
      await saveStatus(status);
      await setBadge(res.kind === "bad_key" ? "bad_key" : "warn");
      return status;
    }

    const added = (res.data.added && res.data.added[0]) || res.data.account || {};
    const resolvedId = added.id || accountId || null;
    const resolvedLabel = added.label || label;

    await setLastDigest(digest);

    if (resolvedId) {
      const latest = await loadCfg();
      const map = Object.assign(
        {},
        latest.accountIdsByLabel && typeof latest.accountIdsByLabel === "object"
          ? latest.accountIdsByLabel
          : {}
      );
      const lk = MuseSync.labelKey(label);
      if (map[lk] !== resolvedId) {
        map[lk] = resolvedId;
        await chrome.storage.local.set({
          [MuseSync.STORE_KEY]: Object.assign({}, latest, { accountIdsByLabel: map }),
        });
      }
    }

    const status = {
      at: Date.now(),
      ok: true,
      accountId: resolvedId,
      label: resolvedLabel,
      updated: Boolean(res.data.updated),
      expiresAt: MuseSync.loginExpiry(expires),
      error: null,
      trigger,
    };
    await saveStatus(status);
    await setBadge("ok");
    return status;
  } catch (e) {
    const status = {
      at: Date.now(),
      ok: false,
      accountId,
      label,
      error: "network_error",
      detail: e && e.message ? e.message : String(e),
      expiresAt: MuseSync.loginExpiry(expires),
      trigger,
    };
    await saveStatus(status);
    await setBadge("warn");
    return status;
  }
}

function syncNow(trigger) {
  if (syncInFlight) return syncInFlight;
  syncInFlight = runSync(trigger).finally(() => {
    syncInFlight = null;
  });
  return syncInFlight;
}

chrome.runtime.onInstalled.addListener(() => {
  reschedule().catch(() => {});
});

chrome.runtime.onStartup.addListener(() => {
  reschedule().catch(() => {});
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (!alarm) return;
  if (alarm.name === MuseSync.SYNC_ALARM) {
    syncNow("alarm").catch(() => {});
  } else if (alarm.name === MuseSync.DEBOUNCE_ALARM) {
    syncNow("cookie_change").catch(() => {});
  }
});

chrome.cookies.onChanged.addListener((changeInfo) => {
  if (!changeInfo || changeInfo.removed || !changeInfo.cookie) return;
  const c = changeInfo.cookie;
  const domain = String(c.domain || "").toLowerCase();
  if (domain !== "muse.ai" && !domain.endsWith(".muse.ai")) return;
  if (!MuseSync.WATCHED_COOKIES.includes(c.name)) return;

  loadCfg().then((cfg) => {
    if (!cfg.autoSync || !cfg.base || !cfg.key || !cfg.storeId) return;
    if (c.storeId !== cfg.storeId) return;
    return chrome.alarms.create(MuseSync.DEBOUNCE_ALARM, { delayInMinutes: 0.25 });
  }).catch(() => {});
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || typeof msg.type !== "string") return false;
  if (msg.type === "reschedule") {
    reschedule()
      .then((res) => sendResponse({ ok: true, ...res }))
      .catch((e) => sendResponse({ ok: false, error: e && e.message ? e.message : String(e) }));
    return true;
  }
  if (msg.type === "syncNow") {
    reschedule()
      .then(() => syncNow("manual"))
      .then((status) => sendResponse({ ok: true, status }))
      .catch((e) => sendResponse({ ok: false, error: e && e.message ? e.message : String(e) }));
    return true;
  }
  return false;
});
