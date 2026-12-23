"use strict";

// The page for mail accounts and cloud folders; loaded after app.js, whose
// helpers it uses. The list is drawn from the light status, the editor from
// the whole account. Secrets never come from the server, only whether one is stored.

(() => {
  const POLL_MS = 5000;
  const SIGNIN_POLL_MS = 3000;
  const SKIP = "skip";
  const message = $("#sources-message");
  const form = $("#source-form");
  const password = $("#source-password");
  let page = null; // GET /api/sources
  // The account being edited: {account, kind, setup, inputs}; null while the list shows.
  let editing = null;
  let lostTouch = false; // the last refresh of the list failed

  const kindOf = (id) => page.kinds.find(({ kind }) => kind === id);
  const targetLabel = (id) => (id === SKIP ? "Skip" : (page.targets.find((target) => target.id === id) || { label: id }).label);
  const plural = (n, one, many = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : many}`;
  const button = (className, text) => Object.assign(element("button", className, text), { type: "button" });
  const option = (value, text) => Object.assign(element("option", "", text), { value });
  const accountPath = (id, more = "") => `/api/sources/${encodeURIComponent(id)}${more}`;

  function tell(text, error = false) {
    say(message, text, error);
    if (text) message.scrollIntoView({ block: "nearest" });
  }

  // A button's work: no second click meanwhile, and nothing is shown any more
  // once another account is open.
  async function work(control, busyText, messageNode, task) {
    const mine = editing;
    const label = control.textContent;
    control.disabled = true;
    control.textContent = busyText;
    say(messageNode, "");
    try {
      await task(() => editing === mine);
    } catch (err) {
      if (editing === mine) say(messageNode, err.message);
      if (/current password is wrong/i.test(err.message)) {
        for (const input of [password, $("#signin-password"), $("#delete-password")]) input.value = "";
      }
    }
    control.disabled = false;
    if (control.textContent === busyText) control.textContent = label;
  }

  // ---- The list ----

  const rows = new Map(); // account id: {node, shown}

  function noteList(row) {
    const details = element("details", "source-notes");
    const summary = element("summary");
    summary.append(element("span", "label", row.notes.length < row.skipped ? `The last ${row.notes.length} notes` : plural(row.notes.length, "note")));
    const list = element("ul");
    for (const note of row.notes) {
      const item = element("li");
      item.append(element("span", "file", note.name || "Unnamed"), element("span", "meta", `${when(note.at)} · ${note.note}`));
      list.append(item);
    }
    details.append(summary, list);
    return details;
  }

  function accountRow(row) {
    const item = element("li");
    item.append(sourceHead(row));
    const kind = kindOf(row.kind);
    const facts = [kind ? kind.label : row.kind, row.last_fetch ? `Last fetch ${when(row.last_fetch)}` : "No fetch yet"];
    if (row.next_fetch) facts.push(`Next ${when(row.next_fetch)}`);
    item.append(element("p", "meta", facts.join(" · ")));
    // What a rule or the exclude list skips isn't counted: only what should have come and didn't.
    const missed = row.skipped ? ` · ${row.skipped.toLocaleString()} left out with a note` : "";
    item.append(element("p", "meta", `${plural(row.fetched, "document")} fetched${missed}`));
    if (row.error) item.append(element("p", "what", row.error));
    if (row.state === "paused") {
      item.append(element("p", "hint", "Paused, so that repeated tries don't lock the account. Correct the login under Edit, or resume to try it again as it is."));
    }
    if (row.notes.length) item.append(noteList(row));

    const actions = element("div", "source-actions");
    const act = (text, what, run) => {
      const control = button("ghost", text);
      control.dataset.action = what;
      control.setAttribute("aria-label", `${text}: ${row.name}`);
      control.addEventListener("click", () => run(control));
      actions.append(control);
    };
    const post = (what, done) => (control) =>
      work(control, control.textContent, message, async () => {
        showStatus(await api("POST", accountPath(row.id, `/${what}`)));
        tell(done);
        // By then the account's own state says how it goes.
        setTimeout(() => {
          if (message.textContent === done) say(message, "");
          refresh();
        }, 2000);
      });
    if (row.state === "paused") act("Resume", "resume", post("resume", `${row.name} is tried again.`));
    else if (row.state !== "off" && row.state !== "fetching") act("Fetch now", "fetch", post("fetch", `Fetching from ${row.name}.`));
    act("Edit", "edit", () => open(row.id));
    item.append(actions);
    return item;
  }

  // Only what changed is drawn again: the keyboard focus and opened notes stay.
  function showStatus({ status, error }) {
    const list = $("#source-list");
    const gone = new Set(rows.keys());
    status.forEach((row, at) => {
      gone.delete(row.id);
      const shown = JSON.stringify(row);
      const old = rows.get(row.id);
      let node = old && old.node;
      if (!old || old.shown !== shown) {
        node = accountRow(row);
        if (old) {
          const focused = old.node.contains(document.activeElement) ? document.activeElement : null;
          const notes = node.querySelector("details");
          const oldNotes = old.node.querySelector("details");
          if (notes && oldNotes) notes.open = oldNotes.open;
          old.node.replaceWith(node);
          if (focused) {
            const again = focused.tagName === "SUMMARY" ? node.querySelector("summary") : node.querySelector(`[data-action="${focused.dataset.action}"]`);
            (again || node.querySelector("[data-action]")).focus();
          }
        }
        rows.set(row.id, { node, shown });
      }
      if (list.children[at] !== node) list.insertBefore(node, list.children[at] || null);
    });
    for (const id of gone) {
      rows.get(id).node.remove();
      rows.delete(id);
    }
    list.hidden = !status.length;
    $("#no-sources").hidden = status.length > 0;
    // A broken file: the accounts go on as last read, and nothing can be saved.
    if (error) say(message, `${error}. Until then nothing can be changed here.`);
    else if (/^accounts\.json/.test(message.textContent)) say(message, "");
  }

  async function refresh() {
    if (document.hidden || editing) return;
    try {
      const status = await api("GET", "/api/sources/status");
      if (lostTouch) say(message, "");
      lostTouch = false;
      showStatus(status);
    } catch (err) {
      lostTouch = true;
      say(message, `The accounts could not be loaded: ${err.message}`);
    }
  }

  // ---- The fields of a kind ----

  function kindField(field) {
    const { account } = editing;
    const stored = field.secret && Boolean(account && account.secrets[field.name]);
    const row = element("div", "field");
    const id = `source-field-${field.name}`;
    let input;
    if (field.choices.length) {
      input = element("select");
      input.append(...field.choices.map((choice) => option(choice.value, choice.label)));
    } else if (field.multiline) {
      input = Object.assign(element("textarea"), { rows: 5, spellcheck: false });
    } else {
      input = Object.assign(element("input"), { type: field.secret ? "password" : "text", spellcheck: false, autocomplete: field.secret ? "new-password" : "off" });
      input.setAttribute("autocapitalize", "none");
    }
    input.id = id;
    if (field.secret) input.placeholder = stored ? "Stored. Leave empty to keep it" : "";
    else input.value = (account && account.settings[field.name]) || field.default;
    const label = element("label", "label", field.required ? field.label : `${field.label} (optional)`);
    label.htmlFor = id;
    row.append(label, input);
    if (field.hint) {
      const hint = element("p", "hint", field.hint);
      hint.id = `${id}-hint`;
      input.setAttribute("aria-describedby", hint.id);
      row.append(hint);
    }
    editing.inputs.push({ field, input, stored, initial: input.value });
    if (field.required || !field.multiline) return row;
    // Rarely needed and tall, such as an own CA certificate.
    row.classList.add("is-wide");
    const details = element("details", "is-wide");
    details.open = Boolean(input.value);
    const summary = element("summary");
    summary.append(element("span", "label", label.textContent));
    label.className = "visually-hidden";
    details.append(summary, row);
    return details;
  }

  // Stored secrets go to the stored address only: with another one they have to be entered again.
  function checkAddress() {
    const { account, kind, inputs } = editing;
    const moved = account && inputs.find(({ field, input, initial }) => field.address && !field.secret && input.value.trim() !== initial.trim());
    let text = "";
    for (const entry of inputs) {
      if (!entry.stored) continue;
      entry.input.placeholder = moved ? "Enter it again" : "Stored. Leave empty to keep it";
      if (moved) text = `${moved.field.label} has changed. Enter ${entry.field.label} again: the stored one is not sent to another address.`;
    }
    if (moved && kind.sign_in) text = `${moved.field.label} has changed. Save, then sign in again.`;
    if ($("#source-moved").textContent !== text) say($("#source-moved"), text, false);
  }

  function drawKind() {
    const { account, kind } = editing;
    editing.inputs = [];
    $("#source-fields").replaceChildren(...kind.fields.map(kindField));
    // Before the first sign-in there is nothing to pick from and no preview.
    const first = !account && kind.sign_in;
    for (const node of form.querySelectorAll("[data-step]")) node.hidden = first;
    $("#source-folder-block").hidden = first || kind.kind === "pop"; // POP has one folder only
    $("#source-whole").hidden = !kind.mail;
    $("#source-folder-hint").textContent = kind.mail
      ? "With no folder picked, only the inbox is read."
      : "With no folder picked, only the files at the top are read. Files in subfolders are not included: pick those folders too.";
    $("#source-finish").textContent = first ? "Save and sign in" : "Check and save";
    $("#source-save").textContent = first ? "Save and sign in" : "Save";
    $("#source-password-hint").textContent = first
      ? "The account is saved switched off. After the sign-in you pick the folders and switch it on."
      : account
        ? "Saving needs your password. So does the preview, because it shows senders and subjects or file names."
        : "Saving needs your password. Test and preview work without it.";
    say($("#source-test-message"), "");
    $("#preview").hidden = true;
    checkAddress();
  }

  // ---- Folders ----

  // Picked folders stay in the list even when the server doesn't name them.
  function drawFolders(names, picked) {
    const list = $("#source-folders");
    list.replaceChildren(
      ...[...new Set([...picked, ...names])].map((name) => {
        const label = element("label");
        const box = Object.assign(element("input"), { type: "checkbox", checked: picked.includes(name), value: name });
        label.append(box, element("span", "", name));
        return label;
      }),
    );
    list.hidden = !list.children.length;
  }

  const folderBoxes = () => [...$("#source-folders").querySelectorAll("input")];
  const pickedFolders = () => folderBoxes().filter((box) => box.checked).map((box) => box.value);

  function addFolder() {
    const input = $("#source-folder");
    const name = input.value.trim();
    if (!name) return input.focus();
    drawFolders(folderBoxes().map((box) => box.value), [...pickedFolders(), name]);
    input.value = "";
    input.focus();
  }

  async function test(control) {
    await work(control, control.id === "source-load" ? "Loading" : "Testing", $("#source-test-message"), async (current) => {
      const { folders } = await api("POST", "/api/sources/test", { account: connection() });
      if (!current()) return;
      drawFolders(folders, pickedFolders());
      const found = editing.kind.kind === "pop" ? "" : ` ${plural(folders.length, "folder")} found.`;
      say($("#source-test-message"), `The connection works.${found}`, false);
    });
    if ($("#source-test-message").classList.contains("is-error")) $("#source-test-message").scrollIntoView({ block: "nearest" });
  }

  // ---- Rules ----

  const CONDITIONS = [["folder", "Folder"], ["sender", "Sender"], ["subject", "Subject"], ["filename", "File name"]];

  function targetSelect(value) {
    const select = element("select");
    const shown = page.targets.filter(({ id, active }) => active || id === value);
    select.append(...shown.map(({ id, label, active }) => option(id, active ? label : `${label} (switched off)`)), option(SKIP, "Skip"));
    select.value = value;
    return select;
  }

  function addRule(rule) {
    const tr = element("tr");
    tr.append(element("td", "rule-number"));
    for (const [name, label] of CONDITIONS) {
      const cell = element("td");
      cell.dataset.label = label;
      cell.append(Object.assign(element("input"), { type: "text", name, value: rule[name] || "", maxLength: 200, spellcheck: false, placeholder: "any" }));
      tr.append(cell);
    }
    const target = element("td");
    target.dataset.label = "Send to";
    const select = Object.assign(targetSelect(rule.target), { name: "target" });
    select.addEventListener("change", checkTargets);
    target.append(select);
    const actions = element("td", "rule-actions");
    const act = (text, run) => {
      const control = button("ghost", text);
      control.addEventListener("click", run);
      actions.append(control);
      return control;
    };
    const up = act("Up", () => {
      tr.previousElementSibling.before(tr);
      numberRules();
      (up.disabled ? down : up).focus();
    });
    const down = act("Down", () => {
      tr.nextElementSibling.after(tr);
      numberRules();
      (down.disabled ? up : down).focus();
    });
    act("Remove", () => {
      const next = tr.nextElementSibling || tr.previousElementSibling;
      tr.remove();
      numberRules();
      (next ? next.querySelector(".rule-actions button:last-child") : $("#rule-add")).focus();
    });
    tr.append(target, actions);
    $("#rule-rows").append(tr);
    numberRules();
    return tr;
  }

  const ruleRows = () => [...$("#rule-rows").children];

  function numberRules() {
    const all = ruleRows();
    all.forEach((tr, at) => {
      const number = `Rule ${at + 1}`;
      tr.querySelector(".rule-number").textContent = at + 1;
      for (const control of tr.querySelectorAll("input, select")) {
        control.setAttribute("aria-label", `${number}, ${control.closest("td").dataset.label}`);
      }
      const [up, down, remove] = tr.querySelectorAll("button");
      up.disabled = at === 0;
      down.disabled = at === all.length - 1;
      up.setAttribute("aria-label", `Move rule ${at + 1} up`);
      down.setAttribute("aria-label", `Move rule ${at + 1} down`);
      remove.setAttribute("aria-label", `Remove rule ${at + 1}`);
    });
    $("#rules").hidden = !all.length;
    checkTargets();
  }

  const readRule = (tr) => Object.fromEntries([...tr.querySelectorAll("input, select")].map((control) => [control.name, control.value]));

  function checkTargets() {
    const all = [$("#source-default").value, ...ruleRows().map((tr) => readRule(tr).target)];
    $("#source-nothing").hidden = all.some((target) => target !== SKIP);
  }

  const excluded = () => $("#source-exclude").value.split("\n").filter((line) => line.trim());

  function showExcluded(names) {
    $("#source-exclude").value = names.join("\n");
    countExcluded();
  }

  function countExcluded() {
    $("#exclude-count").textContent = `· ${excluded().length}`;
  }

  // ---- What is sent ----

  function connection() {
    const account = { kind: editing.kind.kind, settings: {}, secrets: {} };
    if (editing.account) account.id = editing.account.id;
    for (const { field, input } of editing.inputs) {
      if (!field.secret) account.settings[field.name] = input.value;
      else if (input.value) account.secrets[field.name] = input.value;
    }
    return account;
  }

  function entered() {
    const account = { ...connection(), name: $("#source-name").value };
    if (!editing.account && editing.kind.sign_in) return { ...account, enabled: false };
    const since = $("#source-since").value;
    // An untouched date is left out: the field shows no seconds.
    if (since && since !== (editing.account ? editing.account.since_local : "")) account.since = since;
    return {
      ...account,
      enabled: $("#source-enabled").checked,
      folders: pickedFolders(),
      interval_minutes: Number($("#source-interval").value),
      limit: Number($("#source-limit").value),
      whole_mail: editing.kind.mail && Boolean(form.elements.whole.value),
      default_target: $("#source-default").value,
      rules: ruleRows().map(readRule),
      exclude: excluded(),
    };
  }

  // ---- Preview ----

  async function preview(control) {
    if (editing.account && !password.value) {
      say($("#source-form-message"), "Enter your current password first.");
      return password.focus();
    }
    $("#preview").hidden = true;
    await work(control, "Loading", $("#source-form-message"), async (current) => {
      const { rows: found } = await api("POST", "/api/sources/preview", { account: entered(), password: password.value });
      if (!current()) return;
      showPreview(found);
      $("#preview").focus();
    });
  }

  function showPreview(found) {
    const { mail } = editing.kind;
    const columns = mail ? ["Date", "Sender", "Subject", "File", "Goes to", "Why"] : ["Date", "Folder", "File", "Goes to", "Why"];
    $("#preview-head").replaceChildren(...columns.map((label) => Object.assign(element("th", "", label), { scope: "col" })));
    $("#preview-rows").replaceChildren(
      ...found.map((row) => {
        // The date and what was fetched before outweigh the rules.
        const without = row.already_fetched ? "already fetched" : row.before_start ? "before the start date" : "";
        const goes = without && row.target !== SKIP ? "Not fetched" : targetLabel(row.target);
        const values = {
          Date: when(row.date), Sender: row.sender, Subject: row.subject, Folder: row.folder, File: row.file, "Goes to": goes,
          Why: without && row.target !== SKIP ? `${without} (${targetLabel(row.target)}, ${row.reason})` : row.reason,
        };
        const tr = element("tr", without || row.target === SKIP ? "is-left" : "");
        for (const label of columns) {
          const cell = element("td", "", values[label] || "");
          cell.dataset.label = label;
          tr.append(cell);
        }
        return tr;
      }),
    );
    $("#preview-table").hidden = !found.length;
    const fetched = found.filter((row) => row.target !== SKIP && !row.already_fetched && !row.before_start).length;
    const early = found.filter((row) => row.target !== SKIP && !row.already_fetched && row.before_start).length;
    $("#preview-hint").textContent = found.length
      ? `The newest ${plural(found.length, "PDF")} of at least the last 30 days. ${fetched} of them would be fetched.` +
        (early ? ` ${early} ${early === 1 ? "is" : "are"} older than the start date: choose an earlier one to fetch ${early === 1 ? "it" : "them"} too.` : "") +
        " Nothing has been fetched by this preview."
      : "No PDFs found in the last 30 days.";
    $("#preview").hidden = false;
  }

  // ---- Sign-in with a code ----

  let signinTimer = 0;

  function drawSignin(answer) {
    const signedIn = Boolean(editing.account.secrets.refresh_token);
    const waiting = answer.state === "waiting";
    const text = answer.message
      || (waiting ? "Waiting for you to sign in." : signedIn ? "Signed in. You only need this again when the access has expired or was revoked." : "Not signed in yet.");
    if ($("#signin-state").textContent !== text) $("#signin-state").textContent = text;
    $("#signin-state").classList.toggle("is-strong", waiting || Boolean(answer.message));
    $("#signin-code").hidden = !waiting;
    $("#signin-start").hidden = waiting;
    $("#signin-button").textContent = signedIn ? "Sign in again" : "Sign in with Microsoft";
    clearTimeout(signinTimer);
    if (!waiting) return;
    const link = $("#signin-link");
    if (answer.link.startsWith("https://")) link.href = answer.link;
    link.textContent = answer.link;
    $("#signin-digits").textContent = answer.user_code;
    $("#signin-until").textContent = `Valid until ${when(answer.expires_at)}. This page goes on by itself once you have signed in.`;
    signinTimer = setTimeout(pollSignin, SIGNIN_POLL_MS);
  }

  async function pollSignin() {
    const mine = editing;
    let answer;
    try {
      answer = await api("GET", accountPath(mine.account.id, "/login"));
    } catch (err) {
      if (editing !== mine) return;
      say($("#source-form-message"), err.message);
      if (err.status !== 404) signinTimer = setTimeout(pollSignin, SIGNIN_POLL_MS * 3);
      return;
    }
    if (editing !== mine) return;
    if (answer.state === "signed_in") {
      mine.account.secrets.refresh_token = true;
      drawSignin({ state: "none" });
      test($("#source-load"));
      return;
    }
    drawSignin(answer);
  }

  async function startSignin(secret) {
    const mine = editing;
    try {
      const answer = await api("POST", accountPath(mine.account.id, "/login"), { password: secret });
      if (editing === mine) drawSignin(answer);
    } catch (err) {
      if (editing === mine) drawSignin({ state: "failed", message: err.message });
    }
  }

  // ---- The editor ----

  // `setup`: the account was just saved for its sign-in and still has to be set up.
  function edit(account, setup = false) {
    clearTimeout(signinTimer);
    const kind = kindOf(account ? account.kind : page.kinds[0].kind);
    if (!kind) return tell("This kind of account is not available in this installation.", true);
    editing = { account, kind, inputs: [] };
    tell("");
    form.reset();
    for (const input of [password, $("#signin-password"), $("#delete-password")]) input.value = "";
    for (const node of [$("#source-form-message"), $("#delete-message")]) say(node, "");
    $("#source-title").textContent = account ? account.name : "New account";
    $("#source-kind-field").hidden = Boolean(account);
    if (!account) $("#source-kind").value = kind.kind;
    $("#source-name").value = account ? account.name : "";
    $("#source-since").value = account ? account.since_local : "";
    $("#source-since-hint").textContent =
      `Nothing older is fetched. ${account ? "" : "Empty: from now on. "}Time zone: ${page.time_zone}.` +
      (account ? " An earlier date also looks at skipped mails and files again." : "") +
      (kind.mail && kind.kind !== "pop" ? " Mails you move into a picked folder later count too. With an early date, avoid folders with tens of thousands of mails: every fetch lists them all." : "");
    $("#source-interval").value = account ? account.interval_minutes : 10;
    $("#source-limit").value = account ? account.limit : 50;
    form.elements.whole.value = account && account.whole_mail ? "1" : "";
    $("#source-enabled").checked = account ? account.enabled || setup : true;
    const fallback = $("#source-default");
    fallback.replaceChildren(...targetSelect(account ? account.default_target : SKIP).children);
    fallback.value = account ? account.default_target : SKIP;
    $("#rule-rows").replaceChildren();
    for (const rule of account ? account.rules : []) addRule(rule);
    numberRules();
    showExcluded(account ? account.exclude : page.default_exclude);
    drawFolders([], account ? account.folders : []);
    drawKind();
    $("#signin").hidden = !(account && kind.sign_in);
    if (account && kind.sign_in) {
      drawSignin({ state: "none" });
      pollSignin(); // one may be going on
    }
    $("#source-delete").hidden = !account;
    closeDelete();
    $("#source-accounts").hidden = true;
    $("#source-editor").hidden = false;
    $("#source-title").focus();
    $("#source-title").scrollIntoView({ block: "start" });
  }

  async function open(id) {
    try {
      page = await api("GET", "/api/sources");
      const account = page.accounts.find((one) => one.id === id);
      if (account) edit(account);
      else showList("This account doesn't exist any more.", true);
    } catch (err) {
      tell(err.message, true);
    }
  }

  function showList(text = "", error = false) {
    clearTimeout(signinTimer);
    editing = null;
    password.value = "";
    form.reset();
    $("#source-fields").replaceChildren(); // typed secrets don't stay in the page
    $("#source-editor").hidden = true;
    $("#source-accounts").hidden = false;
    tell(text, error);
    window.scrollTo({ top: 0 });
    if (text) message.focus({ preventScroll: true });
    else $("#source-new").focus({ preventScroll: true });
    refresh();
  }

  async function save() {
    const note = $("#source-form-message");
    if (!password.value) {
      say(note, "Enter your current password to save.");
      return password.focus();
    }
    await work($("#source-save"), "Saving", note, async () => {
      const { account: old, kind } = editing;
      const secret = password.value;
      const { account } = await api(old ? "PUT" : "POST", old ? accountPath(old.id) : "/api/sources", { password: secret, account: entered() });
      if (kind.sign_in && !account.secrets.refresh_token) {
        edit(account, !old);
        startSignin(secret);
        return;
      }
      showList(account.enabled ? `${account.name} is saved. The first fetch starts now.` : `${account.name} is saved and switched off.`);
      if (old && account.enabled) say(message, `${account.name} is saved.`, false);
    });
  }

  function closeDelete() {
    $("#delete-confirm").hidden = true;
    $("#delete-open").hidden = false;
    $("#delete-password").value = "";
    say($("#delete-message"), "");
  }

  function start() {
    const group = (label, mail) => {
      const node = Object.assign(element("optgroup"), { label });
      node.append(...page.kinds.filter((kind) => kind.mail === mail).map(({ kind, label: text }) => option(kind, text)));
      return node;
    };
    $("#source-kind").append(...[group("Mail accounts", true), group("Cloud folders", false)].filter((node) => node.children.length));
    if (!page.targets.some(({ active }) => active)) {
      tell("No input takes single documents: switch on the scanner or a Paperless input in the settings first.");
    }
    $("#source-new").disabled = !page.kinds.length;

    $("#source-new").addEventListener("click", () => edit(null));
    $("#source-kind").addEventListener("change", (event) => {
      editing.kind = kindOf(event.target.value);
      drawFolders([], []);
      drawKind();
    });
    $("#source-fields").addEventListener("input", checkAddress);
    $("#source-test").addEventListener("click", (event) => test(event.target));
    $("#source-load").addEventListener("click", (event) => test(event.target));
    $("#source-folder-add").addEventListener("click", addFolder);
    $("#rule-add").addEventListener("click", () => {
      const active = page.targets.find((target) => target.active);
      addRule({ target: active ? active.id : SKIP }).querySelector("input").focus();
    });
    $("#source-default").addEventListener("change", checkTargets);
    $("#source-exclude").addEventListener("input", countExcluded);
    $("#exclude-reset").addEventListener("click", () => showExcluded(page.default_exclude));
    $("#source-preview").addEventListener("click", (event) => preview(event.target));
    $("#source-cancel").addEventListener("click", () => showList());
    // Enter saves in the password field only: elsewhere in a long form it would be an accident.
    form.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.target.tagName !== "INPUT" || event.target === password) return;
      event.preventDefault();
      if (event.target.id === "source-folder") addFolder();
    });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      save();
    });
    $("#signin").addEventListener("submit", (event) => {
      event.preventDefault();
      const input = $("#signin-password");
      const secret = input.value;
      if (!secret) {
        drawSignin({ state: "failed", message: "Enter your current password first." });
        return input.focus();
      }
      input.value = "";
      $("#signin-button").disabled = true;
      startSignin(secret).finally(() => ($("#signin-button").disabled = false));
    });
    $("#delete-open").addEventListener("click", () => {
      $("#delete-open").hidden = true;
      $("#delete-confirm").hidden = false;
      $("#delete-password").focus();
    });
    $("#delete-cancel").addEventListener("click", () => {
      closeDelete();
      $("#delete-open").focus();
    });
    $("#source-delete").addEventListener("submit", (event) => {
      event.preventDefault();
      if ($("#delete-confirm").hidden) return;
      work($("#delete-button"), "Deleting", $("#delete-message"), async () => {
        const { account } = editing;
        await api("DELETE", accountPath(account.id), { password: $("#delete-password").value });
        showList(`${account.name} is deleted.`);
      });
    });

    $("#source-accounts").hidden = false;
    showStatus(page);
    setInterval(refresh, POLL_MS);
    document.addEventListener("visibilitychange", refresh);
  }

  (async () => {
    try {
      page = await api("GET", "/api/sources");
    } catch (err) {
      return say(message, `The page could not be loaded: ${err.message}`);
    }
    if (!page.available) return say(message, "Fetching isn't running here: this web interface was started without the part of Documentbutler that watches the inboxes.", false);
    return start();
  })();
})();
