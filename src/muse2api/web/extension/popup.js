/**
 * muse2api Cookie Import — MV3 Chrome extension popup
 *
 * Reads muse.ai cookies (including httpOnly) via chrome.cookies and POSTs them to
 * POST {base}/admin/accounts with Authorization: Bearer <admin key>.
 *
 * Cookies are NEVER stored in extension storage; only the gateway URL, key, and sync settings are saved.
 * Host permissions: muse.ai + optional gateway URL (requested at save time).
 */

"use strict";

const $ = (id) => document.getElementById(id);
const LANG_KEY = "muse2api_ext_lang";

// ---- i18n ----
const LANG_STRINGS = {
  en: {
    title: "muse2api Cookie Import",
    sub: "Sync the muse.ai login session from this browser to your muse2api gateway in one click.",
    baseLabel: "Gateway URL (BASE URL)",
    basePlaceholder: "http://your-server:18610",
    keyLabel: "Admin Key",
    labelLabel: "Account label (optional)",
    labelPlaceholder: "e.g. muse-main",
    langTitle: "Language",
    syncIntervalTitle: "Sync interval",
    autoSync: "Auto-sync cookies",
    btn: "Read and import",
    copyBtn: "Copy cookie string (for Bulk import)",
    steps: `<b>Before you start:</b><br>
      1. Logged in to <a href="https://muse.ai/" target="_blank" style="color:#2fbfab">muse.ai</a> in <b>this browser</b>.<br>
      2. Gateway URL and Admin Key filled in (from the muse2api dashboard "Accounts" tab).`,
    foot: `Reads muse.ai cookies via <code>chrome.cookies</code> and POSTs to your gateway. Nothing sent to third parties. Cookies never stored.`,
    noBase: "Please enter the Gateway URL first.",
    noKey: "Please enter the Admin Key first.",
    reading: "Reading muse.ai cookies\u2026",
    noCookieStore: "Cannot identify the current window's cookie store. Open the extension from the window logged in to muse.ai (and enable 'Allow in Incognito' in chrome://extensions if using an Incognito window).",
    noCookies: "No muse.ai cookies found.\nOpen and log in to https://muse.ai/ in this browser first, then click again.",
    missingCore: "Read {n} cookies but missing core: {missing}\nLog in to muse.ai until you can see the chat interface, then try again.",
    uploading: "Read {n} cookies, uploading to {base}\u2026",
    permNeeded: "Allow the extension to access {origin}, then click again.",
    cfBlocked: "Blocked by Cloudflare Access login.\nOpen {base}/cdn-cgi/access/logout, sign in again to /dashboard, then retry (or use 'Copy cookie string' below).",
    badKey: "Invalid Admin Key (HTTP 401).\nCopy the correct key from the top of the muse2api dashboard.",
    httpError: "Import failed: HTTP {status}\n{body}",
    successCreated: "\u2713 Imported successfully",
    successUpdated: "\u2713 Synced existing account",
    successBody: "Label: {label}\nAccount ID: {id}\nCookies: {count}\nExpires: {expires}\n",
    windowIncognito: "Incognito",
    windowRegular: "regular",
    cookieSource: "\nCookie source: current {window} window",
    warning: "\nNote: {warning}",
    networkError: "Error: {msg}\n\nCommon causes:\n\u00b7 Wrong Gateway URL or gateway not running\n\u00b7 URL is not https (or cert not trusted)\n\u00b7 Browser blocked cross-origin request",
    copiedCookies: "\u2713 Copied {n} cookies ({window} window) to clipboard. Paste in Dashboard -> Bulk import.",
    copyFailed: "Clipboard copy failed: {msg}",
    auto: "(auto)",
    unknown: "unknown",
    syncOff: "Auto-sync off",
    syncWaiting: "Auto-sync active (every {mins}m). Waiting for first sync.",
    syncIncognitoDenied: "Auto-sync requires a regular browser window (Incognito sessions vanish when closed).",
    syncPermDenied: "Allow access to {origin} to enable auto-sync.",
    syncOk: "Last sync OK ({time}) \u00b7 {id}",
    syncErr: "Last sync error ({time}): {err}",
    syncErrReasons: {
      invalid_base: "invalid Gateway URL",
      permission_missing: "host permission missing",
      store_missing: "browser window unavailable",
      not_logged_in: "not logged in to muse.ai",
      cf_access: "blocked by Cloudflare Access login",
      bad_key: "invalid Admin Key (401)",
      http_error: "gateway returned an error",
      network_error: "network error",
    },
    showKey: "Show",
    hideKey: "Hide",
  },
  pt: {
    title: "Importador de Cookies muse2api",
    sub: "Sincronize a sess\u00e3o do muse.ai deste navegador para o seu gateway muse2api em um clique.",
    baseLabel: "URL do Gateway",
    basePlaceholder: "https://seu-servidor:18610",
    keyLabel: "Chave de administra\u00e7\u00e3o",
    labelLabel: "R\u00f3tulo da conta (opcional)",
    labelPlaceholder: "ex.: muse-principal",
    langTitle: "Idioma",
    syncIntervalTitle: "Intervalo de sincroniza\u00e7\u00e3o",
    autoSync: "Sincronizar automaticamente",
    btn: "Ler e importar",
    copyBtn: "Copiar cookies (importa\u00e7\u00e3o em lote)",
    steps: `<b>Antes de come\u00e7ar:</b><br>
      1. Esteja conectado ao <a href="https://muse.ai/" target="_blank" style="color:#2fbfab">muse.ai</a> neste navegador.<br>
      2. Preencha a URL do Gateway e a chave de administra\u00e7\u00e3o (aba "Contas" do painel muse2api).`,
    foot: `L\u00ea apenas os cookies do muse.ai via <code>chrome.cookies</code> e os envia ao seu gateway. Nada vai para terceiros e os cookies nunca ficam salvos na extens\u00e3o.`,
    noBase: "Informe a URL do Gateway primeiro.",
    noKey: "Informe a chave de administra\u00e7\u00e3o primeiro.",
    reading: "Lendo cookies do muse.ai\u2026",
    noCookieStore: "N\u00e3o foi poss\u00edvel identificar o armazenamento de cookies desta janela. Abra a extens\u00e3o na janela logada no muse.ai (e ative \"Permitir em an\u00f4nima\" em chrome://extensions se estiver usando janela an\u00f4nima).",
    noCookies: "Nenhum cookie do muse.ai encontrado.\nEntre em https://muse.ai/ neste navegador primeiro e tente novamente.",
    missingCore: "Lidos {n} cookies, mas faltam os principais: {missing}\nFa\u00e7a login no muse.ai at\u00e9 abrir o chat e tente novamente.",
    uploading: "Lidos {n} cookies, enviando para {base}\u2026",
    permNeeded: "Permita que a extens\u00e3o acesse {origin} e clique novamente.",
    cfBlocked: "Bloqueado pelo login do Cloudflare Access.\nAbra {base}/cdn-cgi/access/logout, entre novamente em /dashboard e tente de novo (ou use \"Copiar cookies\" abaixo).",
    badKey: "Chave de administra\u00e7\u00e3o inv\u00e1lida (HTTP 401).\nCopie a chave correta no painel muse2api.",
    httpError: "Falha ao importar: HTTP {status}\n{body}",
    successCreated: "\u2713 Conta importada",
    successUpdated: "\u2713 Conta existente sincronizada",
    successBody: "R\u00f3tulo: {label}\nID da conta: {id}\nCookies: {count}\nExpira em: {expires}\n",
    windowIncognito: "an\u00f4nima",
    windowRegular: "normal",
    cookieSource: "\nOrigem dos cookies: janela {window} atual",
    warning: "\nAviso: {warning}",
    networkError: "Erro: {msg}\n\nCausas comuns:\n\u00b7 URL do Gateway errada ou servidor fora do ar\n\u00b7 Certificado HTTPS inv\u00e1lido\n\u00b7 O navegador bloqueou a requisi\u00e7\u00e3o",
    copiedCookies: "\u2713 {n} cookies copiados (janela {window}). Cole no painel em Contas > Importa\u00e7\u00e3o em lote.",
    copyFailed: "Falha ao copiar para a \u00e1rea de transfer\u00eancia: {msg}",
    auto: "(autom\u00e1tico)",
    unknown: "desconhecido",
    syncOff: "Sincroniza\u00e7\u00e3o autom\u00e1tica desligada",
    syncWaiting: "Sincroniza\u00e7\u00e3o ativa (a cada {mins} min). Aguardando primeiro envio.",
    syncIncognitoDenied: "A sincroniza\u00e7\u00e3o autom\u00e1tica exige janela normal (janelas an\u00f4nimas somem ao fechar).",
    syncPermDenied: "Permita o acesso a {origin} para ligar a sincroniza\u00e7\u00e3o autom\u00e1tica.",
    syncOk: "\u00daltima sincroniza\u00e7\u00e3o OK ({time}) \u00b7 {id}",
    syncErr: "\u00daltimo erro ({time}): {err}",
    syncErrReasons: {
      invalid_base: "URL do Gateway inv\u00e1lida",
      permission_missing: "permiss\u00e3o de acesso ausente",
      store_missing: "janela do navegador indispon\u00edvel",
      not_logged_in: "sem login no muse.ai",
      cf_access: "bloqueado pelo Cloudflare Access",
      bad_key: "chave de administra\u00e7\u00e3o inv\u00e1lida (401)",
      http_error: "erro retornado pelo gateway",
      network_error: "erro de rede",
    },
    showKey: "Mostrar",
    hideKey: "Ocultar",
  },
  vi: {
    title: "muse2api Nh\u1eadp Cookie",
    sub: "Nh\u1eadp cookie \u0111\u0103ng nh\u1eadp muse.ai v\u00e0o gateway muse2api ch\u1ec9 b\u1eb1ng m\u1ed9t c\u00fa nh\u1ea5p.",
    baseLabel: "\u0110\u1ecba ch\u1ec9 gateway (BASE URL)",
    basePlaceholder: "http://your-server:18610",
    keyLabel: "Admin Key",
    labelLabel: "Nh\u00e3n t\u00e0i kho\u1ea3n (t\u00f9y ch\u1ecdn)",
    labelPlaceholder: "vd: muse-main",
    langTitle: "Ng\u00f4n ng\u1eef",
    syncIntervalTitle: "Chu k\u1ef3 \u0111\u1ed3ng b\u1ed9",
    autoSync: "T\u1ef1 \u0111\u1ed9ng \u0111\u1ed3ng b\u1ed9 cookie",
    btn: "\u0110\u1ecdc v\u00e0 nh\u1eadp",
    copyBtn: "Sao ch\u00e9p chu\u1ed7i cookie (Bulk import)",
    steps: `<b>Tr\u01b0\u1edbc khi b\u1eaft \u0111\u1ea7u:</b><br>
      1. \u0110\u00e3 \u0111\u0103ng nh\u1eadp <a href="https://muse.ai/" target="_blank" style="color:#2fbfab">muse.ai</a> tr\u00ean tr\u00ecnh duy\u1ec7t n\u00e0y.<br>
      2. \u0110i\u1ec1n s\u1eb5n \u0111\u1ecba ch\u1ec9 gateway v\u00e0 Admin Key (l\u1ea5y t\u1eeb tab \u201cAccounts\u201d tr\u00ean dashboard muse2api).`,
    foot: `\u0110\u1ecdc cookie muse.ai qua <code>chrome.cookies</code> v\u00e0 POST l\u00ean gateway c\u1ee7a b\u1ea1n. Kh\u00f4ng g\u1eedi l\u00ean b\u00ean th\u1ee9 ba. Cookie kh\u00f4ng \u0111\u01b0\u1ee3c l\u01b0u trong extension.`,
    noBase: "Vui l\u00f2ng nh\u1eadp \u0111\u1ecba ch\u1ec9 gateway tr\u01b0\u1edbc.",
    noKey: "Vui l\u00f2ng nh\u1eadp Admin Key tr\u01b0\u1edbc.",
    reading: "\u0110ang \u0111\u1ecdc cookie muse.ai\u2026",
    noCookieStore: "Kh\u00f4ng x\u00e1c \u0111\u1ecbnh \u0111\u01b0\u1ee3c kho cookie c\u1ee7a c\u1eeda s\u1ed5 hi\u1ec7n t\u1ea1i.",
    noCookies: "Kh\u00f4ng t\u00ecm th\u1ea5y cookie muse.ai.\nH\u00e3y m\u1edf v\u00e0 \u0111\u0103ng nh\u1eadp https://muse.ai/ tr\u00ean tr\u00ecnh duy\u1ec7t n\u00e0y tr\u01b0\u1edbc.",
    missingCore: "\u0110\u1ecdc \u0111\u01b0\u1ee3c {n} cookie nh\u01b0ng thi\u1ebfu core: {missing}\n\u0110\u0103ng nh\u1eadp muse.ai \u0111\u1ebfn khi th\u1ea5y giao di\u1ec7n chat r\u1ed3i th\u1eed l\u1ea1i.",
    uploading: "\u0110\u1ecdc \u0111\u01b0\u1ee3c {n} cookie, \u0111ang t\u1ea3i l\u00ean {base}\u2026",
    permNeeded: "H\u00e3y c\u1ea5p quy\u1ec1n truy c\u1eadp {origin} r\u1ed3i th\u1eed l\u1ea1i.",
    cfBlocked: "B\u1ecb ch\u1eb7n b\u1edfi Cloudflare Access.\nM\u1edf {base}/cdn-cgi/access/logout, \u0111\u0103ng nh\u1eadp l\u1ea1i v\u00e0 th\u1eed l\u1ea1i.",
    badKey: "Admin Key kh\u00f4ng \u0111\u00fang (HTTP 401).\nSao ch\u00e9p key t\u1eeb dashboard muse2api.",
    httpError: "Nh\u1eadp th\u1ea5t b\u1ea1i: HTTP {status}\n{body}",
    successCreated: "\u2713 Nh\u1eadp th\u00e0nh c\u00f4ng",
    successUpdated: "\u2713 \u0110\u00e3 \u0111\u1ed3ng b\u1ed9 t\u00e0i kho\u1ea3n",
    successBody: "Nh\u00e3n: {label}\nID: {id}\nS\u1ed1 cookie: {count}\nH\u1ebft h\u1ea1n: {expires}\n",
    windowIncognito: "\u1ea9n danh",
    windowRegular: "th\u01b0\u1eddng",
    cookieSource: "\nNgu\u1ed3n cookie: c\u1eeda s\u1ed5 {window}",
    warning: "\nL\u01b0u \u00fd: {warning}",
    networkError: "L\u1ed7i: {msg}\n\nNgu\u1ed3n th\u01b0\u1eddng g\u1eb7p:\n\u00b7 \u0110\u1ecba ch\u1ec9 gateway sai ho\u1eb7c gateway ch\u01b0a ch\u1ea1y\n\u00b7 Kh\u00f4ng ph\u1ea3i https\n\u00b7 Tr\u00ecnh duy\u1ec7t ch\u1eb7n y\u00eau c\u1ea7u cross-origin",
    copiedCookies: "\u2713 \u0110\u00e3 sao ch\u00e9p {n} cookie (c\u1eeda s\u1ed5 {window}).",
    copyFailed: "Kh\u00f4ng th\u1ec3 sao ch\u00e9p: {msg}",
    auto: "(t\u1ef1 \u0111\u1ed9ng)",
    unknown: "ch\u01b0a bi\u1ebft",
    syncOff: "T\u1ef1 \u0111\u1ed9ng \u0111\u1ed3ng b\u1ed9 \u0111ang t\u1eaft",
    syncWaiting: "\u0110ang b\u1eadt (m\u1ed7i {mins} ph\u00fat). \u0110ang ch\u1edd l\u1ea7n g\u1eedi \u0111\u1ea7u.",
    syncIncognitoDenied: "T\u1ef1 \u0111\u1ed9ng \u0111\u1ed3ng b\u1ed9 c\u1ea7n c\u1eeda s\u1ed5 th\u01b0\u1eddng.",
    syncPermDenied: "H\u00e3y c\u1ea5p quy\u1ec1n cho {origin} \u0111\u1ec3 b\u1eadt t\u1ef1 \u0111\u1ed9ng.",
    syncOk: "L\u1ea7n cu\u1ed1i OK ({time}) \u00b7 {id}",
    syncErr: "L\u1ed7i ({time}): {err}",
    syncErrReasons: {},
    showKey: "Hi\u1ec7n",
    hideKey: "\u1ea8n",
  },
  zh: {
    title: "muse2api Cookie \u5bfc\u5165",
    sub: "\u4e00\u952e\u628a muse.ai \u767b\u5f55 Cookie \u5bfc\u5165\u5230\u4f60\u7684 muse2api \u7f51\u5173\u3002",
    baseLabel: "\u7f51\u5173\u5730\u5740\uff08BASE URL\uff09",
    basePlaceholder: "http://your-server:18610",
    keyLabel: "Admin Key",
    labelLabel: "\u8d26\u53f7\u6807\u7b7e\uff08\u53ef\u7559\u7a7a\uff09",
    labelPlaceholder: "\u4f8b\u5982 muse-main",
    langTitle: "\u8bed\u8a00",
    syncIntervalTitle: "\u540c\u6b65\u95f4\u9694",
    autoSync: "\u81ea\u52a8\u540c\u6b65 Cookie",
    btn: "\u8bfb\u53d6\u5e76\u5bfc\u5165",
    copyBtn: "\u590d\u5236 Cookie \u5b57\u7b26\u4e32\uff08Bulk import\uff09",
    steps: `<b>\u5f00\u59cb\u524d\u8bf7\u786e\u8ba4\uff1a</b><br>
      1. \u5df2\u5728<b>\u8fd9\u4e2a\u6d4f\u89c8\u5668</b>\u767b\u5f55\u4e86 <a href="https://muse.ai/" target="_blank" style="color:#2fbfab">muse.ai</a>\u3002<br>
      2. \u5df2\u586b\u5199\u7f51\u5173\u5730\u5740\u548c Admin Key\uff08\u4ece muse2api \u7ba1\u7406\u9875\u300c\u8d26\u53f7\u300d\u6807\u7b7e\u9875\u9876\u90e8\u590d\u5236\uff09\u3002`,
    foot: `\u901a\u8fc7 <code>chrome.cookies</code> \u8bfb\u53d6 muse.ai Cookie\uff0cPOST \u5230\u4f60\u586b\u5199\u7684\u7f51\u5173\u3002\u4e0d\u4e0a\u4f20\u5230\u4efb\u4f55\u7b2c\u4e09\u65b9\u3002Cookie \u4e0d\u4f1a\u5b58\u5165\u6269\u5c55\u7a0b\u5e8f\u5b58\u50a8\u3002`,
    noBase: "\u8bf7\u5148\u586b\u5199\u7f51\u5173\u5730\u5740\u3002",
    noKey: "\u8bf7\u5148\u586b\u5199 Admin Key\u3002",
    reading: "\u6b63\u5728\u8bfb\u53d6 muse.ai Cookie\u2026",
    noCookieStore: "\u65e0\u6cd5\u8bc6\u522b\u5f53\u524d\u7a97\u53e3\u7684 Cookie \u5b58\u50a8\u3002",
    noCookies: "\u6ca1\u6709\u627e\u5230 muse.ai Cookie\u3002\n\u8bf7\u5148\u5728\u8fd9\u4e2a\u6d4f\u89c8\u5668\u767b\u5f55 https://muse.ai/\uff0c\u518d\u56de\u6765\u70b9\u51fb\u3002",
    missingCore: "\u8bfb\u5230 {n} \u6761 Cookie\uff0c\u4f46\u7f3a\u5c11\u6838\u5fc3\u9879\uff1a{missing}\n\u8bf7\u767b\u5f55\u5230\u80fd\u770b\u5230\u804a\u5929\u754c\u9762\u518d\u91cd\u8bd5\u3002",
    uploading: "\u8bfb\u5230 {n} \u6761 Cookie\uff0c\u6b63\u5728\u4e0a\u4f20\u5230 {base}\u2026",
    permNeeded: "\u8bf7\u5141\u8bb8\u8bbf\u95ee {origin} \u540e\u91cd\u8bd5\u3002",
    cfBlocked: "\u88ab Cloudflare Access \u62e6\u622a\u3002\n\u8bf7\u6253\u5f00 {base}/cdn-cgi/access/logout \u91cd\u65b0\u767b\u5f55\u540e\u91cd\u8bd5\u3002",
    badKey: "Admin Key \u9519\u8bef\uff08HTTP 401\uff09\u3002\n\u8bf7\u4ece muse2api \u7ba1\u7406\u9875\u590d\u5236\u6b63\u786e\u7684 Key\u3002",
    httpError: "\u5bfc\u5165\u5931\u8d25\uff1aHTTP {status}\n{body}",
    successCreated: "\u2713 \u5bfc\u5165\u6210\u529f",
    successUpdated: "\u2713 \u5df2\u540c\u6b65\u73b0\u6709\u8d26\u53f7",
    successBody: "\u6807\u7b7e\uff1a{label}\nID\uff1a{id}\nCookie \u6570\uff1a{count}\n\u5230\u671f\uff1a{expires}\n",
    windowIncognito: "\u65e0\u75d5",
    windowRegular: "\u666e\u901a",
    cookieSource: "\nCookie \u6765\u6e90\uff1a\u5f53\u524d{window}\u7a97\u53e3",
    warning: "\n\u6ce8\u610f\uff1a{warning}",
    networkError: "\u51fa\u9519\uff1a{msg}\n\n\u5e38\u89c1\u539f\u56e0\uff1a\n\u00b7 \u7f51\u5173\u5730\u5740\u586b\u9519\u6216\u7f51\u5173\u672a\u542f\u52a8\n\u00b7 \u4e0d\u662f https\uff08\u6216\u8bc1\u4e66\u4e0d\u53ef\u4fe1\uff09\n\u00b7 \u6d4f\u89c8\u5668\u62e6\u622a\u4e86\u8de8\u57df\u8bf7\u6c42",
    copiedCookies: "\u2713 \u5df2\u590d\u5236 {n} \u6761 Cookie\uff08{window}\u7a97\u53e3\uff09\u3002",
    copyFailed: "\u590d\u5236\u5931\u8d25\uff1a{msg}",
    auto: "(\u81ea\u52a8)",
    unknown: "\u672a\u77e5",
    syncOff: "\u81ea\u52a8\u540c\u6b65\u5df2\u5173\u95ed",
    syncWaiting: "\u81ea\u52a8\u540c\u6b65\u5df2\u5f00\u542f\uff08\u6bcf {mins} \u5206\u949f\uff09\u3002",
    syncIncognitoDenied: "\u81ea\u52a8\u540c\u6b65\u9700\u5728\u666e\u901a\u7a97\u53e3\u4e2d\u5f00\u542f\u3002",
    syncPermDenied: "\u8bf7\u5141\u8bb8\u8bbf\u95ee {origin} \u4ee5\u542f\u7528\u81ea\u52a8\u540c\u6b65\u3002",
    syncOk: "\u6700\u8fd1\u540c\u6b65\u6210\u529f ({time}) \u00b7 {id}",
    syncErr: "\u6700\u8fd1\u51fa\u9519 ({time}): {err}",
    syncErrReasons: {},
    showKey: "\u663e\u793a",
    hideKey: "\u9690\u85cf",
  },
};

