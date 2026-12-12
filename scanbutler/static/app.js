"use strict";

// Scanbutler's web interface: the login, status and account pages. Text from
// the server goes in with textContent only, never as HTML.

const $ = (selector) => document.querySelector(selector);

// Every request that changes something carries this header; the server
// refuses others, which stops cross-site requests.
async function api(method, path, body) {
  const options = { method, headers: { "X-Scanbutler": "1" }, credentials: "same-origin" };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  if (response.status === 401 && document.body.dataset.page !== "login") {
    location.assign("/login");
    throw new Error("not logged in");
  }
  const data = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) {
    const error = new Error(describe(data, response));
    error.status = response.status;
    throw error;
  }
  return data;
}

function describe(data, response) {
  if (response.status === 429) {
    const wait = Number(response.headers.get("Retry-After") || 0);
    const minutes = Math.ceil(wait / 60);
    return wait > 60 ? `Too many attempts. Try again in ${minutes} minutes.` : "Too many attempts. Try again in a moment.";
  }
  const detail = data && data.detail;
  if (typeof detail === "string") return detail.charAt(0).toUpperCase() + detail.slice(1) + ".";
  if (Array.isArray(detail)) return "Check the fields and try again.";
  return `The server answered ${response.status}.`;
}

function say(element, text, error = true) {
  element.textContent = text || "";
  element.hidden = !text;
  element.classList.toggle("is-error", Boolean(text) && error);
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

// Times as bare local dates and times: 2026-12-12 14:05.
function when(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

// ---- Passkeys ------------------------------------------------------------

// The server sends options as JSON with binary fields in base64url, and
// expects the browser's answer the same way.
const b64url = {
  decode(text) {
    const b64 = text.replace(/-/g, "+").replace(/_/g, "/").padEnd(Math.ceil(text.length / 4) * 4, "=");
    return Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  },
  encode(buffer) {
    let text = "";
    for (const byte of new Uint8Array(buffer)) text += String.fromCharCode(byte);
    return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  },
};

const credentialList = (list) => (list || []).map((c) => ({ ...c, id: b64url.decode(c.id) }));

// Why passkeys can't be used here, or "" when they can. The page must be
// opened at the address passkeys are registered for.
function passkeyObstacle(origin) {
  if (!origin) {
    return "Passkeys need WEB_PUBLIC_URL: the https address of Scanbutler behind a reverse proxy, such as https://scanbutler.example.com.";
  }
  if (location.origin !== origin) return `Passkeys work at ${origin}; this page is open at ${location.origin}.`;
  if (!window.PublicKeyCredential || !window.isSecureContext) return "This browser offers no passkeys here.";
  return "";
}

function credentialJSON(cred) {
  const r = cred.response;
  const response = { clientDataJSON: b64url.encode(r.clientDataJSON) };
  if (r.attestationObject) {
    response.attestationObject = b64url.encode(r.attestationObject);
    if (r.getTransports) response.transports = r.getTransports();
  } else {
    response.authenticatorData = b64url.encode(r.authenticatorData);
    response.signature = b64url.encode(r.signature);
    if (r.userHandle) response.userHandle = b64url.encode(r.userHandle);
  }
  return {
    id: cred.id,
    rawId: b64url.encode(cred.rawId),
    type: cred.type,
    response,
    clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
  };
}

function passkeyError(err) {
  if (err.status !== undefined) return err.message;
  if (err.name === "NotAllowedError") return "The passkey prompt was closed.";
  if (err.name === "InvalidStateError") return "This device has a passkey for this user already.";
  return `The passkey did not work: ${err.message}`;
}

// ---- Login ---------------------------------------------------------------

async function loginPage() {
  const form = $("#login-form");
  const message = $("#login-message");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    say(message, "");
    const data = new FormData(form);
    try {
      await api("POST", "/api/session", { username: data.get("username"), password: data.get("password") });
      location.assign("/");
    } catch (err) {
      say(message, err.message);
      form.elements.password.value = "";
    }
  });

  const info = await api("GET", "/api/login").catch(() => null);
  if (!info) return;
  $("#no-user").hidden = info.has_users;
  const obstacle = passkeyObstacle(info.passkey_origin);
  const button = $("#passkey-login");
  button.hidden = Boolean(obstacle);
  // Without WEB_PUBLIC_URL nobody has a passkey: nothing to explain on the login page.
  say($("#passkey-note"), info.passkey_origin ? obstacle : "", false);
  button.addEventListener("click", async () => {
    say(message, "");
    try {
      const start = await api("POST", "/api/session/passkey/options");
      const options = start.options;
      const cred = await navigator.credentials.get({
        publicKey: { ...options, challenge: b64url.decode(options.challenge), allowCredentials: credentialList(options.allowCredentials) },
      });
      await api("POST", "/api/session/passkey", { ticket: start.ticket, credential: credentialJSON(cred) });
      location.assign("/");
    } catch (err) {
      say(message, passkeyError(err));
    }
  });
}

