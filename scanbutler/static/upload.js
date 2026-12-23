"use strict";

// The upload page; loaded after app.js, whose helpers it uses. Files are sent
// one after the other, each as the raw body of its own request.

(() => {
  const REMEMBERED = "scanbutler-upload-target";
  const message = $("#upload-message");
  const target = $("#upload-target");
  const list = $("#upload-list");
  const combine = $("#upload-combine");
  const send = $("#upload-send");
  const zone = $("#dropzone");
  // {file, image, state, node, ...}; state: ready, queued, sending, done,
  // failed (can be tried again) or refused (can't).
  const items = [];
  let maxMb = 0;
  let sending = false;

  const isImage = (file) => file.type.startsWith("image/") || /\.(jpe?g|png|tiff?|webp)$/i.test(file.name);
  const isHeic = (file) => /^image\/hei[cf]/.test(file.type) || /\.hei[cf]$/i.test(file.name);
  const waiting = () => items.filter((item) => item.state === "ready" || item.state === "failed");
  const size = (bytes) => (bytes < 1048576 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1048576).toFixed(1)} MB`);
  const files = (n) => `${n} ${n === 1 ? "file" : "files"}`;

  // Private windows may refuse the storage; the choice is then just not kept.
  function remembered(value) {
    try {
      if (value === undefined) return localStorage.getItem(REMEMBERED);
      localStorage.setItem(REMEMBERED, value);
    } catch {
      // nothing to do
    }
    return null;
  }

  function set(item, state, note = "") {
    item.state = state;
    item.note.textContent = note;
    item.note.hidden = !note;
    item.note.classList.toggle("is-error", state === "failed" || state === "refused");
    item.bar.hidden = state !== "sending";
    if (state === "sending") item.bar.value = 0;
  }

  function add(file, name = file.name) {
    const item = { file, name, image: isImage(file) && !isHeic(file) };
    item.node = element("li");
    const text = element("div", "upload-file");
    item.note = element("p", "what");
    item.bar = element("progress");
    item.bar.max = 100;
    item.bar.setAttribute("aria-label", `Progress of ${name}`);
    text.append(element("p", "file", name), element("p", "meta", size(file.size)), item.bar, item.note);
    item.up = element("button", "ghost", "Move up");
    item.up.type = "button";
    item.up.setAttribute("aria-label", `Move ${name} up`);
    item.up.addEventListener("click", () => moveUp(item));
    item.remove = element("button", "ghost", "Remove");
    item.remove.type = "button";
    item.remove.setAttribute("aria-label", `Remove ${name} from the list`);
    item.remove.addEventListener("click", () => {
      items.splice(items.indexOf(item), 1);
      item.node.remove();
      render();
    });
    const actions = element("div", "upload-actions");
    actions.append(item.up, item.remove);
    item.node.append(text, actions);
    set(item, "ready");
    if (isHeic(file)) {
      set(item, "refused", "HEIC photos can't be read. Send the photo as JPEG.");
    } else if (file.size > maxMb * 1048576) {
      set(item, "refused", `The file is larger than ${maxMb} MB.`);
    }
    items.push(item);
    list.append(item.node);
  }

  function addAll(chosen) {
    for (const file of chosen) add(file);
    say(message, "");
    render();
  }

  function moveUp(item) {
    const at = items.indexOf(item);
    if (at < 1) return;
    items.splice(at, 1);
    items.splice(at - 1, 0, item);
    list.insertBefore(item.node, items[at].node);
    render();
    (item.up.hidden ? item.remove : item.up).focus();
  }

  function render() {
    const open = waiting();
    const images = open.filter((item) => item.image).length;
    list.hidden = !items.length;
    $("#upload-combine-row").hidden = images < 2 && !sending;
    combine.disabled = sending;
    target.disabled = sending;
    items.forEach((item, at) => {
      const busy = item.state === "queued" || item.state === "sending";
      item.remove.hidden = busy;
      item.up.hidden = busy || sending || !combine.checked || images < 2 || !item.image || !open.includes(item) || at === 0;
    });
    send.hidden = !open.length && !sending;
    send.disabled = sending;
    send.textContent = sending ? "Uploading" : `Upload ${files(open.length)}`;
  }

  // XMLHttpRequest, because fetch doesn't report the progress of an upload.
  function post(batch, progress) {
    if (batch.reduce((sum, item) => sum + item.file.size, 0) > maxMb * 1048576) {
      return Promise.reject(new Error(`Together the images are larger than ${maxMb} MB.`));
    }
    const query = new URLSearchParams({ target: target.value, filename: batch[0].name });
    if (batch.length > 1) query.set("parts", batch.map((item) => item.file.size).join(","));
    const body = batch.length > 1 ? new Blob(batch.map((item) => item.file)) : batch[0].file;
    return new Promise((resolve, reject) => {
      const request = new XMLHttpRequest();
      request.open("POST", `/api/upload?${query}`);
      request.setRequestHeader("X-Scanbutler", "1");
      request.setRequestHeader("Content-Type", "application/octet-stream");
      request.upload.addEventListener("progress", (event) => {
        if (event.lengthComputable) progress(Math.round((event.loaded / event.total) * 100));
      });
      const lost = "The upload broke off: the connection was lost, or the file can't be read any more.";
      request.addEventListener("error", () => reject(new Error(lost)));
      request.addEventListener("abort", () => reject(new Error(lost)));
      request.addEventListener("load", () => {
        if (request.status === 401) {
          location.assign("/login");
          return;
        }
        let data = null;
        try {
          data = JSON.parse(request.responseText);
        } catch {
          // a reverse proxy's own error page
        }
        if (request.status === 202 && data) {
          resolve(data);
          return;
        }
        let text = describe(data, new Response(null, { status: request.status }));
        if (request.status === 413 && !data) text = "The reverse proxy in front of Documentbutler refuses files of this size.";
        const error = new Error(text);
        error.refused = [413, 415, 422].includes(request.status);
        reject(error);
      });
      request.send(body);
    });
  }

  function nextBatch() {
    const first = items.find((item) => item.state === "queued");
    if (!first) return null;
    return combine.checked && first.image ? items.filter((item) => item.state === "queued" && item.image) : [first];
  }

  async function sendAll() {
    const label = target.selectedOptions[0].textContent;
    for (const item of waiting()) set(item, "queued", "Waiting");
    sending = true;
    say(message, "");
    render();
    let stored = 0;
    let failed = 0;
    for (let batch = nextBatch(); batch; batch = nextBatch()) {
      for (const item of batch) set(item, "sending", "Sending");
      try {
        const result = await post(batch, (percent) => {
          for (const item of batch) {
            item.bar.value = percent;
            item.note.textContent = percent < 100 ? `Sending, ${percent} %` : "Storing";
          }
        });
        for (const item of batch) set(item, "done", `Sent to ${label} as ${result.name}`);
        stored += 1;
      } catch (err) {
        for (const item of batch) set(item, err.refused ? "refused" : "failed", err.message);
        failed += 1;
      }
    }
    sending = false;
    const documents = (n) => `${n} ${n === 1 ? "document" : "documents"}`;
    if (failed) say(message, `${documents(failed)} could not be sent; the list says why.${stored ? ` ${documents(stored)} sent to ${label}.` : ""}`);
    else say(message, `${documents(stored)} sent to ${label}.`, false);
    render();
  }

  async function start() {
    let choices;
    try {
      choices = await api("GET", "/api/upload");
    } catch (err) {
      say(message, `The page could not be loaded: ${err.message}`);
      return;
    }
    if (!choices.targets.length) {
      say(message, "No input takes single documents: switch on the scanner or a Paperless input in the settings.", false);
      return;
    }
    maxMb = choices.max_mb;
    $("#upload-limit").textContent = `Up to ${maxMb} MB per document.`;
    target.replaceChildren(
      ...choices.targets.map(({ id, label }) => {
        const option = element("option", "", label);
        option.value = id;
        return option;
      }),
    );
    const last = remembered();
    if (choices.targets.some(({ id }) => id === last)) target.value = last;
    $("#upload").hidden = false;

    target.addEventListener("change", () => remembered(target.value));
    combine.addEventListener("change", render);
    send.addEventListener("click", sendAll);
    $("#upload-files").addEventListener("change", (event) => {
      addAll(event.target.files);
      event.target.value = ""; // the same file can be chosen again
    });
    $("#upload-camera").addEventListener("change", (event) => {
      // Phones call every photo image.jpg; the time tells them apart.
      const [photo] = event.target.files;
      if (photo) {
        const extension = (photo.name.match(/\.\w+$/) || [".jpg"])[0];
        add(photo, `Photo ${when(new Date().toISOString(), true).replace(/:/g, ".")}${extension}`);
        say(message, "");
        render();
      }
      event.target.value = "";
    });
    // The whole window takes a drop: a file let go next to the box would
    // otherwise replace this page.
    window.addEventListener("dragover", (event) => {
      event.preventDefault();
      zone.classList.add("is-over");
    });
    window.addEventListener("dragleave", (event) => {
      if (!event.relatedTarget) zone.classList.remove("is-over");
    });
    window.addEventListener("drop", (event) => {
      event.preventDefault();
      zone.classList.remove("is-over");
      if (event.dataTransfer) addAll(event.dataTransfer.files);
    });
    window.addEventListener("beforeunload", (event) => {
      if (sending) event.preventDefault();
    });
  }

  start();
})();