// ---- language ----
let lang = "pt";
try {
  const saved = localStorage.getItem(LANG_KEY);
  if (saved && LANG_STRINGS[saved]) lang = saved;
  else if (/^en\b/i.test(navigator.language || "")) lang = "en";
  else if (/^zh\b/i.test(navigator.language || "")) lang = "zh";
  else if (/^vi\b/i.test(navigator.language || "")) lang = "vi";
} catch (_e) {}

function s(key, vars) {
  const tmpl = LANG_STRINGS[lang][key] || LANG_STRINGS.en[key] || key;
  if (!vars) return tmpl;
  return tmpl.replace(/\{(\w+)\}/g, (m, k) => (k in vars ? String(vars[k]) : m));
}

function uiLocale() {
  if (lang === "pt") return "pt-BR";
  if (lang === "zh") return "zh-CN";
  return lang;
}

function applyLang() {
  try { localStorage.setItem(LANG_KEY, lang); } catch (_e) {}
  $("langSel").value = lang;
  document.title = s("title");
  $("t-title").textContent = s("title");
  $("t-sub").textContent = s("sub");
  $("t-base-label").textContent = s("baseLabel");
  $("t-key-label").textContent = s("keyLabel");
  $("t-label-label").textContent = s("labelLabel");
  $("base").placeholder = s("basePlaceholder");
  $("label").placeholder = s("labelPlaceholder");
  $("langSel").title = s("langTitle");
  $("syncInterval").title = s("syncIntervalTitle");
  $("t-auto-sync").textContent = s("autoSync");
  $("go").textContent = s("btn");
  $("copy").textContent = s("copyBtn");
  $("t-steps").innerHTML = s("steps");
  $("t-foot").innerHTML = s("foot");
  $("toggleKey").textContent = $("key").type === "text" ? s("hideKey") : s("showKey");
  document.documentElement.lang = uiLocale();
}

