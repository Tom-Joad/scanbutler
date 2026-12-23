"use strict";

// Documentbutler's web interface: the login, status, log, settings and account pages. Text from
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
  const detail = data && data.detail;
  if (response.status === 429 && (response.headers.has("Retry-After") || typeof detail !== "string")) {
    const wait = Number(response.headers.get("Retry-After") || 0);
    const minutes = Math.ceil(wait / 60);
    return wait > 60 ? `Too many attempts. Try again in ${minutes} minutes.` : "Too many attempts. Try again in a moment.";
  }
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

// Times as bare local dates and times: 2026-12-12 14:05 (with seconds: 14:05:09).
function when(iso, seconds = false) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = (n) => String(n).padStart(2, "0");
  const time = `${pad(d.getHours())}:${pad(d.getMinutes())}${seconds ? `:${pad(d.getSeconds())}` : ""}`;
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${time}`;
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
    return "Passkeys need WEB_PUBLIC_URL: the https address of Documentbutler behind a reverse proxy, such as https://documentbutler.example.com.";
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

// A figure with its label in a stat band.
function stat(label, value) {
  const cell = element("div", "stat");
  cell.append(element("dt", "", label), element("dd", "", typeof value === "number" ? value.toLocaleString() : String(value)));
  return cell;
}

function renderInput(profile) {
  const block = element("article", "input");
  const head = element("div", "input-head");
  head.append(element("h3", "", profile.name));
  if (profile.paused) head.append(element("span", "state", "Paused"));
  const stats = element("dl", "stats");
  stats.append(...COUNTS.map(([key, label]) => stat(label, profile[key])));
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
    element("p", "meta", `Tokens counted by Documentbutler itself since ${usage.month_start}; multiply by your provider's prices for the cost.`),
  );
}

// The admin's mail accounts and cloud folders; the server sends them to nobody else.
const SOURCE_STATES = { ok: "OK", paused: "Paused", error: "Error", off: "Off", waiting: "Not fetched yet", fetching: "Fetching" };

function sourceHead(row) {
  const head = element("div", "input-head");
  head.append(element("h3", "", row.name), element("span", `state is-${row.state}`, SOURCE_STATES[row.state] || row.state));
  return head;
}