// ---- Status --------------------------------------------------------------

const COUNTS = [
  ["waiting", "Waiting"],
  ["processing", "Processing"],
  ["failed", "Failed"],
  ["duplicates", "Duplicates"],
];

function renderInput(profile) {
  const block = element("article", "input");
  const head = element("div", "input-head");
  head.append(element("h3", "", profile.name));
  if (profile.paused) head.append(element("span", "state", "Paused"));
  const stats = element("dl", "stats");
  for (const [key, label] of COUNTS) {
    const cell = element("div", "stat");
    cell.append(element("dt", "", label), element("dd", "", String(profile[key])));
    stats.append(cell);
  }
  block.append(head, stats);
  return block;
}

function renderError(error) {
  const item = element("li");
  item.append(element("p", "file", error.file));
  item.append(element("p", "meta", `${error.profile} · ${when(error.time)}`));
  item.append(element("p", "what", error.message));
  return item;
}

// Usage arrives with a later version; until then the server sends null and
// the block stays hidden.
// One row per provider, model and mode (direct or batch), today and this
// month side by side; tokens, or pages for OCR billed per page.
const USAGE_KINDS = [
  ["input", "In"],
  ["output", "Out"],
  ["cache_read", "Cache read"],
  ["cache_write", "Cache write"],
  ["pages", "Pages"],
];

function usageRows(usage) {
  const rows = new Map();
  for (const period of ["today", "month"]) {
    for (const [provider, models] of Object.entries(usage[period] || {})) {
      for (const [model, modes] of Object.entries(models)) {
        for (const [mode, counts] of Object.entries(modes)) {
          const key = `${provider}\u0000${model}\u0000${mode}`;
          if (!rows.has(key)) rows.set(key, { provider, model, mode });
          rows.get(key)[period] = counts;
        }
      }
    }
  }
  return [...rows.values()];
}

function renderUsage(usage) {
  const body = $("#usage-body");
  const rows = usageRows(usage);
  if (!rows.length) {
    body.replaceChildren(element("p", "hint", "No requests to a provider this month."));
    return;
  }
  const table = element("table", "usage");
  const head = element("tr");
  head.append(element("th", "", "Provider · model"), element("th", "", "Mode"), element("th", "", "Period"));
  for (const [, label] of USAGE_KINDS) head.append(element("th", "num", label));
  table.append(element("thead"));
  table.tHead.append(head);
  const tbody = element("tbody");
  for (const row of rows) {
    for (const [period, label] of [["today", "Today"], ["month", "Month"]]) {
      const tr = element("tr", period === "today" ? "first" : "");
      tr.append(
        element("td", "", period === "today" ? `${row.provider} · ${row.model}` : ""),
        element("td", "", period === "today" ? row.mode : ""),
        element("td", "", label),
      );
      const counts = row[period] || {};
      for (const [kind] of USAGE_KINDS) tr.append(element("td", "num", (counts[kind] || 0).toLocaleString()));
      tbody.append(tr);
    }
  }
  table.append(tbody);
  const scroll = element("div", "table-scroll");
  scroll.append(table);
  body.replaceChildren(
    scroll,
    element("p", "meta", `Tokens counted by Scanbutler itself since ${usage.month_start}; multiply by your provider's prices for the cost.`),
  );
}

async function refreshStatus() {
  try {
    const data = await api("GET", "/api/status/details");
    say($("#status-message"), "");
    $("#pause").hidden = !data.paused;
    $("#pause-reason").textContent = data.pause_reason || "";
    $("#pause-since").textContent = data.paused_since ? `· since ${when(data.paused_since)}` : "";
    $("#inputs").replaceChildren(...data.profiles.map(renderInput));
    $("#no-inputs").hidden = data.profiles.length > 0;
    $("#errors").replaceChildren(...data.errors.map(renderError));
    $("#no-errors").hidden = data.errors.length > 0;
    $("#usage").hidden = data.usage == null;
    if (data.usage != null) renderUsage(data.usage);
    $("#updated").textContent = `Updated ${when(new Date().toISOString())} · every 10 seconds`;
  } catch (err) {
    say($("#status-message"), `The status could not be loaded: ${err.message}`);
  }
}

function statusPage() {
  refreshStatus();
  setInterval(() => {
    if (!document.hidden) refreshStatus();
  }, 10000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshStatus();
  });
}