// ---- log (text-only DOM rendering; never interpolates untrusted text into HTML) ----
function log(text, cls) {
  const el = $("log");
  el.className = "show";
  el.textContent = "";
  if (cls) {
    const span = document.createElement("span");
    span.className = cls;
    span.textContent = text;
    el.appendChild(span);
  } else {
    el.textContent = text;
  }
}

async function readCfg() {
  const o = await chrome.storage.local.get(MuseSync.STORE_KEY);
  return o[MuseSync.STORE_KEY] || {};
}

async function writeCfg(patch) {
  const prev = await readCfg();
  const next = Object.assign({}, prev, patch);
  await chrome.storage.local.set({ [MuseSync.STORE_KEY]: next });
  return next;
}

async function notifyBackground(type) {
  try {
    return await chrome.runtime.sendMessage({ type });
  } catch (_e) {
    return null;
  }
}

async function renderSyncStatus() {
  const cfg = await readCfg();
  const o = await chrome.storage.local.get(MuseSync.STATUS_KEY);
  const st = o[MuseSync.STATUS_KEY];
  const el = $("syncStatus");
  if (!cfg.autoSync) {
    el.className = "sync-status";
    el.textContent = s("syncOff");
    return;
  }
  if (!st || !st.at) {
    el.className = "sync-status";
    el.textContent = s("syncWaiting", { mins: MuseSync.clampIntervalMinutes(cfg.syncIntervalMinutes) });
    return;
  }
  const timeStr = new Date(st.at).toLocaleTimeString(uiLocale(), { hour: "2-digit", minute: "2-digit" });
  if (st.ok) {
    el.className = "sync-status ok";
    el.textContent = s("syncOk", { time: timeStr, id: st.accountId || st.label || "?" });
  } else {
    el.className = "sync-status warn";
    const reasons = (LANG_STRINGS[lang] && LANG_STRINGS[lang].syncErrReasons) || {};
    const errText = reasons[st.error] || st.detail || st.error || "erro";
    el.textContent = s("syncErr", { time: timeStr, err: errText });
  }
}