function renderSource(row) {
  const item = element("li");
  item.append(sourceHead(row), element("p", "meta", row.last_fetch ? `Last fetch ${when(row.last_fetch)}` : "No fetch yet"));
  if (row.error) item.append(element("p", "what", row.error));
  return item;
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
    const sources = data.sources || [];
    $("#sources").hidden = !sources.length;
    $("#sources-body").replaceChildren(...sources.map(renderSource));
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

// ---- Settings ------------------------------------------------------------

// One card per section; Edit opens its fields, Save shows what changes and
// asks for the password, then the server checks, saves and restarts.
// Secrets never come back from the server: it says only whether one is set.

const TRUTHY = ["1", "true", "yes", "on"];
const RESTART_WAIT_MS = 180000;

function settingsMessage(text, error = false) {
  say($("#settings-message"), text, error);
  if (text) $("#settings-message").scrollIntoView({ block: "nearest" });
}

// What the container set, for a locked field.
function sourceNote(field) {
  if (field.locked_by !== field.name) {
    return `Locked: the container variable ${field.locked_by} would be sent to this address.`;
  }
  return `Set by the container variable ${field.name}: ${field.kind === "secret" ? "set" : field.value}`;
}

const defaultText = (field) => (field.default ? `default (${field.default})` : "not set");

// A square switch with its word beside it.
function switchElement(text, checked) {
  const wrap = element("label", "switch");
  const input = element("input");
  Object.assign(input, { type: "checkbox", checked });
  input.setAttribute("role", "switch");
  const state = element("span", "switch-state", text);
  wrap.append(input, element("span", "switch-track"), state);
  return { wrap, input, state };
}

function switchControl(field, row, id) {
  const initial = TRUTHY.includes(String(field.value || field.default).toLowerCase());
  const { wrap, input, state } = switchElement(initial ? "On" : "Off", initial);
  input.id = id;
  input.addEventListener("change", () => (state.textContent = input.checked ? "On" : "Off"));
  row.append(wrap);
  return {
    read: () => (input.checked === initial ? undefined : String(input.checked)),
    describeChange: (value) => `${field.label}: ${value === "true" ? "on" : "off"}`,
  };
}

// Write-only: a new value replaces the stored one, Remove deletes it.
function secretControl(field, row, id) {
  const status = element("p", "secret-state", field.set ? "Set" : "Not set");
  const line = element("div", "secret-line");
  const input = element("input");
  Object.assign(input, {
    type: "password",
    id,
    autocomplete: "new-password",
    maxLength: 2000,
    placeholder: field.set ? "A new one replaces it" : "Enter one to set it",
  });
  line.append(input);
  let removing = false;
  if (field.set) {
    const remove = element("button", "ghost", "Remove");
    remove.type = "button";
    remove.addEventListener("click", () => {
      removing = !removing;
      remove.textContent = removing ? "Keep" : "Remove";
      status.textContent = removing ? "Set · removed when saved" : "Set";
      input.disabled = removing;
      if (removing) input.value = "";
    });
    line.append(remove);
  }
  row.append(status, line);
  return {
    read: () => (removing ? null : input.value.trim() || undefined),
    describeChange: (value) => `${field.label}: ${value === null ? "removed" : field.set ? "replaced" : "set"}`,
  };
}

function valueControl(field, row, id) {
  const initial = field.value;
  let input;
  if (field.kind === "choice") {
    input = element("select");
    const fallback = element("option", "", field.default ? `Default: ${field.default}` : "Not set");
    fallback.value = "";
    input.append(fallback, ...field.choices.map((choice) => Object.assign(element("option", "", choice), { value: choice })));
  } else if (field.kind === "textfile") {
    input = element("textarea");
    input.rows = 14;
    if (field.default) input.placeholder = field.default;
  } else {
    input = element("input");
    Object.assign(input, { type: "text", spellcheck: false, autocomplete: "off" });
    if (field.kind === "number") input.inputMode = "decimal";
    if (field.default) input.placeholder = `Default: ${field.default}`;
  }
  input.id = id;
  input.value = initial;
  row.append(input);
  return {
    read: () => {
      const value = input.value.trim();
      if (value === initial.trim()) return undefined;
      return value === "" ? null : value;
    },
    describeChange: (value) => {
      if (field.kind === "textfile") return `${field.label}: ${value === null ? "back to the built-in one" : "changed"}`;
      return `${field.label}: ${initial || defaultText(field)} → ${value === null ? defaultText(field) : value}`;
    },
  };
}

// Several of a list: a switch each, stored comma-separated in the list's order.
function choicesControl(field, row, id) {
  const stored = field.value || field.default;
  const initial = stored === field.none ? [] : stored.split(",").filter(Boolean);
  const group = element("div", "switches");
  group.id = id;
  const inputs = field.choices.map((choice) => {
    const { wrap, input } = switchElement(choice.replace("_", " "), initial.includes(choice));
    input.value = choice;
    group.append(wrap);
    return input;
  });
  row.append(group);
  const shown = (list) => (list.length ? list.join(", ") : "none");
  return {
    read: () => {
      const picked = inputs.filter((input) => input.checked).map((input) => input.value);
      if (picked.join(",") === initial.join(",")) return undefined;
      return picked.length ? picked.join(",") : field.none || null;
    },
    describeChange: (value) => `${field.label}: ${shown(initial)} → ${shown(value && value !== field.none ? value.split(",") : [])}`,
  };
}

const CONTROLS = { bool: switchControl, secret: secretControl, choices: choicesControl };

// One field: `read()` gives the change to send (undefined: none).
function fieldControl(field) {
  const row = element("div", "setting");
  const head = element("div", "setting-head");
  const id = `field-${field.name}`;
  const label = element("label", "label", field.label);
  label.htmlFor = id;
  head.append(label, element("code", "setting-name", field.file || field.name));
  row.append(head);
  if (field.locked_by) {
    // The container decides: no control, only what it set.
    row.append(element("p", "locked", sourceNote(field)), element("p", "hint", field.help));
    return { field, row, read: () => undefined, describeChange: () => "" };
  }
  const control = (CONTROLS[field.kind] || valueControl)(field, row, id);
  row.append(element("p", "hint", field.help));
  if (field.care) row.append(element("p", "care", field.care));
  return { field, row, ...control };
}

function renderSection(section, state) {
  const card = element("article", "card setting-card");
  card.id = `section-${section.id}`;
  const head = element("div", "setting-card-head");
  const titles = element("div");
  titles.append(element("h2", "", section.title), element("p", "summary", section.summary));
  const lockedCount = section.fields.filter((f) => f.locked_by).length;
  if (lockedCount) titles.append(element("p", "meta", `${lockedCount} set by container variables`));
  const edit = element("button", "btn btn--outline", "Edit");
  edit.type = "button";
  edit.setAttribute("aria-expanded", "false");
  edit.hidden = !state.can_edit;
  head.append(titles, edit);
  card.append(head);

  const form = element("form", "setting-form");
  form.hidden = true;
  form.autocomplete = "off";
  const controls = section.fields.map(fieldControl);
  form.append(...controls.map((c) => c.row));
  const message = element("p", "message");
  message.setAttribute("role", "alert");
  message.hidden = true;

  // The second step: what will change, the password, Save.
  const confirm = element("div", "setting-confirm");
  confirm.hidden = true;
  const list = element("ul", "changes");
  const password = element("input");
  Object.assign(password, { type: "password", autocomplete: "current-password", maxLength: 1024, id: `password-${section.id}` });
  const passwordField = element("label", "field");
  passwordField.append(element("span", "label", "Current password"), password);
  const saveButton = element("button", "btn btn--secondary", "Save and restart");
  saveButton.type = "submit";
  const back = element("button", "ghost", "Back");
  back.type = "button";
  const confirmButtons = element("div", "setting-actions");
  confirmButtons.append(saveButton, back);
  confirm.append(element("p", "label", "Will change"), list, passwordField, confirmButtons);

  const review = element("button", "btn btn--secondary", "Review changes");
  review.type = "button";
  const cancel = element("button", "ghost", "Cancel");
  cancel.type = "button";
  const actions = element("div", "setting-actions");
  actions.append(review, cancel);
  const editable = section.fields.some((f) => !f.locked_by);
  if (!editable) actions.replaceChildren(cancel);
  form.append(message, actions, confirm);
  card.append(form);

  // A save takes the changes of every open card: some only go together
  // (an address and its key in another section, a second key and the provider choice).
  const openControls = () => [...state.open.values()].flat();
  const changes = () => {
    const found = {};
    for (const control of openControls()) {
      const value = control.read();
      if (value !== undefined) found[control.field.name] = value;
    }
    return found;
  };
  // While the changes are reviewed, the fields stay as they are.
  const freeze = (on) => {
    for (const control of controls) {
      control.row.classList.toggle("is-frozen", on);
      control.row.inert = on;
    }
  };
  const close = () => {
    state.open.delete(section.id);
    card.replaceWith(renderSection(section, state));
  };
  edit.addEventListener("click", () => {
    if (!form.hidden) return close();
    state.open.set(section.id, controls);
    form.hidden = false;
    edit.textContent = "Close";
    edit.setAttribute("aria-expanded", "true");
  });
  cancel.addEventListener("click", close);
  review.addEventListener("click", () => {
    const found = changes();
    if (!Object.keys(found).length) {
      say(message, "Nothing changed.", false);
      return;
    }
    say(message, "");
    list.replaceChildren(
      ...openControls().filter((c) => c.field.name in found).map((c) => element("li", "", c.describeChange(found[c.field.name]))),
    );
    const restarts = state.restarts && openControls().some((c) => c.field.name in found && c.field.restart);
    saveButton.textContent = restarts ? "Save and restart" : "Save";
    actions.hidden = true;
    confirm.hidden = false;
    freeze(true);
    password.required = true;
    password.focus();
  });
  back.addEventListener("click", () => {
    confirm.hidden = true;
    actions.hidden = false;
    password.required = false;
    password.value = "";
    freeze(false);
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (confirm.hidden) return;
    say(message, "");
    saveButton.disabled = true;
    try {
      const result = await api("PUT", "/api/settings", { password: password.value, changes: changes() });
      password.value = "";
      if (!result.changed.length) {
        say(message, "Nothing changed.", false);
        saveButton.disabled = false;
        return;
      }
      if (result.restart) {
        waitForRestart(state.boot);
      } else {
        settingsMessage(result.needs_restart ? "Saved. The new settings take effect when Documentbutler starts next." : "Saved. It applies to the next document.");
        loadSettings();
      }
    } catch (err) {
      password.value = "";
      saveButton.disabled = false;
      say(message, err.message);
    }
  });
  return card;
}

function renderSettings(state) {
  state.open = new Map();
  if (!state.can_edit) settingsMessage("Only the admin, the first user, changes settings.");
  const nav = $("#settings-nav");
  nav.replaceChildren(
    ...state.sections.map((section) => {
      const link = element("a", "", section.title);
      link.href = `#section-${section.id}`;
      return link;
    }),
  );
  $("#settings-cards").replaceChildren(...state.sections.map((section) => renderSection(section, state)));
}

async function loadSettings() {
  try {
    renderSettings(await api("GET", "/api/settings"));
  } catch (err) {
    settingsMessage(`The settings could not be loaded: ${err.message}`, true);
  }
}

// The old server may still answer for a moment: wait for a new start (another boot id).
function waitForRestart(oldBoot) {
  settingsMessage("");
  $("#restart-notice").hidden = false;
  $("#settings-cards").querySelectorAll("form").forEach((form) => (form.inert = true));
  window.scrollTo({ top: 0 });
  const started = Date.now();
  const poll = async () => {
    try {
      const state = await api("GET", "/api/settings");
      if (state.boot !== oldBoot) {
        $("#restart-notice").hidden = true;
        renderSettings(state);
        settingsMessage("Saved. Documentbutler restarted with the new settings.");
        return;
      }
    } catch (err) {
      if (err.message === "not logged in") return; // api() went to the login page
      // Otherwise not answering while it restarts.
    }
    if (Date.now() - started > RESTART_WAIT_MS) {
      $("#restart-text").textContent =
        "Documentbutler has not answered for three minutes. The container log says why; reload this page once it runs again.";
      return;
    }
    setTimeout(poll, 2000);
  };
  setTimeout(poll, 1500);
}

// ---- Log -----------------------------------------------------------------

const LEVELS = { DEBUG: 10, INFO: 20, WARNING: 30, ERROR: 40, CRITICAL: 50 };
const LOG_KEPT = 2000;

function logEntry(seq, text) {
  let line;
  try {
    line = JSON.parse(text);
  } catch {
    line = null;
  }
  if (line === null || typeof line !== "object" || Array.isArray(line)) line = { event: text };
  const { ts, level, event, ...fields } = line;
  const rest = Object.entries(fields)
    .map(([key, value]) => `${key}=${typeof value === "string" ? value : JSON.stringify(value)}`)
    .join(" ");
  const time = when(ts, true);
  const shown = { seq, time, level: String(level ?? ""), rank: LEVELS[level] || 0, event: String(event ?? ""), rest };
  // Searched as the page shows it.
  shown.text = `${time} ${shown.level} ${shown.event} ${rest}`.toLowerCase();
  return shown;
}

// Where lines were dropped between two loads; shown whatever the filter.
const LOG_GAP = { gap: true, text: "" };

function renderLogEntry(entry) {
  if (entry.gap) return element("li", "log-gap", "Lines are missing here: the page keeps the last 2,000.");
  const item = element("li", entry.rank >= 40 ? "is-error" : entry.rank >= 30 ? "is-warning" : "");
  item.dataset.seq = entry.seq;
  item.append(element("span", "log-time", entry.time), element("span", "log-level", entry.level));
  item.append(element("span", "log-event", entry.event));
  if (entry.rest) item.append(element("span", "log-fields", entry.rest));
  return item;
}

async function downloadLog() {
  try {
    const response = await fetch("/api/log/download", { credentials: "same-origin" });
    if (response.status === 401) {
      location.assign("/login");
      return;
    }
    if (!response.ok) throw new Error(`The server answered ${response.status}.`);
    const name = /filename="([^"]+)"/.exec(response.headers.get("Content-Disposition") || "");
    const link = element("a");
    link.href = URL.createObjectURL(await response.blob());
    link.download = name ? name[1] : "documentbutler.log";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  } catch (err) {
    say($("#log-message"), `The log could not be downloaded: ${err.message}`);
  }
}