// ---- Account -------------------------------------------------------------

function renderAccount(account) {
  $("#account-name").textContent = account.name;
  const obstacle = passkeyObstacle(account.passkey_origin);
  say($("#passkey-unavailable"), obstacle, false);
  $("#passkey-form").hidden = Boolean(obstacle);
  const list = $("#passkeys");
  list.replaceChildren(
    ...account.passkeys.map((key) => {
      const item = element("li");
      const text = element("div");
      text.append(element("p", "name", key.name));
      const used = key.last_used_at ? ` · last used ${when(key.last_used_at)}` : "";
      text.append(element("p", "meta", `Added ${when(key.created_at)}${used}`));
      const remove = element("button", "ghost", "Remove");
      remove.type = "button";
      remove.addEventListener("click", () => {
        remove.hidden = true;
        item.append(removeForm(key, () => (remove.hidden = false)));
      });
      item.append(text, remove);
      return item;
    }),
  );
  $("#no-passkeys").hidden = account.passkeys.length > 0;
  const on = account.password_login;
  $("#password-login-state").textContent = on
    ? account.passkeys.length
      ? "On. With a passkey you may switch it off: then only your passkeys log you in."
      : "On. Add a passkey to be able to switch it off."
    : "Off: only your passkeys log you in. The password still confirms changes on this page.";
  $("#password-login-toggle").textContent = on ? "Switch off" : "Switch on";
  $("#password-login-form").hidden = on && account.passkeys.length === 0;
}

function notify(text, error = false) {
  say($("#account-message"), text, error);
  $("#account-message").scrollIntoView({ block: "nearest" });
}

// Removing a passkey asks for the current password in the row itself.
function removeForm(key, cancelled) {
  const form = element("form", "remove-form");
  form.autocomplete = "off";
  const field = element("label", "field");
  const input = element("input");
  Object.assign(input, { type: "password", name: "password", required: true, maxLength: 1024, autocomplete: "current-password" });
  field.append(element("span", "label", "Current password"), input);
  const confirm = element("button", "btn btn--secondary", "Remove passkey");
  confirm.type = "submit";
  const cancel = element("button", "ghost", "Cancel");
  cancel.type = "button";
  cancel.addEventListener("click", () => {
    form.remove();
    cancelled();
  });
  form.append(field, confirm, cancel);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      renderAccount(await api("DELETE", `/api/account/passkeys/${encodeURIComponent(key.id)}`, { password: input.value }));
      notify(`Passkey "${key.name}" removed.`);
    } catch (err) {
      input.value = "";
      notify(err.message, true);
    }
  });
  setTimeout(() => input.focus());
  return form;
}

async function accountPage() {
  let account = await api("GET", "/api/account");
  renderAccount(account);

  $("#passkey-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.target;
    const data = new FormData(form);
    try {
      const start = await api("POST", "/api/account/passkeys/options", { password: data.get("password") });
      const options = start.options;
      const cred = await navigator.credentials.create({
        publicKey: {
          ...options,
          challenge: b64url.decode(options.challenge),
          user: { ...options.user, id: b64url.decode(options.user.id) },
          excludeCredentials: credentialList(options.excludeCredentials),
        },
      });
      account = await api("POST", "/api/account/passkeys", { ticket: start.ticket, credential: credentialJSON(cred), name: data.get("name") });
      renderAccount(account);
      form.reset();
      notify("Passkey added. Other browsers were logged out.");
    } catch (err) {
      form.elements.password.value = "";
      notify(passkeyError(err), true);
    }
  });

  $("#password-login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.target;
    try {
      account = await api("PUT", "/api/account/password-login", {
        password: new FormData(form).get("password"),
        enabled: !account.password_login,
      });
      renderAccount(account);
      notify(account.password_login ? "Password login is on." : "Password login is off.");
    } catch (err) {
      notify(err.message, true);
    }
    form.reset();
  });

  $("#password-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.target;
    const data = new FormData(form);
    if (data.get("new") !== data.get("repeat")) {
      notify("The two new passwords differ.", true);
      return;
    }
    try {
      await api("POST", "/api/account/password", { current: data.get("current"), new: data.get("new") });
      notify("Password changed. Other browsers were logged out.");
    } catch (err) {
      notify(err.message, true);
    }
    form.reset();
  });

  $("#logout").addEventListener("click", async () => {
    await api("DELETE", "/api/session").catch(() => {});
    location.assign("/login");
  });
}

const pages = { login: loginPage, status: statusPage, account: accountPage };
const start = pages[document.body.dataset.page];
if (start) start();