// ---- config ----
async function loadCfg() {
  const c = await readCfg();
  if (c.base) $("base").value = c.base;
  if (c.key) $("key").value = c.key;
  if (c.label) $("label").value = c.label;
  $("autoSync").checked = Boolean(c.autoSync);
  const mins = String(MuseSync.clampIntervalMinutes(c.syncIntervalMinutes));
  if ([...$("syncInterval").options].some((opt) => opt.value === mins)) {
    $("syncInterval").value = mins;
  }
  // Auto-detect from active tab if on the dashboard
  if (!c.base) {
    try {
      const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
      const u = tab && tab.url ? new URL(tab.url) : null;
      if (u && /\/dashboard/.test(u.pathname)) {
        $("base").value = u.origin;
        const k = new URLSearchParams(u.search).get("key");
        if (k) $("key").value = k;
      }
    } catch (_e) {}
  }
  await renderSyncStatus();
}

// ---- cookie reading ----
async function grabCookies() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const stores = await chrome.cookies.getAllCookieStores();
  const store = tab && stores.find((st) => st.tabIds.includes(tab.id));
  if (!store) {
    throw new Error(s("noCookieStore"));
  }
  const windowKind = tab.incognito ? s("windowIncognito") : s("windowRegular");
  const { cookies, expires } = await MuseSync.readStoreCookies(store.id);
  return { cookies, expires, windowKind, storeId: store.id, incognito: Boolean(tab.incognito) };
}