function logPage() {
  const list = $("#log-lines");
  const level = $("#log-level");
  const search = $("#log-search");
  const pause = $("#log-pause");
  let entries = [];
  let boot = null;
  let last = 0;
  let paused = false;
  let loading = false;

  const matches = (entry) => {
    const words = search.value.trim().toLowerCase();
    return entry.gap || (entry.rank >= Number(level.value) && (!words || entry.text.includes(words)));
  };
  const count = () => {
    const shown = entries.filter((e) => !e.gap && matches(e)).length;
    const total = entries.filter((e) => !e.gap).length;
    $("#log-empty").hidden = shown > 0;
    $("#log-count").textContent = `${shown} of ${total} lines${paused ? " · paused" : " · every 2 seconds"}`;
  };
  const atBottom = () => window.innerHeight + window.scrollY >= document.body.scrollHeight - 80;
  // The whole list, after a filter change or a restart.
  const draw = () => {
    list.replaceChildren(...entries.filter(matches).map(renderLogEntry));
    count();
  };
  // New lines only, so a selection in the older ones stays.
  const add = (fresh) => {
    const follow = atBottom();
    list.append(...fresh.filter(matches).map(renderLogEntry));
    while (list.children.length > LOG_KEPT + 1) list.firstElementChild.remove();
    count();
    if (follow && !paused) window.scrollTo(0, document.body.scrollHeight);
  };

  const load = async () => {
    if (paused || document.hidden || loading) return;
    loading = true;
    try {
      const data = await api("GET", `/api/log?since=${boot === null ? 0 : last}`);
      say($("#log-message"), "");
      if (boot !== null && data.boot !== boot) {
        // Documentbutler started again, and its numbering with it: the next load starts over.
        boot = null;
        entries = [];
        draw();
        return;
      }
      boot = data.boot;
      const fresh = data.lines.map((l) => logEntry(l.seq, l.line));
      if (data.gap) fresh.unshift(LOG_GAP);
      if (fresh.length) {
        entries = entries.concat(fresh).slice(-LOG_KEPT);
        last = data.last;
        add(fresh);
      } else {
        count();
      }
    } catch (err) {
      say($("#log-message"), `The log could not be loaded: ${err.message}`);
    } finally {
      loading = false;
    }
  };

  let typing;
  level.addEventListener("change", draw);
  search.addEventListener("input", () => {
    clearTimeout(typing);
    typing = setTimeout(draw, 150);
  });
  pause.addEventListener("click", () => {
    paused = !paused;
    pause.textContent = paused ? "Resume" : "Pause";
    pause.setAttribute("aria-pressed", String(paused));
    count();
    if (!paused) load();
  });
  $("#log-download").addEventListener("click", downloadLog);
  load();
  setInterval(load, 2000);
  document.addEventListener("visibilitychange", load);
}