// ---- main action ----
async function run() {
  const base = MuseSync.normBase($("base").value);
  const key = $("key").value.trim();
  const label = $("label").value.trim();
  const syncIntervalMinutes = MuseSync.clampIntervalMinutes($("syncInterval").value);

  if (!base) { log(s("noBase"), "bad"); return; }
  if (!key) { log(s("noKey"), "bad"); return; }

  $("go").disabled = true;
  log(s("reading"));

  try {
    const { cookies, expires, windowKind, storeId, incognito } = await grabCookies();
    const names = Object.keys(cookies);
    if (!names.length) {
      log(s("noCookies"), "bad");
      return;
    }
    const missing = MuseSync.ESSENTIAL.filter((n) => !(n in cookies));
    if (missing.length) {
      log(s("missingCore", { n: names.length, missing: missing.join(", ") }), "warn");
      return;
    }

    log(s("uploading", { n: names.length, base }));

    const origin = new URL(base).origin + "/*";
    const allowed = await chrome.permissions.request({ origins: [origin] });
    if (!allowed) {
      log(s("permNeeded", { origin: new URL(base).origin }), "bad");
      return;
    }

    const cfg = await readCfg();
    const idsMap = Object.assign({}, MuseSync.safeMap(cfg.accountIdsByLabel));
    const upsert = !(incognito && !label);
    const knownId = upsert ? (MuseSync.safeGet(idsMap, MuseSync.labelKey(label)) || null) : null;

    const res = await MuseSync.uploadCookies({
      base,
      key,
      label,
      cookies,
      expires,
      upsert,
      accountId: knownId,
    });

    if (!res.ok) {
      if (res.kind === "cf_access") {
        log(s("cfBlocked", { base }), "warn");
        return;
      }
      if (res.kind === "bad_key") {
        log(s("badKey"), "bad");
        return;
      }
      log(s("httpError", { status: res.status || "?", body: res.detail || "" }), "bad");
      return;
    }

    const data = res.data;
    const added = (data.added && data.added[0]) || data.account || {};
    if (added.id && upsert) {
      MuseSync.setOwn(idsMap, MuseSync.labelKey(label), added.id);
    }
    if (incognito) {
      // Never overwrite regular-window syncLabel / syncStoreId from an Incognito import.
      if (added.id && upsert) {
        await writeCfg({ accountIdsByLabel: idsMap });
      }
    } else {
      await writeCfg({
        base,
        key,
        label,
        syncLabel: label,
        syncStoreId: storeId,
        storeId,
        syncIntervalMinutes,
        accountIdsByLabel: idsMap,
      });
      await MuseSync.setSavedDigest(label, await MuseSync.digestCookies(cookies, expires));
      await chrome.storage.local.set({
        [MuseSync.STATUS_KEY]: {
          at: Date.now(),
          ok: true,
          accountId: added.id || knownId || null,
          label: added.label || label,
          updated: Boolean(data.updated),
          expiresAt: added.expires_at || MuseSync.loginExpiry(expires),
          error: null,
          trigger: "manual",
        },
      });
      if (chrome.action && chrome.action.setBadgeText) {
        await chrome.action.setBadgeText({ text: "" });
      }
    }

    const expTs = added.expires_at || MuseSync.loginExpiry(expires);
    const header = data.updated ? s("successUpdated") : s("successCreated");
    log(
      header + "\n"
      + s("successBody", {
        label: added.label || label || s("auto"),
        id: added.id || "?",
        count: added.cookie_count || names.length,
        expires: expTs ? new Date(expTs * 1000).toLocaleString(uiLocale()) : s("unknown"),
      })
      + s("cookieSource", { window: windowKind })
      + (data.warning ? s("warning", { warning: data.warning }) : ""),
      "ok"
    );

    if (!incognito) {
      if (cfg.autoSync) {
        await notifyBackground("reschedule");
      }
      await renderSyncStatus();
    }
  } catch (e) {
    log(s("networkError", { msg: e && e.message ? e.message : String(e) }), "bad");
  } finally {
    $("go").disabled = false;
  }
}