// ---- Fill: documents already in Paperless, as `documentbutler fill` -----------

const FILL_POLL_MS = 5000;
const FILL_COUNTS = [
  ["filled", "Filled"],
  ["unfilled", "Unfilled"],
  ["not written", "Not written"],
  ["not answered", "Not answered"],
];
const SHOWN_FIELDS = [
  ["title", "Title"],
  ["created", "Date"],
  ["correspondent", "Correspondent"],
  ["document_type", "Type"],
  ["tags", "Tags"],
];

function plural(n, word) {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

function shownValue(value) {
  if (value === null || value === undefined || value === "") return "—";
  return Array.isArray(value) ? value.join(", ") || "—" : String(value);
}

function renderPreviewEntry(entry) {
  const item = element("li");
  item.append(element("p", "file", `Document ${entry.document}`));
  if (entry.error) {
    item.append(element("p", "what", entry.error));
    return item;
  }
  if (entry.unfilled) item.append(element("p", "meta", `Left unfilled: ${entry.unfilled}`));
  const table = element("table", "usage");
  const head = element("tr");
  head.append(element("th", "fill-field", ""), element("th", "", "Now"), element("th", "", "After"));
  table.append(head);
  const now = entry.current || {};
  const then = entry.result || {};
  const lines = SHOWN_FIELDS.map(([key, label]) => [label, now[key], then[key]]);
  // The custom fields by their names in Paperless: a run may overwrite them too.
  const customNow = now.custom_fields || {};
  const customThen = then.custom_fields || {};
  for (const name of new Set([...Object.keys(customNow), ...Object.keys(customThen)])) {
    lines.push([name, customNow[name], customThen[name]]);
  }
  for (const [label, was, becomes] of lines) {
    const before = shownValue(was);
    const after = shownValue(becomes);
    const row = element("tr", before === after ? "" : "is-changed");
    row.append(element("td", "fill-field", label), element("td", "", before), element("td", "", after));
    table.append(row);
  }
  const wrap = element("div", "table-scroll");
  wrap.append(table);
  item.append(wrap);
  return item;
}

function fillPage() {
  const message = $("#fill-message");
  const form = $("#fill-form");
  const formMessage = $("#fill-form-message");
  const estimateBox = $("#fill-estimate");
  const previewBox = $("#fill-preview");
  let state = null;
  let estimated = null;
  let changes = 0;
  let timer = null;

  const body = () => {
    const data = new FormData(form);
    const text = (name) => String(data.get(name) || "").trim();
    const limit = text("limit");
    const fields = [...form.querySelectorAll("#fill-fields input:checked")].map((input) => input.value);
    return {
      profile: text("profile"),
      ids: text("ids"),
      tag: text("tag"),
      created_from: text("created_from"),
      created_to: text("created_to"),
      added_from: text("added_from"),
      added_to: text("added_to"),
      all: data.get("all") === "on",
      limit: limit ? Number(limit) : null,
      fields: fields.length === state.fields.length ? null : fields,
      mode: data.get("mode") || null,
      progress_tag: text("progress_tag"),
    };
  };

  const renderRun = () => {
    const run = state.running;
    const last = state.last;
    $("#fill-run").hidden = !run && !last;
    const stats = $("#fill-run-stats");
    const stop = $("#fill-stop");
    stop.hidden = !run;
    const counts = (run || last || {}).counts || {};
    if (run || last) stats.replaceChildren(...FILL_COUNTS.map(([key, label]) => stat(label, counts[key] || 0)));
    if (run) {
      const part = run.chunks ? ` · batch ${Math.max(run.chunk, 1)} of ${run.chunks}` : "";
      const what = run.documents === null ? "Selecting documents" : `${plural(run.documents, "document")}${part}`;
      const waiting = run.batch ? " · waiting for Claude" : "";
      $("#fill-run-text").textContent = `${run.stopping ? "Stopping" : "Running"} since ${when(run.started)} · ${run.profile} · ${what}${waiting}`;
      stop.disabled = run.stopping;
    } else if (last) {
      const end = last.error ? `failed: ${last.error}` : last.stopped ? "stopped" : "done";
      $("#fill-run-text").textContent = `Last run ${end} · ${last.profile} · ${when(last.started)} to ${when(last.finished)}`;
    }
  };

  const renderStopped = () => {
    const profile = state.profiles.find((p) => p.name === $("#fill-profile").value) || state.profiles[0];
    const stopped = !state.running && profile && profile.stopped;
    $("#fill-stopped").hidden = !stopped;
    const elsewhere = Boolean(profile && profile.running_elsewhere);
    $("#fill-elsewhere").hidden = !elsewhere;
    if (stopped) {
      const how = stopped.only_empty ? "only empty fields" : "overwriting";
      $("#fill-stopped-text").textContent = `${profile.name}: a batch of ${plural(stopped.documents, "document")} was sent and not written yet (${how}, progress tag ${stopped.progress_tag}).`;
    }
  };

  const render = () => {
    const on = state.enabled && state.profiles.length > 0;
    $("#fill-off").hidden = on;
    $("#fill-form-section").hidden = !on;
    $("#fill-retag-section").hidden = !on;
    renderRun();
    if (on) renderStopped();
    $("#fill-start").disabled = Boolean(state.running) || !(estimated && estimated.mode);
    poll();
  };

  // Only while a run goes on and the page is seen.
  const poll = () => {
    clearTimeout(timer);
    if (state && state.running && !document.hidden) timer = setTimeout(load, FILL_POLL_MS);
  };

  const load = async () => {
    try {
      state = await api("GET", "/api/fill");
      say(message, "");
      render();
    } catch (err) {
      say(message, err.message);
      poll();
    }
  };

  const setUp = () => {
    const select = $("#fill-profile");
    select.replaceChildren(...state.profiles.map((p) => element("option", "", p.name)));
    $("#fill-profile-field").hidden = state.profiles.length < 2;
    select.addEventListener("change", renderStopped);
    form.elements.progress_tag.value = state.progress_tag;
    $("#fill-retag-form").elements.old.value = state.progress_tag;
    $("#fill-fields").replaceChildren(
      ...state.fields.map((name) => {
        const { wrap, input } = switchElement(name.replace("_", " "), true);
        input.value = name;
        return wrap;
      }),
    );
  };

  // Any change to the selection makes the estimate stale.
  form.addEventListener("input", () => {
    changes += 1;
    estimated = null;
    estimateBox.hidden = true;
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const action = event.submitter ? event.submitter.value : "estimate";
    const buttons = form.querySelectorAll("button");
    buttons.forEach((b) => (b.disabled = true));
    say(formMessage, action === "preview" ? `Asking Claude about up to ${state.sample} documents…` : "Counting the documents…", false);
    try {
      const request = body();
      const asked = changes;
      if (action === "preview") {
        const result = await api("POST", "/api/fill/preview", request);
        $("#fill-preview-hint").textContent = result.results.length
          ? "What the run would write, document by document; nothing is written yet. Changed lines are marked."
          : "No document of the selection is left to fill.";
        $("#fill-preview-list").replaceChildren(...result.results.map(renderPreviewEntry));
        previewBox.hidden = false;
      } else {
        const estimate = await api("POST", "/api/fill/estimate", request);
        if (changes !== asked) {
          // Changed while the documents were counted: "Start" would run another selection than the form shows.
          say(formMessage, "The selection was changed meanwhile: estimate again.");
          return;
        }
        estimated = request;
        $("#fill-start").disabled = Boolean(state.running) || !request.mode;
        $("#fill-start-hint").hidden = Boolean(request.mode);
        const cells = [stat("Documents", estimate.documents), stat("Batches", estimate.batches)];
        cells.push(stat("Tokens in", estimate.input_tokens + estimate.cache_write_tokens + estimate.cache_read_tokens));
        if (estimate.cost_usd !== undefined) cells.push(stat("Cost, about", `$${estimate.cost_usd.toFixed(4)}`));
        $("#fill-estimate-stats").replaceChildren(...cells);
        estimateBox.hidden = estimate.documents === 0;
        if (!estimate.documents) say(formMessage, "No document of the selection is left to fill.", false);
      }
      if (action === "preview" || estimateBox.hidden === false) say(formMessage, "");
    } catch (err) {
      say(formMessage, err.message);
    } finally {
      buttons.forEach((b) => (b.disabled = false));
    }
  });

  $("#fill-start-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const password = event.target.elements.password;
    if (!estimated) return;
    try {
      state = await api("POST", "/api/fill/start", { ...estimated, password: password.value });
      estimateBox.hidden = true;
      estimated = null;
      say(formMessage, "Started. The run goes on when you leave this page.", false);
      render();
    } catch (err) {
      say(formMessage, err.message);
    } finally {
      password.value = "";
    }
  });

  $("#fill-stop").addEventListener("click", async () => {
    try {
      state = await api("POST", "/api/fill/stop");
      render();
    } catch (err) {
      say(message, err.message);
    }
  });

  $("#fill-stopped-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const password = event.target.elements.password;
    const action = event.submitter ? event.submitter.value : "resume";
    try {
      state = await api("POST", `/api/fill/${action}`, { profile: $("#fill-profile").value, password: password.value });
      say(message, "");
      render();
    } catch (err) {
      say(message, err.message);
    } finally {
      password.value = "";
    }
  });

  $("#fill-retag-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const fields = event.target.elements;
    const retagMessage = $("#fill-retag-message");
    try {
      const result = await api("POST", "/api/fill/retag", {
        profile: $("#fill-profile").value,
        old: fields.old.value.trim(),
        new: fields.new.value.trim(),
        password: fields.password.value,
      });
      say(retagMessage, `Swapped on ${plural(result.documents, "document")}.`, false);
    } catch (err) {
      say(retagMessage, err.message);
    } finally {
      fields.password.value = "";
    }
  });

  (async () => {
    await load();
    if (state) setUp();
    if (state) render();
  })();
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state && state.running) load();
  });
}

const pages = { login: loginPage, status: statusPage, account: accountPage, settings: loadSettings, log: logPage, fill: fillPage };
const start = pages[document.body.dataset.page];
if (start) start();