async function copyCookies() {
  const label = $("label").value.trim();
  $("copy").disabled = true;
  log(s("reading"));

  try {
    const { cookies, windowKind } = await grabCookies();
    const names = Object.keys(cookies);
    if (!names.length) {
      log(s("noCookies"), "bad");
      return;
    }
    const missing = MuseSync.ESSENTIAL.filter((n) => !(n in cookies));
    if (missing.length) {
      log(s("missingCore", { n: names.length, missing: missing.join(", ") }), "warn");
      return;
    }
    const raw = Object.entries(cookies).map(([k, v]) => `${k}=${v}`).join("; ");
    const line = label ? `${label} | ${raw}` : raw;
    await navigator.clipboard.writeText(line);
    log(s("copiedCookies", { n: names.length, window: windowKind }), "ok");
  } catch (e) {
    log(s("copyFailed", { msg: e && e.message ? e.message : String(e) }), "bad");
  } finally {
    $("copy").disabled = false;
  }
}

async function onSyncToggle() {
  const enabled = $("autoSync").checked;
  const syncIntervalMinutes = MuseSync.clampIntervalMinutes($("syncInterval").value);

  if (!enabled) {
    await writeCfg({ autoSync: false, syncIntervalMinutes });
    await notifyBackground("reschedule");
    await renderSyncStatus();
    return;
  }

  const base = MuseSync.normBase($("base").value);
  const key = $("key").value.trim();
  const label = $("label").value.trim();
  if (!base) { $("autoSync").checked = false; log(s("noBase"), "bad"); return; }
  if (!key) { $("autoSync").checked = false; log(s("noKey"), "bad"); return; }

  let originObj;
  try {
    originObj = new URL(base);
  } catch (_e) {
    $("autoSync").checked = false;
    log(s("noBase"), "bad");
    return;
  }
  // Request host permission before any other await so the user gesture is preserved.
  const allowed = await chrome.permissions.request({ origins: [originObj.origin + "/*"] });
  if (!allowed) {
    $("autoSync").checked = false;
    log(s("syncPermDenied", { origin: originObj.origin }), "bad");
    return;
  }

  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (tab && tab.incognito) {
    $("autoSync").checked = false;
    log(s("syncIncognitoDenied"), "warn");
    return;
  }
  const stores = await chrome.cookies.getAllCookieStores();
  const store = tab && stores.find((st) => st.tabIds.includes(tab.id));
  if (!store) {
    $("autoSync").checked = false;
    log(s("syncIncognitoDenied"), "warn");
    return;
  }

  await writeCfg({
    base,
    key,
    label,
    syncLabel: label,
    syncStoreId: store.id,
    storeId: store.id,
    autoSync: true,
    syncIntervalMinutes,
  });
  await notifyBackground("syncNow");
  await renderSyncStatus();
}

async function onIntervalChange() {
  const syncIntervalMinutes = MuseSync.clampIntervalMinutes($("syncInterval").value);
  const cfg = await writeCfg({ syncIntervalMinutes });
  if (cfg.autoSync) {
    await notifyBackground("reschedule");
  }
  await renderSyncStatus();
}

// ---- init ----
applyLang();
$("langSel").addEventListener("change", (e) => {
  lang = e.target.value;
  applyLang();
  renderSyncStatus().catch(() => {});
});
$("go").addEventListener("click", run);
$("copy").addEventListener("click", copyCookies);
$("toggleKey").addEventListener("click", () => {
  const input = $("key");
  input.type = input.type === "password" ? "text" : "password";
  $("toggleKey").textContent = input.type === "text" ? s("hideKey") : s("showKey");
});
$("autoSync").addEventListener("change", () => onSyncToggle().catch((e) => {
  log(s("networkError", { msg: e && e.message ? e.message : String(e) }), "bad");
}));
$("syncInterval").addEventListener("change", () => onIntervalChange().catch(() => {}));
loadCfg();
