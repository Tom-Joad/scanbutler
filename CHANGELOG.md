# Changelog

All notable changes to this project are listed here. Versions follow
[semantic versioning](https://semver.org/). From 1.0.0 on, a change that
needs action when upgrading (a renamed or removed setting, a different folder
layout, a changed webhook payload) only comes with a new major version.

## [2.8.2] - 2026-12-25

### Security
- A login that checked the old password while it was being changed no longer
  gets a session, and a password change can't undo a reset made meanwhile.
- A wrong password always counts towards the lockout, also when memory runs out
  during the check. This only concerned accounts with an older, weaker password
  hash, which no released version ever stored.

### Fixed
- A full or read-only disk no longer logs anyone out or breaks the pages: a
  session that can't be extended stays valid until its old expiry, and the
  log warns.
- On a full disk, a login says so instead of failing without a word, and
  logging out removes the session from the browser.
- One failed read of the user file no longer keeps everyone out until a restart.

## [2.8.1] - 2026-12-24

### Security
- pikepdf 10.19.0 bundles qpdf 12.4.4, which fixes CVE-2026-147285 and other
  flaws that crafted PDF files could trigger. Since 2.8.0 such files can also
  arrive by mail or from a cloud folder.

### Changed
- The README, the Unraid template's overview and the image description put
  scanning and mail to Paperless-ngx first; splitting stacks comes after.

## [2.8.0] - 2026-12-23

Scanbutler is now called Documentbutler. Existing installations keep working
without a change; see
[Upgrading from Scanbutler](README.md#upgrading-from-scanbutler).

### Added
- Documentbutler fetches PDFs from mailboxes (IMAP, POP, Exchange Online,
  Outlook.com, your own Exchange server) and cloud folders (Google Drive,
  Nextcloud, OneDrive) into the Scanner and Paperless inputs, by rules you
  set. It only reads there. The admin sets the accounts up on the new Sources
  page. IMAP and POP were tested with a Dovecot server, Exchange Online with
  a real mailbox, the others only against simulated servers so far.
- The text of a mail can be saved as a PDF. Nothing linked in the mail is
  loaded.
- An upload page in the web interface, also for photos from a phone. Several
  images can become one document.
- `POST /api/v1/documents` puts a file into an input's inbox. The token needs
  targets: `documentbutler token add NAME --targets ...` or
  `documentbutler token targets NAME ...`. Existing tokens have none and work as
  before.
- The scanner input names ZUGFeRD and Factur-X invoices from their own data:
  type, seller, number and date.

### Changed
- New names: the image is `ghcr.io/tom-joad/documentbutler`, the command
  `documentbutler`, the Unraid template `documentbutler.xml`. The image
  `ghcr.io/tom-joad/scanbutler` still gets every release, and the command
  `scanbutler` still works. Folders, settings and the Paperless tags
  (`scanbutler-unfilled`, `scanbutler-backfill`) keep their names.
- The service and the container in `docker-compose.yml` are called
  `documentbutler`. If you use that file unchanged, run `docker compose down`
  before you update it.
- `API_MAX_UPLOAD_MB` also limits the upload page.
- The image contains Pango, HarfBuzz's subset library and fonts (Liberation,
  DejaVu, Noto Color Emoji) for drawing mails.

### Fixed
- The XML of a ZUGFeRD or Factur-X invoice, and other files inside a PDF, are
  kept when the text layer is added or blank pages are left out. A stack that
  is split still loses them.

## [2.7.0] - 2026-12-22

### Security
- A passkey login with an ID that isn't ASCII is refused (401) instead of
  ending in a server error.

### Fixed
- A new scan saved under the same file name while the first one is still being
  processed stays in the inbox and is processed next. It used to go to
  `archive/` unread.
- A file that can be read but not moved is processed once and stays in the
  inbox; only the move is tried again, every 10 minutes. It used to be
  processed and copied to `archive/` every round until the disk was full.
- Files with very long names are processed. A name too long for `failed/` or
  `archive/` is cut.
- When the answer to a Paperless upload is lost, the next try recognises the
  document as this file's own, adds its text and fields, and archives the
  original.
- A redirect or login page in front of Paperless keeps files waiting in the
  inbox instead of failing them.
- "duplicate" in a file name no longer turns another failure into a duplicate.
- If Paperless goes away while a fill batch is written, the run ends and keeps
  the batch; the next run writes the rest without paying again.
- The Fill page only starts the selection that was estimated, and its preview
  shows custom fields.
- An OCR batch the provider no longer has falls back to direct OCR (full
  price) instead of failing the stack every time, and batch results with
  Unicode line separators can be read.
- Transparent PNG and WebP images sent to the HTTP API get a white background
  instead of black, and a phone photo with an embedded second picture (MPO)
  becomes one page.
- The text layer from Mistral OCR keeps dates like "3. Dezember", list
  numbers, underscores and "<5 mg/l".
- A malformed address (webhook, Paperless, provider) no longer causes a
  restart loop.
- The prompt file may be saved as UTF-16 or Windows-1252.
- A failed file whose name isn't UTF-8 no longer breaks the status page.
- Unraid template: the first-user command has `-it`, the texts say Config
  folder, and the key descriptions name `STACKS_ENABLED`.

### Changed
- The progress, marker and unfilled tags are matched by their exact name,
  ignoring case. A tag of a similar name made every fill run ask for the same
  documents again. If you relied on a similar name, a new tag is created.
- A decimal custom field reads `1.234` as 1.234, not 1234. Whole numbers and
  amounts are read as before.
- Invisible characters in a key or token are left out; other characters a
  request can't carry are refused with the setting's name.

## [2.6.4] - 2026-12-20

### Changed
- Updated dependencies:
  - fastapi from 0.165.1 to 0.167.0
  - idna from 3.21 to 3.22
  - ocrmypdf from 17.14.2 to 17.15.1
  - opentelemetry-api from 1.45.3 to 1.46.1
  - pikepdf from 10.18.3 to 10.18.4
  - uvicorn from 0.55.0 to 0.56.0
  - linuxserver/baseimage-alpine from `76d4271` to `75fb495`

## [2.6.3] - 2026-12-18

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `busybox-binsh` 1.38.0-r12 (CVE-2026-124747)
  - `busybox` 1.38.0-r13 (CVE-2025-60876, CVE-2026-124747, CVE-2026-38755)
  - `ssl_client` 1.38.0-r12 (CVE-2026-124747)

## [2.6.2] - 2026-12-17

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `busybox` 1.38.0-r10 (CVE-2026-38753)
  - `sqlite-libs` 3.54.1-r1 (CVE-2026-119586)

## [2.6.1] - 2026-12-16

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `libcurl` 8.24.0-r0 (CVE-2026-111480, CVE-2026-111481, CVE-2026-111484, CVE-2026-111878, CVE-2026-111950, CVE-2026-111951, CVE-2026-111952, CVE-2026-111954, CVE-2026-124333, CVE-2026-124334, CVE-2026-125700, CVE-2026-125701)

## [2.6.0] - 2026-12-15

### Added
- A **Fill** page in the web interface, for the admin: fill in documents
  already in Paperless as `scanbutler fill` does. Choose the documents and
  the fields, see an estimate and a preview of the first ten, start the run
  with your password, follow it batch by batch, stop it, finish or abandon a
  batch a restart left, and swap the progress tag afterwards.
- One fill run per input at a time: a second one, from the page or from
  `docker exec`, refuses to start while another runs.

### Changed
- `callback_url` of the HTTP API may no longer point to link-local addresses
  (such as a cloud metadata address), to unspecified or multicast addresses,
  or to Scanbutler's own port on localhost. It is checked when the job is
  sent in and again before each attempt to post; a malformed URL answers
  `422`. Hosts in your network and other ports on localhost work as before.
- With `WEB_TRUSTED_PROXIES=*` (the default), the first request with an
  `X-Forwarded-For` header logs one info line per start, as a reminder to
  name the reverse proxy if the port is also reachable directly.
- Fill: the id, created and added filters go to Paperless, and listing stops
  once the limit is reached, so a preview no longer downloads the whole
  archive.

### Fixed
- A key or a model set on the settings page that the provider refuses later
  (a revoked key, a retired model) no longer stops the container at its next
  start, which left no way to fix it but editing `settings.json` by hand.
  With the web interface on, Scanbutler starts and holds that provider:
  nothing is sent to it, its files wait in their inboxes, API jobs for it
  fail at once, the Fill page starts no run, and the status page says what to
  set. Saving the settings checks again. A key or a model from a container
  variable still stops the container, as before.
- After a provider pause, processing no longer stays paused until a restart
  when the file tried as a probe was a duplicate still being uploaded, met an
  unreachable Paperless, or was still being written.
- A file whose Paperless task no longer exists, for example after
  Paperless's database was restored, is uploaded again instead of waiting 30
  minutes on every try and never leaving the inbox. If Paperless already has
  the document, the file is archived as uploaded. A damaged task file no
  longer fails the file either.
- With `OCRMYPDF_ENABLED=false`, a crash or a full disk while copying the
  scan no longer leaves a truncated searchable PDF that every retry reuses.
- Creating a Claude batch, a Mistral upload or a Mistral batch job is no
  longer sent again at once after a gateway error (500, 502, 503, 504), which
  could create and bill a second batch that was never collected or deleted.
  Only a rate limit or an overload answer is retried; after anything else
  the file waits in the inbox and is tried again later.
- An HTML page or another answer that isn't JSON, from a proxy or a captive
  portal in front of the API, no longer moves files to `failed/`: the file
  waits in the inbox and is tried again later.
- Fill: an abandoned batch is deleted at Anthropic once it has stopped
  cancelling. Until then its id is kept and the delete is tried again at the
  next run, instead of the batch staying there for 29 days.
- Fill: if the id of a batch can't be saved (a full disk, say), the batch
  just sent is cancelled and deleted; a run stopped while sending is named in
  the log by the next run.
- Fill: an id range like `abc`, `-5` or `1-2-3` gives "not an id range"
  instead of a Python error, and `1–500` with an en dash is accepted.
- A malformed page decision from the chat model (from an OpenAI-compatible
  server without strict JSON schemas, say) no longer fails the whole stack;
  the pages concerned are flagged for review.
- Filling Paperless fields no longer removes tags that a user or a workflow
  added while the document was being filled: tags are added instead of the
  whole list being replaced.
- Monetary custom fields keep the minus of amounts such as `-€12.50`,
  `-EUR 12.50` or `12,50-`; whole amounts such as `12,-` stay positive.
- `PAPERLESS_URL`, `PAPERLESS_2_URL`, `QUEUE_WEBHOOK_URL`, `TESSDATA_URL` and
  the `*_API_BASE` settings without `http://` or `https://`, or without a
  host, are named in a warning at start, and the settings page refuses to
  save them. Before, they only failed at the first request, with an error
  that didn't say which setting was wrong.
- A `WEB_PUBLIC_URL` with an unclosed `[`, such as `https://[abc`, gives the
  usual one-line settings error instead of a traceback.
- Spaces around `WORK_DIR` are ignored, as around the other folders;
  `WORK_DIR=/config ` used another folder before.
- A `WEB_TRUSTED_PROXIES` entry that can never match, such as a host name or
  a network with host bits set like `192.168.1.1/24`, is named in a warning
  at start. Before, it silently trusted nobody.
- A job's callback is no longer lost when the service restarts just as the
  job finishes (after a save on the settings page, say): it is sent after
  the restart.
- Fetching `result.pdf` or `result.json` of a job removed at that moment
  answers `404` instead of `500`.
- Two `scanbutler token add` or `token remove` commands run at the same time
  no longer lose a token that was already shown.
- Output of ocrmypdf or Ghostscript that isn't UTF-8 (a font name quoted in a
  warning, say) no longer fails a file that was read fine.
- Ghostscript downsampling large images is stopped with the service, like
  ocrmypdf, instead of running on next to the restarted one.
- A slow cleanup of old work folders no longer marks the container as
  unhealthy.
- `SECURITY.md` describes the web interface, which listens by default since
  2.3; `.env.example` shows the real defaults of the fill and share settings;
  the README's API examples use the published port 8484.

## [2.5.0] - 2026-12-14

### Added
- Filling in Paperless documents finds existing correspondents more
  loosely before it creates one: by the names in a correspondent's match
  field (`"Example Bank" "Example Leasing"` in the match field of `Example`),
  by leading words (`Example` is `Example Online`), written together
  (`AutoExample` is `Auto Example`) and with a one-letter slip in a long word.
  A name that fits two correspondents is left out instead of guessed. The
  model is also told to keep a listed name for a branch or a subsidiary.

### Changed
- The services are defined in `/etc/s6-overlay/user-bundles.d`, where the
  linuxserver.io base image on Alpine 3.25 reads them. In the old place
  (`s6-rc.d/user`) the base image skipped its own list of start-up steps
  and no longer logged `[ls.io-init] done.`

### Fixed
- `scanbutler fill --ids 0-200` was refused; it now starts at 1.
- The cost estimate of `fill --apply` showed `0.0` for a few documents; it
  has four decimal places now.

## [2.4.0] - 2026-12-13

### Added
- `scanbutler fill --dry-run` shows each document as it would be after
  filling (`result`): the proposal over the current values, the current tags
  plus the proposed ones and the marker tag.
- Claude requests cache their instructions, for filling also the lists of
  tags, correspondents and document types: the next document within five
  minutes pays a tenth or less for them. Batch requests keep the cache for an
  hour.
- `scanbutler fill --apply` fills in documents already in Paperless, as
  Claude batches at half price. Choose the documents by ids, tag, date or
  all of them, and for each run whether values a document has stay
  (`--only-empty`) or are replaced (`--overwrite`), and which fields. Without
  `--yes` it prints an estimate of tokens and cost. Documents done get a
  progress tag, so a stopped run starts where it left off; `fill --retag`
  swaps that tag for another one afterwards.
- `scanbutler fill --dry-run` takes the same options and shows a sample of
  the selection.
- The web interface has a log page for the admin: the latest lines since
  the start, updated every 2 seconds, with a level filter, search, pause and
  download.

### Fixed
- The README's example prices for the Home Assistant cost sensor had Claude
  Haiku 5.5 at ten times its price.

## [2.3.0] - 2026-12-12

### Added
- The queue webhook reports how much Scanbutler used each provider, today
  and this month: tokens per model, split into input, output, cache read
  and cache write, direct and batch requests apart, and pages for Mistral
  OCR. The counts are tokens, not money, so a Home Assistant template can
  apply your own prices (example in the README). They are kept in
  `/config/usage.json` and survive a restart; the HTTP API's requests are
  counted too. Every earlier field of the payload stays as it was.
- A web interface on the HTTP server's port (8080 in the container, 8484 in
  the Unraid template): the queue of every input, whether processing is
  paused and why, and the latest failed files with the start of their error
  note, updated every 10 seconds. Every page needs a login. Users are made
  in the container with `scanbutler user add NAME`; `user list`,
  `user remove` and `user reset` (a new password, password login on again)
  go with it. The password login works over plain http too; the README
  says when that is unsafe. With `WEB_PUBLIC_URL` set to an `https://`
  address, users can add passkeys and then switch their password login off.
  New settings: `WEB_UI_ENABLED` (on by default), `WEB_PUBLIC_URL`,
  `WEB_SESSION_DAYS`, `WEB_TRUSTED_PROXIES`.
- `GET /api/status` answers without a login with the queue counts, like the
  queue webhook: no file names, settings or error texts.
- A third provider: OpenAI and every server that speaks its Chat Completions
  protocol, such as OpenRouter, Gemini's OpenAI compatibility, LM Studio,
  Ollama, vLLM or LiteLLM (not tested by the maintainer). `openai` is a new
  value for `LLM_PROVIDER`, the `*_TEXT_SOURCE` settings and
  `API_TEXT_SOURCE`; new settings `OPENAI_API_KEY`, `OPENAI_API_BASE`,
  `OPENAI_OCR_MODEL`, `OPENAI_LLM_MODEL`, `OPENAI_REASONING_EFFORT`,
  `OPENAI_MAX_RPS` and `OPENAI_TIMEOUT`. A server that needs no key (a local
  one) is set up by `OPENAI_API_BASE` alone, so documents can stay in your
  network. Pages are sent as images, one per request, and always as direct
  requests: there is no batch API for this provider. The key check at start,
  the pause on a spent quota and the usage counts cover it too. With more
  than one provider set up, the settings that pick one have to be set, as
  before with two keys.
- The Paperless inputs can have the chat model fill in title, date, tags,
  correspondent, document type and custom fields of each document, with your
  own instructions from `/config/paperless-fill-prompt.txt` or built-in
  ones: one request per document before the upload, written right after
  Paperless has created the document. Proposed names are matched with the
  existing ones by rules (umlauts, legal forms, plurals, word order); kinds
  limited to existing names drop the rest, the others are created. Tags are
  added to the ones the document has. A paused or unreachable provider keeps
  the file in the inbox; a document the model can't fill is uploaded with a
  `scanbutler-unfilled` tag. A separate Paperless user can read the lists
  and set the fields for both inputs, and a marker tag keeps an AI tagger
  running alongside away from these documents. `scanbutler fill --dry-run
  ID...` shows current and proposed values of existing documents without
  writing anything. Off by default. New settings: `PAPERLESS_FILL`,
  `PAPERLESS_FILL_EXISTING_ONLY`, `PAPERLESS_FILL_CUSTOM_FIELDS`,
  `PAPERLESS_FILL_PROMPT_FILE`, `PAPERLESS_FILL_TOKEN`,
  `PAPERLESS_FILL_MARKER_TAG`, `PAPERLESS_FILL_UNFILLED_TAG`.
- A settings page in the web interface: most settings can be changed in the
  browser, one card per section, and are kept in `/config/settings.json`.
  A container variable that is set wins and locks its field. Keys, tokens
  and the queue webhook address are write-only. Changes are checked as at
  the start, the API key check included, and saving needs the current
  password of the admin (the first user; when it is removed, the oldest
  user left). Then Scanbutler restarts inside the container, and a stack in
  progress goes on where it stopped. Folders, the port and the `WEB_*`
  settings stay container variables. A section "What the AI fills in" has a
  switch per Paperless field and edits the prompt, which needs no restart.

### Changed
- Updated dependencies:
  - cryptography from 51.0.0 to 51.0.1
  - fastapi from 0.165.0 to 0.165.1
  - idna from 3.20 to 3.21
  - linuxserver/baseimage-alpine from 3.24 to 3.25
- The HTTP server now runs whenever the web interface or the API is on, so
  after the update the container listens on `API_PORT` (8080) also without
  `API_ENABLED`; the API's routes still need `API_ENABLED=true` and their
  tokens. `docker-compose.yml` now publishes it as 8484. With host
  networking, where another service may hold that port, set
  `WEB_UI_ENABLED=false` or another `API_PORT`, or the service stops.
- The health check asks the server's new `/health` while the web interface
  or the API is on.
- The Unraid template leaves the optional settings empty and names their
  default in the description, so new installs can set them on the settings
  page. An installed container keeps its values until a field is cleared in
  Unraid.

## [2.2.1] - 2026-12-10

### Fixed
- Paperless, the queue webhook and the other services are reachable again
  by local names whose DNS server answers NXDOMAIN for the IPv6 address,
  as AdGuard Home does for a DNS rewrite with only an IPv4 address. Since
  2.2.0 the image's C library (musl) failed the whole lookup with
  `Name does not resolve`; Scanbutler now retries it for IPv4 and IPv6
  alone.

## [2.2.0] - 2026-12-10

### Changed
- The image is built on linuxserver.io's Alpine base (3.24) instead of their
  Debian base, and about a third smaller. It no longer carries packages
  the app never uses, such as the Exim mail server that Debian's cron
  brought along; the base image's cron service no longer runs. Tesseract
  5.5.2, Ghostscript 10.08 and Python 3.14 (were 5.5.0, 10.05 and 3.13).
  Settings, folders and the tessdata_best models stay the same. Custom
  init scripts (`/custom-cont-init.d`) that install packages need `apk`
  instead of `apt-get`.

## [2.1.3] - 2026-12-10

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `exim4-base` 4.98.2-1+deb13u7
  - `exim4-config` 4.98.2-1+deb13u7
  - `exim4-daemon-light` 4.98.2-1+deb13u7

## [2.1.2] - 2026-12-09

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `dbus-bin` 1.16.6-0+deb13u1
  - `dbus-daemon` 1.16.6-0+deb13u1
  - `dbus-session-bus-common` 1.16.6-0+deb13u1
  - `dbus-system-bus-common` 1.16.6-0+deb13u1
  - `dbus` 1.16.6-0+deb13u1
  - `libc-bin` 2.41-12+deb13u6
  - `libc-l10n` 2.41-12+deb13u6
  - `libc6` 2.41-12+deb13u6
  - `libdbus-1-3` 1.16.6-0+deb13u1
  - `locales` 2.41-12+deb13u6

## [2.1.1] - 2026-12-08

### Docs
- Plainer wording in the README and the Unraid template overview, and a
  corrected description of `pause_reason` (the provider's raw error text, not
  only Mistral's); the Unraid README now lists all inboxes.

### Changed
- Updated dependencies:
  - linuxserver/baseimage-debian from `c20115d` to `547d1ef`

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `libavcodec61` 7:7.1.6-0+deb13u1 (CVE-2026-125201, CVE-2026-125202, CVE-2026-125203, CVE-2026-125204, CVE-2026-125209, CVE-2026-125212, CVE-2026-125213, CVE-2026-125214, CVE-2026-125229, CVE-2026-125233, CVE-2026-125244, CVE-2026-125250, CVE-2026-125259, CVE-2026-125262, CVE-2026-125267, CVE-2026-135706, CVE-2026-135709, CVE-2026-135722, CVE-2026-135723, CVE-2026-135725, CVE-2026-135734, CVE-2026-135736, CVE-2026-135737, CVE-2026-135738, CVE-2026-135739, CVE-2026-135740, CVE-2026-135742, CVE-2026-135743, CVE-2026-137907, CVE-2026-58049, CVE-2026-64830, CVE-2026-64832, CVE-2026-64833, CVE-2026-64834, CVE-2026-64835, CVE-2026-66036, CVE-2026-66039, CVE-2026-66040, CVE-2026-66041, CVE-2026-70628, CVE-2026-70632, CVE-2026-75141, CVE-2026-75142, CVE-2026-75143, CVE-2026-75144, CVE-2026-75146)
  - `libavformat61` 7:7.1.6-0+deb13u1 (CVE-2026-125201, CVE-2026-125202, CVE-2026-125203, CVE-2026-125204, CVE-2026-125209, CVE-2026-125212, CVE-2026-125213, CVE-2026-125214, CVE-2026-125229, CVE-2026-125233, CVE-2026-125244, CVE-2026-125250, CVE-2026-125259, CVE-2026-125262, CVE-2026-125267, CVE-2026-135706, CVE-2026-135709, CVE-2026-135722, CVE-2026-135723, CVE-2026-135725, CVE-2026-135734, CVE-2026-135736, CVE-2026-135737, CVE-2026-135738, CVE-2026-135739, CVE-2026-135740, CVE-2026-135742, CVE-2026-135743, CVE-2026-137907, CVE-2026-58049, CVE-2026-64830, CVE-2026-64832, CVE-2026-64833, CVE-2026-64834, CVE-2026-64835, CVE-2026-66036, CVE-2026-66039, CVE-2026-66040, CVE-2026-66041, CVE-2026-70628, CVE-2026-70632, CVE-2026-75141, CVE-2026-75142, CVE-2026-75143, CVE-2026-75144, CVE-2026-75146)
  - `libavutil59` 7:7.1.6-0+deb13u1 (CVE-2026-125201, CVE-2026-125202, CVE-2026-125203, CVE-2026-125204, CVE-2026-125209, CVE-2026-125212, CVE-2026-125213, CVE-2026-125214, CVE-2026-125229, CVE-2026-125233, CVE-2026-125244, CVE-2026-125250, CVE-2026-125259, CVE-2026-125262, CVE-2026-125267, CVE-2026-135706, CVE-2026-135709, CVE-2026-135722, CVE-2026-135723, CVE-2026-135725, CVE-2026-135734, CVE-2026-135736, CVE-2026-135737, CVE-2026-135738, CVE-2026-135739, CVE-2026-135740, CVE-2026-135742, CVE-2026-135743, CVE-2026-137907, CVE-2026-58049, CVE-2026-64830, CVE-2026-64832, CVE-2026-64833, CVE-2026-64834, CVE-2026-64835, CVE-2026-66036, CVE-2026-66039, CVE-2026-66040, CVE-2026-66041, CVE-2026-70628, CVE-2026-70632, CVE-2026-75141, CVE-2026-75142, CVE-2026-75143, CVE-2026-75144, CVE-2026-75146)
  - `libswresample5` 7:7.1.6-0+deb13u1 (CVE-2026-125201, CVE-2026-125202, CVE-2026-125203, CVE-2026-125204, CVE-2026-125209, CVE-2026-125212, CVE-2026-125213, CVE-2026-125214, CVE-2026-125229, CVE-2026-125233, CVE-2026-125244, CVE-2026-125250, CVE-2026-125259, CVE-2026-125262, CVE-2026-125267, CVE-2026-135706, CVE-2026-135709, CVE-2026-135722, CVE-2026-135723, CVE-2026-135725, CVE-2026-135734, CVE-2026-135736, CVE-2026-135737, CVE-2026-135738, CVE-2026-135739, CVE-2026-135740, CVE-2026-135742, CVE-2026-135743, CVE-2026-137907, CVE-2026-58049, CVE-2026-64830, CVE-2026-64832, CVE-2026-64833, CVE-2026-64834, CVE-2026-64835, CVE-2026-66036, CVE-2026-66039, CVE-2026-66040, CVE-2026-66041, CVE-2026-70628, CVE-2026-70632, CVE-2026-75141, CVE-2026-75142, CVE-2026-75143, CVE-2026-75144, CVE-2026-75146)

## [2.1.0] - 2026-12-04

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `libssl3t64` 3.5.10-1~deb13u1
  - `openssl` 3.5.10-1~deb13u1
  - `openssl-provider-legacy` 3.5.10-1~deb13u1

### Added
- The API keys are checked once at start, free of charge, right after the
  `starting` line: `api_key_ok` when the key and model are fine. A rejected
  key (`api_key_invalid`) or an unknown or retired model (`model_unknown`)
  stops the container; a deprecated Claude model logs `model_deprecated`; no
  answer (network, timeout, a busy service) only warns with
  `api_key_unchecked`. Only the providers in use are checked.

### Changed
- Dependabot waits 7 days after a release before it proposes it and opens
  one grouped pull request per ecosystem.
- The Trivy scan runs in a job of its own with read-only access and a pinned
  Trivy version; a manual run on `main` publishes `sha-<commit>` and no
  longer `latest`, which comes with release tags only.
- pip no longer checks for a newer version during the image build.
- The note that the maintainer doesn't test Mistral stays in the README's
  Mistral section and the bug report form; other places just say "Mistral".
- README: a `docker run` example and the date of the Mistral comparison;
  the Unraid template dates its prices; the Unraid guide installs through
  Community Applications first.
- `.env.example` shows the real default of `BLANK_MAX_INK_PERCENT` (0.1).

## [2.0.0] - 2026-12-03

### Changed
- Claude is the documented default provider. The README, `.env.example`
  and the quick start name `ANTHROPIC_API_KEY` first. Without any API key,
  an input that needs a provider now asks for `ANTHROPIC_API_KEY` instead of
  `MISTRAL_API_KEY`. An installation with only `MISTRAL_API_KEY` keeps using
  Mistral. See "Upgrading from the previous major version" in the README.
- Mistral stays supported, for page text, splitting and naming as well as
  the HTTP API's line correction (`API_TEXT_SOURCE=mistral`), but the
  maintainer no longer tests it himself: fixes are made from the log lines
  and settings a reporter sends, and the reporter checks them. The
  `providers` field of the `starting` line names the provider of each
  input; there is no extra warning.
- The bug report form asks which provider is in use.

## [1.11.0] - 2026-12-03

### Added
- Claude by Anthropic as a second provider, next to Mistral. Set
  `ANTHROPIC_API_KEY` instead of `MISTRAL_API_KEY`, and Claude Haiku 5.5
  reads the pages (through Anthropic's batch API) and splits and names the
  documents. New settings: `ANTHROPIC_API_KEY`, `ANTHROPIC_LLM_MODEL`,
  `ANTHROPIC_OCR_MODEL`, `ANTHROPIC_EFFORT`, `ANTHROPIC_MAX_RPS`,
  `ANTHROPIC_TIMEOUT`, `ANTHROPIC_API_BASE`, `ANTHROPIC_INFERENCE_GEO`,
  `LLM_PROVIDER` and `API_TEXT_SOURCE`; every `*_TEXT_SOURCE` accepts
  `claude`.
- The provider follows the key that is set. With both keys, `LLM_PROVIDER`
  and the text sources of the enabled inputs must say which provider does
  what; otherwise the container stops at start with an error naming the
  settings to set, and processes nothing. The `starting` log line names the provider of each
  input.
- `PAPERLESS_TEXT_SOURCE=claude` (and `PAPERLESS_2_TEXT_SOURCE`): Claude's
  Markdown replaces the document's content in Paperless. A page Claude
  refuses or leaves out keeps Tesseract's text, with a warning in the log.
- HTTP API with `API_TEXT_SOURCE=claude`: Claude corrects Tesseract's lines
  on the page image and adds the lines Tesseract missed; positions stay
  Tesseract's.
- README: provider comparison, cost per 1,000 pages for both providers, and
  where each provider processes and keeps the pages.

### Changed
- Each provider has its own request rate and its own pause: when one
  provider refuses the account, only the inputs that use it wait.
- Existing installations with only `MISTRAL_API_KEY` work exactly as before.

## [1.10.4] - 2026-12-03

### Fixed
- Digitally signed PDFs failed in every input: ocrmypdf refuses them with
  `DigitalSignatureError`, because a text layer would break the signature.
  They are now passed on unchanged, without a new text layer. In the
  Paperless input, no blank page is left out of them either, so Paperless
  gets the file byte for byte, with a valid signature. Mistral OCR still
  reads a copy of the pages. A split or renamed output is a new PDF and no
  longer carries the signature. With `--invalidate-digital-signatures` in
  `OCRMYPDF_EXTRA_ARGS`, they are OCR'd as before and lose the signature.

## [1.10.3] - 2026-12-03

### Changed
- Updated dependencies:
  - cryptography from 50.0.2 to 51.0.0
  - opentelemetry-api from 1.45.2 to 1.45.3

## [1.10.2] - 2026-11-30

### Changed
- Updated dependencies:
  - linuxserver/baseimage-debian from `bc62605` to `c20115d`
  - httpx from 0.28.1 to 0.29.0
  - lxml from 6.1.3 to 6.2.1
  - pikepdf from 10.18.2 to 10.18.3
  - uvicorn from 0.54.0 to 0.55.0

## [1.10.1] - 2026-11-26

### Fixed
- Leftovers of an interrupted OCR run in the temporary folder were never
  cleaned up when they held a link to an input file that no longer exists,
  and every cleanup logged `temp file not removed`. Cleanup now looks at a
  link itself, not at what it points to, and never follows one out of the
  temporary folder.

## [1.10.0] - 2026-11-26

### Fixed
- Pages with content were taken for blank and dropped (`DROP_BLANK_PAGES`):
  whole pages in pale print, a page with only a signature or a handwritten
  note, and pages with a few lines of small print or just a page number. A
  page is now dropped only when nothing speaks for content: next to no ink
  (pale print counts now), no small dark marks, and not a single word in
  the Tesseract text layer. A page in doubt is kept. Measured on 11,355
  pages of real scans, the old rule dropped 125 pages, at least 20 of them
  with content; the new rule drops 28, all of them empty.
- The Paperless inputs uploaded blank pages, such as the empty backs of a
  duplex scan. Clearly empty pages are now left out of the upload,
  following `DROP_BLANK_PAGES` and `BLANK_MAX_INK_PERCENT`; the log names
  them (`dropped_pages`). The original in `archive/` keeps every page. With
  `PAPERLESS_TEXT_SOURCE=mistral`, text that Mistral OCR invents on an empty
  page no longer reaches the document's content. A file with nothing but
  blank pages now moves to `failed/` instead of becoming an empty document.

### Changed
- Fewer pages are dropped as blank than before; see above. Some empty pages
  now stay, for example the speckled backs of black-and-white scans and
  backs with a scanner shadow at the edge.
- `BLANK_MAX_INK_PERCENT` defaults to `0.1` instead of `0.2`, and the ink is
  measured differently, so a value set by hand may need a new look. With the
  ink check on, `BLANK_MAX_CHARS` no longer drops a page on its own; it only
  decides with `BLANK_MAX_INK_PERCENT=0`.
- Unraid template: `DROP_BLANK_PAGES` is a setting in the advanced view.
- Updated dependencies:
  - fonttools from 4.68.0 to 4.69.1
  - packaging from 26.3 to 26.4

## [1.9.8] - 2026-11-25

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `libzstd1` 1.5.7+dfsg-1+deb13u1 (CVE-2026-124851)

## [1.9.7] - 2026-11-23

### Changed
- Updated dependencies:
  - fastapi from 0.163.1 to 0.165.0
  - pydantic from 2.14.3 to 2.14.4
  - pydantic-core from 2.50.4 to 2.50.5
  - annotated-doc from 0.0.6 to 0.0.7
  - certifi from 2026.10.23 to 2026.11.20
  - charset-normalizer from 3.5.2 to 3.5.3

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `krb5-locales` 1.21.3-5+deb13u2
  - `libgssapi-krb5-2` 1.21.3-5+deb13u2
  - `libk5crypto3` 1.21.3-5+deb13u2
  - `libkrb5-3` 1.21.3-5+deb13u2
  - `libkrb5support0` 1.21.3-5+deb13u2

## [1.9.6] - 2026-11-22

### Fixed
- When Docker created an input folder itself (a missing host folder), the
  files the app saved there could not be deleted or moved by the group, for
  example over SMB: the folder was handed to the app but kept Docker's mode
  `755`. It now gets the mode `UMASK` asks for (`775` with `002`). This only
  affects folders created from now on; for an existing one run
  `chmod 775 <folder>` (or Unraid's New Permissions).

## [1.9.5] - 2026-11-21

### Changed
- Updated dependencies:
  - pikepdf from 10.18.0 to 10.18.2
  - annotated-doc from 0.0.5 to 0.0.6
  - ocrmypdf from 17.14.1 to 17.14.2
  - fastapi from 0.162.3 to 0.163.1

## [1.9.4] - 2026-11-14

### Fixed
- Scans processed at the same time (in several inputs, or several scans of
  one input) could crash the container with a segmentation
  fault: PDFium, which measures blank pages and reads text layers, is not
  thread-safe. Its use is now serialized.

### Changed
- Updated dependencies:
  - ocrmypdf from 17.13.0 to 17.14.1
  - fastapi from 0.162.0 to 0.162.3
  - markdown-it-py from 4.2.0 to 4.3.0
  - pypdfium2 from 5.14.0 to 5.15.2
  - linuxserver/baseimage-debian from `f53c833` to `bc62605`
  - pikepdf from 10.17.0 to 10.18.0

## [1.9.3] - 2026-11-13

### Changed
- `WORK_DIR/tmp` (ocrmypdf's temporary page images) is cleaned too: what a
  crash left there is removed after 2 days, together with the other
  retention cleanup. A `TMPDIR` you set yourself is not touched.
- The work folder of a Paperless upload that failed or was interrupted is
  removed after `WORK_RETENTION_DAYS` without change, like finished stacks
  (one that still waits for a Paperless task stays). The Privacy section no
  longer claims the Paperless input keeps nothing in that case.
- A Mistral outage no longer moves files to `failed/`: when the network or
  Mistral (HTTP 408, 429, 502, 503, 504) is still failing after all retries,
  the file stays in the inbox and is tried again after 5 minutes, like for an
  unreachable Paperless. A `Retry-After` is honoured up to 2 minutes per try.
- A `429` counts as the spending limit only when its message names a quota,
  spending, billing, credit or balance; any other `429`, also one with a body
  that is no JSON object, is the ordinary rate limit and is retried instead
  of pausing for 30 minutes.
- Uploads and batch job creation are not repeated after a read timeout (the
  request may have reached Mistral, and a second copy would stay there). An
  upload is recorded before its job exists and a collected job's files before
  they are deleted; the next start deletes what a crash left.
- The image declares `VOLUME /data` besides `VOLUME /config`, as the
  container standard asks. Existing mappings are unaffected.

### Fixed
- `rebuild` (and a re-run on an existing plan) no longer deletes a file that
  another stack wrote under a name this plan once used. `plan.json` now stores
  the sha256 of each written file (`written_sha256`); only a file that still
  matches is replaced, anything else stays and the new document gets a free
  name. Plans from earlier versions have no hash, so their files are left in
  place and the rebuilt documents come with ` (2)` names; delete the old ones
  by hand.
- A title of many multi-byte characters (Cyrillic, Chinese, Japanese, emoji)
  made the stack fail for good, because the file name exceeded 255 bytes; the
  plan was reused, so retrying failed the same way. Names are now cut at 200
  UTF-8 bytes without splitting a character.
- On shutdown the workers get 15 seconds to leave their file before the Mistral
  client closes; a file that fails because of the stop stays in the inbox
  without a misleading `stack failed` line.
- A crash between the Paperless ledger entry and moving the original to
  `archive/` no longer sends the file to `duplicates/` on the next start: it is
  archived, and only then counts as a duplicate.

## [1.9.2] - 2026-11-10

### Changed
- The whole Python dependency tree is pinned (about 40 packages, with the
  package that needs each one), not only the seven direct dependencies. Two
  builds of one version now contain the same libraries, and Dependabot
  proposes updates for all of them.
- Log lines of the OCR plugin and of the Paperless object sharing keep their
  values out of the event name: `page mistral ocr failed` and `page merged`
  carry `page`, `error`, `lines_from_mistral` and `lines_kept` as fields, and
  `objects shared`, `objects not shared` and `objects could not be shared`
  carry `kind` (`tags`, `correspondents`, `document_types`). Anyone matching
  on the old lines (`tags shared`, `page 3: ...`) has to change the filter.

### Fixed
- API: deleting a job the cleanup removed in the meantime answers `404`, not
  `500`. A job folder whose `job.json` can't be read is logged once
  (`api job unreadable`), answers `404` and is removed by the cleanup like a
  folder without one. A `tokens.json` that can't be parsed is logged once
  (`api tokens unreadable`) and every request answers `503` (the last good
  list keeps working if the API already had one) instead of a `500` with a
  traceback per request.
- API: the OCR plugin uses the Mistral settings the main process validated
  (key, base URL, OCR model, timeout). An empty `MISTRAL_TIMEOUT` failed
  every job on its first page, and a key with a trailing space or newline
  went into the request header as it was.
- API: a malformed Mistral answer for a page (a non-numeric coordinate or
  size) no longer fails the whole ocrmypdf mode, which paid for every page
  again in the next one. The page keeps Tesseract's reading and the job
  fails afterwards with the error, like for a failed request.
### Fixed
- State files are written with a temporary file and a rename everywhere
  (the ink measurement, the batch job state with the ids of paid Mistral
  jobs, the Paperless upload state, the API's per-page records). A crash or
  a full disk while one was written used to leave a cut-off file that failed
  the stack on every retry, until the work folder was deleted by hand; for the
  batch state that meant paying for the batch again. An unreadable ink
  measurement or batch state is now treated as missing.
- Batch OCR that was interrupted no longer fails the file on every retry:
  jobs made with another `OCR_CHUNK_PAGES` are dropped, an answer with the
  wrong page count falls back to direct OCR, and a job whose results were
  already collected is not asked for again after its files were deleted.
- `scanbutler rebuild` (and a re-run) reads cached OCR text even when
  `OCR_CHUNK_PAGES` was changed since, instead of paying Mistral for the same
  pages again.
- Mistral OCR builds a chunk's PDF only when it is sent and frees it
  afterwards, so a large colour stack no longer sits in memory whole
  (batch uploads are built group by group).
- Mostly dark pages (X-rays, dark photos, a black cover sheet) were measured
  as having no ink and were dropped as blank, with the default
  `DROP_BLANK_PAGES=true`. They now count as full of ink, so a page with an
  image stays in the document. Stacks processed before are not measured
  again.
- 16-bit greyscale images (TIFF or PNG) sent to the API became white pages
  and ended `done` with empty text. They are scaled to 8 bits now, in the
  API and in the OCR plugin.
- With `DROP_BLANK_PAGES=false`, a blank page at the start of a document hid
  the review checks ("starts with page 2 of 3").

### Changed
- API: an image upload is converted one frame at a time, and an image with
  more than 200 frames or 4000 megapixels in all is refused with `413`; a
  file that is not a readable image is refused with `422`. Before, such an
  upload could use all of the container's memory.
- An unknown `LOG_LEVEL` stops with `config_invalid` (it listed a traceback
  and restarted in a loop). `DEBUG`, `INFO`, `WARNING` and `ERROR` are
  accepted in any case.
- Numeric settings are range-checked: `nan`, `inf`, zero or negative
  timeouts and wait times, a negative `MISTRAL_MAX_RPS`, a
  `REVIEW_CONFIDENCE` outside 0 to 1, `BLANK_MAX_INK_PERCENT` outside 0 to
  100 and an `API_PORT` above 65535 stop with `config_invalid` naming the
  setting. Before, they were taken silently and showed up later as odd
  behaviour.
- An unexpected error is logged as one JSON line (`crashed`, with the
  error) and exits with code 1, not as a multi-line traceback. The traceback
  is in the `traceback` field at `LOG_LEVEL=DEBUG`.
- `scanbutler process`, `rebuild` and `token` log to stderr, so their result
  on stdout (`scanbutler rebuild DIR > files.txt`) stays clean. `run` still
  logs to stdout.
- `WORK_RETENTION_DAYS` accepts again what 1.9.0 accepted: a fraction is
  rounded and a negative value counts as 0, with a `setting adjusted`
  warning. 1.9.1 stopped with `config_invalid` for these values.
- The service stops (and s6 restarts it) when any of its threads has ended:
  one input, the API, the queue webhook or the object sharing. Before, it
  waited until all inputs had died, and the health check kept saying healthy
  while one inbox was never processed again. The log line names the threads
  (`threads`).
- When several scanner or Paperless files are processed at once, an error
  that escaped (for example a read-only share when moving a file to
  `failed/`) is logged as `inbox poll failed` with the file; before, it was
  dropped without a line.
- When ocrmypdf runs into `OCRMYPDF_FILE_TIMEOUT_MINUTES`, its worker
  processes and the programs they started are stopped as well, before the
  next mode starts. Before, they could keep running and use memory twice.
- A wrong or missing setting now stops the container with one message
  (`ERROR: MISTRAL_API_KEY is not set; …`) instead of leaving it `running`
  and logging `config_invalid` every second. The check runs in the init
  step.
- After a changed `PUID`/`PGID`, or a `/config` restored from another host,
  everything below `/config` is handed over to the service user at start.
  Before, the service could not read its own files; with the API on it
  crashed at start in a loop. When nothing changed, the start only looks
  for files with another owner.

## [1.9.1] - 2026-11-08

### Changed
- Log times are in the container's time zone (`TZ`) with their offset, as
  in the other images; UTC still prints as `Z`.
- A bad setting is logged as a JSON line, event `config_invalid` with the
  `reason`, instead of a plain `configuration error:` line.
- `WORK_RETENTION_DAYS` must be a whole number of days, 0 or more; other
  values stop the container with `config_invalid` instead of being rounded
  or treated as 0.
- The example compose file uses the published image; building from the
  checkout is the commented alternative.

### Docs
- README: supported architectures and image tags.

## [1.9.0] - 2026-11-08

### Added
- **HTTP API** (`API_ENABLED=true`, port 8080): other programs send a PDF or
  an image and fetch a searchable PDF plus the text per page. Jobs are
  queued, survive a restart, can report to a `callback_url`, and are removed
  after `API_RESULT_HOURS` (24). Every program has its own token
  (`scanbutler token add|list|remove`), stored only as a hash, and sees only
  its own jobs. See README > HTTP API.
- **Handwriting in the text layer** of API results: Mistral OCR reads the
  same page image as Tesseract, and every line Tesseract misread gets
  Mistral's reading in its place; lines Tesseract missed are added where
  they belong.

## [1.8.3] - 2026-11-07

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `zlib1g` 1:1.3.dfsg+really1.3.1-1+deb13u1

## [1.8.2] - 2026-11-06

### Changed
- A start-up step that fails now stops the container instead of leaving it
  running half set up, as in the other images.

## [1.8.1] - 2026-11-05

### Changed
- The default chat model for splitting and naming is now Mistral Large 4
  (`mistral-large-4-0`) with `MISTRAL_REASONING_EFFORT=low`; it was
  `mistral-large-latest`, which still points to Mistral Large 3, retired on
  2027-04-30. Large 4 reasons before it answers: a request takes 10 to 20
  seconds instead of 1 to 2, and the chat model costs about three times as
  much. Its rate limits are far higher, so `MISTRAL_MAX_RPS` and
  `LLM_CONCURRENCY` can be raised. An explicitly set `MISTRAL_LLM_MODEL`
  keeps working as before.

## [1.8.0] - 2026-11-04

### Added
- `MISTRAL_REASONING_EFFORT` for reasoning models such as Mistral Large 4.
  `low` is enough for splitting and naming and, in a test stack, took half
  the time of the model's default. Unset, nothing is sent, as Mistral Large 3
  rejects the parameter.

### Fixed
- Splitting and naming also work with reasoning models such as Mistral Large
  4, which reject a temperature of 0 unless `top_p` is 1.
  `mistral-large-latest` still points to Mistral Large 3, so the default is
  unaffected for now; Mistral retires Large 3 on 2027-04-30.

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `apt-utils` 3.0.4
  - `apt` 3.0.4
  - `libapt-pkg7.0` 3.0.4

## [1.7.5] - 2026-10-31

### Changed
- Updated dependencies:
  - linuxserver/baseimage-debian from `0429544` to `ffd2425`

## [1.7.4] - 2026-10-24

### Changed
- Updated dependencies:
  - linuxserver/baseimage-debian from `c12aa85` to `0429544`

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `libbrotli1` 1.1.0-2+deb13u1 (CVE-2026-111497)
  - `libunbound8` 1.26.2-0+deb13u1

## [1.7.3] - 2026-10-22

### Security
- Pillow 13.0.0 (was 12.3.0), which fixes 24 vulnerabilities in image
  decoding.
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `ca-certificates` 20250419+deb13u1

## [1.7.2] - 2026-10-20

### Security
- The Mistral API key and the Paperless token are left out of the
  settings' text form, so a traceback or a debug line that shows the
  settings can't carry them. Nothing logged them so far.

## [1.7.1] - 2026-10-19

### Fixed
- With `SCANNER_NAMING=off`, a title changed by hand in `plan.json` is
  cleaned like every other file name before `rebuild` writes it: a `/` or
  `..` in it can no longer place the file outside the output folder.

## [1.7.0] - 2026-10-17

### Added
- `SCANNER_NAMING=off`: scanner files keep their file name and sub-folder
  and only get the Tesseract text layer, without Mistral OCR or a chat
  model. Blank pages are still dropped (`DROP_BLANK_PAGES`).

### Changed
- `MISTRAL_API_KEY` is only required when an enabled input calls Mistral:
  the stacks, a scanner that names files, or a Paperless input with
  `TEXT_SOURCE=mistral`. With the stacks off and `SCANNER_NAMING=off`, the
  container runs without a key; the error names the inputs that need it.

## [1.6.2] - 2026-10-17

### Changed
- The image is built on the current `baseimage-debian` (trixie) release,
  with the latest Debian package updates.
- `pikepdf` 10.17.0 (was 10.16.0).

## [1.6.1] - 2026-10-12

### Changed
- The image is built on the current `baseimage-debian` (trixie) release,
  with the latest Debian package updates.
- `pypdfium2` 5.14.0 (was 5.13.0).

## [1.6.0] - 2026-10-06

### Added
- **Duplicates get their own folder.** Files the Paperless inputs don't
  upload because Paperless already has them move to `failed/duplicates/`
  instead of `failed/`, without an `.error.txt` and without a traceback in
  the log. The log line `duplicate` names the existing Paperless document
  (`document`) and whether the upload register or Paperless itself noticed
  (`found_by`: `ledger` or `paperless`). `failed/` keeps only real failures.
- The queue webhook reports `duplicates`, in total and per input. `failed`
  no longer counts them.

To sort duplicates that are already in `failed/`, move the PDFs back into
the input's `inbox/` and delete their `.error.txt`. Files in the upload
register are recognised before any OCR or upload, so this costs nothing.

## [1.5.1] - 2026-10-04

### Fixed
- One object Paperless won't make ownerless, usually because an ownerless
  one with the same name exists, no longer stops the whole kind from being
  shared (`HTTP 400: Error performing bulk permissions edit`). The others
  are shared one by one, and the clashing one is logged once as
  `… not shared`, with its `id` and `same_name_as`.

## [1.5.0] - 2026-10-04

### Added
- **Shared correspondents and document types.**
  `PAPERLESS_SHARE_CORRESPONDENTS=true` and
  `PAPERLESS_SHARE_DOCUMENT_TYPES=true` keep them ownerless, as
  `PAPERLESS_SHARE_TAGS` does for tags, in the same check every
  `PAPERLESS_SHARE_TAGS_MINUTES`. All users then see the same ones. Shared
  correspondents show every user who writes to whom.

### Changed
- If one kind can't be shared (e.g. HTTP 403), the others still are, and
  each kind logs its own `… could not be shared` once.
- The startup lines say `sharing paperless objects` with the kinds, and
  `starting` has `paperless_share` (a list) instead of
  `paperless_share_tags`.

## [1.4.2] - 2026-10-04

### Fixed
- An empty PDF (0 bytes) in an inbox waited forever without a word in the
  log, while the queue webhook counted it. After 10 minutes unchanged it
  now moves to `failed/`, with `empty file (0 bytes)` in its `.error.txt`.
  As a pause probe, it no longer ends a Mistral pause.

### Added
- A file still waiting after 10 minutes is named once in the log:
  `file still waiting`, with its size and the reason (`empty`,
  `still changing`, `incomplete`). A file that keeps changing, such as a
  stuck copy, is only named, never moved.

## [1.4.1] - 2026-10-04

### Fixed
- Scans with fax images (CCITT) that have no decode parameters no longer
  fail with `/CCITTFaxDecode without /DecodeParms`. Such images are valid
  PDF, but ocrmypdf's check of its own output refuses them and exits with
  code 4 although the searchable file is complete. When the input already
  has exactly these problems, the output is kept, and `text layer done` is
  logged as a warning with `input_streams_unreadable`. Any other problem
  still fails as before.

## [1.4.0] - 2026-10-04

### Changed
- Every log line written while a file is being worked on names it in
  `source`, including lines that had no file so far: `batch submitted`,
  `batch waiting`, `api retry`, `ocr chunk done`, `naming documents` and
  others. With several files in progress, each line now says which file it
  belongs to.
- The container log starts with a TomJoad Images banner instead of the
  base image's "custom build" one.

## [1.3.1] - 2026-10-04

- OCR no longer fails with `Permission denied: '/root/.fonts'` on pages
  that need a system font. The watcher, and `docker exec … scanbutler`,
  ran as `abc` with root's home folder, which `abc` may not read; their
  home is now `/config`.

## [1.3.0] - 2026-10-04

### Added
- **Shared Paperless tags.** With `PAPERLESS_SHARE_TAGS=true`, every tag
  that has an owner loses it, checked every `PAPERLESS_SHARE_TAGS_MINUTES`
  (default 1). On an instance with several users, everyone then sees the
  tags that others or an AI tagger created. Tags named in
  `PAPERLESS_SHARE_TAGS_READONLY` keep their owner and become visible, but
  not changeable, for everyone else. Needs a token that may change other
  users' tags.
- **A second Paperless input.** `PAPERLESS_2_TOKEN` enables
  `paperless-2/inbox/`, which uploads with that token, so its documents
  belong to a second Paperless user. By default it uploads to the same
  instance; `PAPERLESS_2_URL`, `PAPERLESS_2_DIR`, `PAPERLESS_2_TAGS` and
  `PAPERLESS_2_TEXT_SOURCE` work as for the first input. The queue webhook
  reports it as `paperless-2`, and `scanbutler process --profile paperless-2`
  works.

### Changed
- A rejected Paperless token names the setting to check
  (`PAPERLESS_TOKEN` or `PAPERLESS_2_TOKEN`).

## [1.2.0] - 2026-10-03

### Added
- **More OCR languages.** Every language in `OCRMYPDF_LANGUAGES` that isn't
  built in (`deu`, `eng`, `osd`) is downloaded at startup from
  tessdata_best `4.1.0`, checked against SHA-256 checksums shipped in the
  image, and kept in `/config/tessdata`, so it is downloaded only once and
  survives image updates. Example: `OCRMYPDF_LANGUAGES=deu+eng+fra`.
- A misspelt language code stops the container with a hint, e.g.
  `unknown language 'ger' (did you mean 'deu'?)`.
- Without internet access, a language that can't be downloaded is left out
  with a warning instead of stopping the container.
- The log reports the languages in use (`languages ready`), and which were
  downloaded, cached or left out.
- `TESSDATA_URL` points the download at a mirror.
- The Unraid template shows `OCRMYPDF_LANGUAGES`.

## [1.1.0] - 2026-10-03

### Added
- **`WORK_RETENTION_DAYS`** (default 30): the work folder of a processed
  file is deleted that many days after it was finished. Each one holds a
  searchable copy of its input and the full OCR text, so without cleanup the
  work folder grew as fast as the archive. Until then, `rebuild` can re-cut
  the file; a `rebuild` restarts the count. Folders of failed or interrupted
  files, a file being processed, the Paperless upload ledger and temporary
  files are never touched. `0` keeps everything. The cleanup runs at start
  and every six hours, and logs `work folders cleaned` with the space freed.

## [1.0.0] - 2026-10-03

First stable release. Settings, folder layout, file naming, `plan.json` and
the webhook payload are now stable, see the versioning note above. Install
it fresh from the Unraid template or `docker-compose.yml`.

### Highlights
- Three inputs: **stacks** split large scans into documents by content,
  **scanner** names and OCRs single files, **Paperless** adds the text layer
  and uploads to Paperless-ngx.
- Scanner and Paperless files go ahead of stacks, for OCR jobs and for
  Mistral requests; OCR adapts to the container's memory and CPU limits.
- **linuxserver.io conventions:** built on their Debian 13 base with
  s6-overlay; `PUID`, `PGID`, `UMASK` and `TZ`; the work folder at `/config`,
  temporary page images in `/config/tmp`; `docker exec ... scanbutler` runs
  as the `abc` user; docker mods work as usual.
- If the input folders can't be created (wrong `PUID`/`PGID`), the log says
  so with the IDs in use, and the watcher retries every minute.
- Issue templates for bug reports and feature requests. They ask for log
  lines and settings, never for documents.
- The Unraid template carries its `TemplateURL`, so Unraid picks up template
  changes.

### Security
- The base image is pinned by digest and gets Debian's latest security
  updates at build time. The final image contains no pip. At release, no
  known vulnerability in the image had a fix available.
- Ghostscript downsampling has the same time limit as ocrmypdf
  (`OCRMYPDF_FILE_TIMEOUT_MINUTES`).
- Invisible Unicode format characters (such as U+202E, right-to-left
  override) are removed from generated file names, so a name can't display
  differently from what it is.
- Request URLs, including the webhook URL, never reach the log, also with
  `LOG_LEVEL=DEBUG`.
- Images for `linux/amd64` and `linux/arm64`, signed with cosign, with SBOM
  and provenance. GitHub Actions are pinned to commit SHAs.

## 0.x pre-releases

Versions before 1.0 were pre-releases under the name `scan-stack-splitter`.
They are listed for reference only.

## [0.13.0] - 2026-10-03

Test build for 1.0.0. Everything in it is part of 1.0.0, see there.

### Changed
- Renamed to Scanbutler: the Python package, the container command
  (`stacksplit` → `scanbutler`), the image `ghcr.io/tom-joad/scanbutler`,
  the Unraid template and its default folders. Settings and folder layout
  are unchanged.
- Built on linuxserver.io's Debian 13 base with s6-overlay: `PUID`, `PGID`,
  `UMASK` and `TZ` instead of `--user`, the work folder at `/config`,
  temporary page images in `/config/tmp`. The watcher and commands run with
  `docker exec` run as `abc`.
- Input folders that Docker created as root are handed to `abc`; a folder
  the watcher can't create is reported with the IDs in use and retried.

### Fixed
- Invisible Unicode format characters are dropped from generated file
  names.

### Security
- The base image is pinned by digest, and packages are upgraded at build
  time. pip is removed from the final image.
- Ghostscript downsampling has a time limit.
- httpcore stays quiet even with `LOG_LEVEL=DEBUG`, so the webhook URL is
  never logged.

## [0.12.0] - 2026-10-03

### Changed
- **Scanner and Paperless files go ahead of stacks.** The OCR jobs are one
  shared budget without fixed shares: a file gets one job per page, as many
  as are free, and waiting scanner and Paperless files are served first.
  Before, they had one job each, however many were idle.
- Stacks get their text layer in pieces of 20 pages, so a scan waits for one
  piece at most while a long stack runs. Finished pieces survive a restart.
- Requests to Mistral for scanner and Paperless files take the next free
  slot of `MISTRAL_MAX_RPS`, ahead of waiting stack requests.
- The scanner and Paperless inputs work on several files at once. The queue
  webhook's `processing` can therefore be more than 1.
- The startup log shows `ocr_priority` instead of the fixed `ocr_jobs` shares.

### Fixed
- A PDF still being written is no longer processed and moved to `failed/`.
  A ScanSnap pausing for more than `STABLE_SECONDS` while writing a stack
  left a cut-off file, which failed with `InputFileError`. Now a file is
  only picked up once it ends in `%%EOF`, and a file that changes while it
  is processed stays in the inbox for the next round. A PDF that stays
  incomplete for 10 minutes is processed anyway and fails with a clear
  message.

### Docs
- A note on Fujitsu/Ricoh ScanSnap scanners: scanning straight to a network
  folder, they save image-only PDFs, and the scanner input makes them
  searchable without a PC.

## [0.11.1] - 2026-10-03

### Fixed
- `OCRMYPDF_JOBS=auto` now respects Docker's `--cpus` and `--cpuset-cpus`
  limits. Before, it counted every core of the host. A container limited to
  2 CPUs on a 12-core host would have started up to 12 parallel OCR pages.
  The startup log now also shows the CPUs it found.

### Docs
- Sizing rule: full speed needs about 1 GB + 0.75 GB × CPU cores. More memory
  brings no further gain.

## [0.11.0] - 2026-10-03

### Added
- `OCRMYPDF_MAX_IMAGE_DPI` (default 600): images sharper than this are
  downsampled with Ghostscript before OCR. ocrmypdf rasterizes a page at its
  sharpest image's resolution. A 1550-dpi logo made a 230-megapixel page.
  Now the page stays at about 35 megapixels, and even the full scan mode
  handles it.
- `OCRMYPDF_JOBS=auto` (new default): the number of parallel OCR pages
  follows the container's memory limit: 1 GB base plus 0.75 GB per page, at
  most one per CPU core. All inputs share one job budget, and a run that
  doesn't fit waits. Less memory means slower processing, not failure.
- README section *System requirements*: 1 GB minimum, 4 GB recommended,
  with measurements and notes for Synology and similar NAS systems.

### Changed
- The Unraid template limits the container to 4 GB (`--memory=4g`).
  `docker-compose.yml` sets `mem_limit: 4g` and keeps temporary files on
  disk instead of in a RAM-backed `/tmp`.

## [0.10.0] - 2026-10-03

### Added
- Limits for the text layer, so one odd page can't exhaust the server:
  - `OCRMYPDF_MAX_OCR_MPIXELS` (default 50): images sent to Tesseract are
    capped at this size.
  - `OCRMYPDF_PAGE_TIMEOUT` (300 s): time limit per page.
  - `OCRMYPDF_FILE_TIMEOUT_MINUTES` (120): time limit per ocrmypdf run.
  - `OCRMYPDF_SKIP_BIG_MPIXELS` (200): applies in the last-resort mode only.

  In a 2 GB container, an A4 page holding a 1550-dpi colour image now falls
  back from scan to redo mode and still gets its text. Before, it failed
  with the same error as on the NAS.

## [0.9.1] - 2026-10-03

### Fixed
- A born-digital bank statement made unpaper run out of memory. ocrmypdf
  had rasterized a page at about 1550 dpi because of a high-resolution logo,
  and the kernel killed unpaper. Two changes follow from it:
  - Tagged PDFs, which carry a structure tree, are now kept as they are and
    not re-OCR'd at all.
  - `--redo-ocr` no longer cleans images; cleaning stays with pure scans.

## [0.9.0] - 2026-10-03

### Changed
- The text layer mode now depends on the file. Pure scans keep the full
  treatment: forced OCR, deskew, clean, 300 dpi. PDFs that already contain
  text use `--redo-ocr`, which replaces old OCR but keeps real digital text.
  Born-digital PDFs, such as bank statements, are no longer rasterized. A test
  file shrank instead of growing many times over.

### Fixed
- When a text layer mode fails, simpler modes are tried before the file
  counts as failed.
- ocrmypdf's actual error message now reaches the log and `.error.txt`.
  Before, it was suppressed by `--quiet`, so a failure showed only as
  `SubprocessOutputError`.

## [0.8.0] - 2026-10-03

### Added
- `PAPERLESS_TEXT_SOURCE=mistral`: the Paperless input reads each file with
  Mistral OCR before the upload. Right after the document is created, its
  content in Paperless is replaced with Mistral's Markdown text, so tables
  keep their structure. The PDF's text layer stays Tesseract's. The default
  stays `tesseract`.

### Changed
- The Paperless input obeys the Mistral pause only when it uses Mistral.

## [0.7.0] - 2026-10-03

### Added
- Optional Paperless-ngx input (`PAPERLESS_URL`, `PAPERLESS_TOKEN`,
  `PAPERLESS_DIR`, `PAPERLESS_TAGS`, `PAPERLESS_MAX_WAIT_MINUTES`). Files in
  `paperless/inbox/` get the Tesseract text layer and are uploaded to
  Paperless. Paperless, or an AI tagger, names and tags them.
  - A file counts as done only once Paperless confirms the new document.
  - If Paperless is unreachable, files wait in the inbox.
  - A rejected document goes to `failed/` with Paperless's message.
  - A register of uploaded originals stops the same scan from being uploaded
    twice.
  - Supports the task formats of Paperless-ngx 2 and 3.
- `stacksplit process --profile paperless`.
- The Unraid template has a Paperless path and settings.

## [0.6.0] - 2026-10-02

### Added
- `STACKS_TEXT_SOURCE` and `SCANNER_TEXT_SOURCE` (`mistral` or `tesseract`).
  With `tesseract`, splitting and naming read the Tesseract text layer
  instead of Mistral OCR: no OCR cost and no batch waiting time. The README
  compares both on a test stack.

### Changed
- Scanner files now use `tesseract` by default. In the comparison, naming
  was no worse, and scans reach the output about a minute sooner at no OCR
  cost. If `OCRMYPDF_ENABLED=false`, the scanner falls back to `mistral`.
  Stacks keep `mistral`, which split noticeably better.

## [0.5.0] - 2026-10-02

First public release.

### Added
- `stacksplit --version`; the version is also logged at startup.
- `CHANGELOG.md`, `SECURITY.md` and Dependabot configuration.

### Changed
- Documentation rewritten for publication: quick start, full configuration
  reference, cost and privacy notes, disclaimer.
- The Unraid template and guide describe updating an existing container.

## [0.4.0] - 2026-10-02

### Added
- Processing pauses when Mistral refuses the account, for example because the
  spending limit is reached or the key is rejected (HTTP 401/402/403, or a
  429 that is not the ordinary rate limit). Files stay in their inboxes, and
  one file is retried as a probe every `PAUSE_RETRY_MINUTES` (new setting,
  default 30).
- The queue webhook payload always carries `paused`, `pause_reason` and
  `paused_since`.

## [0.3.1] - 2026-10-02

### Changed
- Every webhook send and failure is logged. Errors are logged with their
  text, but never with the webhook URL, whose id is the only secret. An
  unchanged error is repeated at most once per heartbeat interval.

## [0.3.0] - 2026-10-02

### Added
- Queue webhook (`QUEUE_WEBHOOK_URL`). It sends waiting, processing and
  failed counts, in total and per input, on every change plus a heartbeat.
  The README includes a Home Assistant sensor setup.

## [0.2.0] - 2026-10-02

### Added
- Scanner input: files from a document scanner get OCR and naming, one
  document per file, with no splitting.

### Changed
- Inputs now live in `stacks/` and `scanner/`, each with its own `inbox/`,
  `output/`, `archive/` and `failed/` folders and its own worker. On Unraid,
  the single Documents path is replaced by the Stacks and Scanner paths.

## [0.1.0] - 2026-10-02

### Added
- Splitting of scanned stacks into documents by content, using Mistral OCR
  and a Mistral chat model.
- Naming by topic and date.
- A fresh Tesseract text layer with `tessdata_best` models.
- Batch OCR at half price.
- Blank-page detection from ink coverage.
- Review files and hand-editable split plans with `stacksplit rebuild`.
- Request throttling and an Unraid template.

[2.8.2]: https://github.com/Tom-Joad/documentbutler/compare/v2.8.1...v2.8.2
[2.8.1]: https://github.com/Tom-Joad/documentbutler/compare/v2.8.0...v2.8.1
[2.8.0]: https://github.com/Tom-Joad/documentbutler/compare/v2.7.0...v2.8.0
[2.7.0]: https://github.com/Tom-Joad/scanbutler/compare/v2.6.4...v2.7.0
[2.6.4]: https://github.com/Tom-Joad/scanbutler/compare/v2.6.3...v2.6.4
[2.6.3]: https://github.com/Tom-Joad/scanbutler/compare/v2.6.2...v2.6.3
[2.6.2]: https://github.com/Tom-Joad/scanbutler/compare/v2.6.1...v2.6.2
[2.6.1]: https://github.com/Tom-Joad/scanbutler/compare/v2.6.0...v2.6.1
[2.6.0]: https://github.com/Tom-Joad/scanbutler/compare/v2.5.0...v2.6.0
[2.5.0]: https://github.com/Tom-Joad/scanbutler/compare/v2.4.0...v2.5.0
[2.4.0]: https://github.com/Tom-Joad/scanbutler/compare/v2.3.0...v2.4.0
[2.3.0]: https://github.com/Tom-Joad/scanbutler/compare/v2.2.1...v2.3.0
[2.2.1]: https://github.com/Tom-Joad/scanbutler/compare/v2.2.0...v2.2.1
[2.2.0]: https://github.com/Tom-Joad/scanbutler/compare/v2.1.3...v2.2.0
[2.1.3]: https://github.com/Tom-Joad/scanbutler/compare/v2.1.2...v2.1.3
[2.1.2]: https://github.com/Tom-Joad/scanbutler/compare/v2.1.1...v2.1.2
[2.1.1]: https://github.com/Tom-Joad/scanbutler/compare/v2.1.0...v2.1.1
[2.1.0]: https://github.com/Tom-Joad/scanbutler/compare/v2.0.0...v2.1.0
[2.0.0]: https://github.com/Tom-Joad/scanbutler/compare/v1.11.0...v2.0.0
[1.11.0]: https://github.com/Tom-Joad/scanbutler/compare/v1.10.4...v1.11.0
[1.10.4]: https://github.com/Tom-Joad/scanbutler/compare/v1.10.3...v1.10.4
[1.10.3]: https://github.com/Tom-Joad/scanbutler/compare/v1.10.2...v1.10.3
[1.10.2]: https://github.com/Tom-Joad/scanbutler/compare/v1.10.1...v1.10.2
[1.10.1]: https://github.com/Tom-Joad/scanbutler/compare/v1.10.0...v1.10.1
[1.10.0]: https://github.com/Tom-Joad/scanbutler/compare/v1.9.8...v1.10.0
[1.9.8]: https://github.com/Tom-Joad/scanbutler/compare/v1.9.7...v1.9.8
[1.9.7]: https://github.com/Tom-Joad/scanbutler/compare/v1.9.6...v1.9.7
[1.9.6]: https://github.com/Tom-Joad/scanbutler/compare/v1.9.5...v1.9.6
[1.9.5]: https://github.com/Tom-Joad/scanbutler/compare/v1.9.4...v1.9.5
[1.9.4]: https://github.com/Tom-Joad/scanbutler/compare/v1.9.3...v1.9.4
[1.9.3]: https://github.com/Tom-Joad/scanbutler/compare/v1.9.2...v1.9.3
[1.9.2]: https://github.com/Tom-Joad/scanbutler/compare/v1.9.1...v1.9.2
[1.9.1]: https://github.com/Tom-Joad/scanbutler/compare/v1.9.0...v1.9.1
[1.9.0]: https://github.com/Tom-Joad/scanbutler/compare/v1.8.3...v1.9.0
[1.8.3]: https://github.com/Tom-Joad/scanbutler/compare/v1.8.2...v1.8.3
[1.8.2]: https://github.com/Tom-Joad/scanbutler/compare/v1.8.1...v1.8.2
[1.8.1]: https://github.com/Tom-Joad/scanbutler/compare/v1.8.0...v1.8.1
[1.8.0]: https://github.com/Tom-Joad/scanbutler/compare/v1.7.5...v1.8.0
[1.7.5]: https://github.com/Tom-Joad/scanbutler/compare/v1.7.4...v1.7.5
[1.7.4]: https://github.com/Tom-Joad/scanbutler/compare/v1.7.3...v1.7.4
[1.7.3]: https://github.com/Tom-Joad/scanbutler/compare/v1.7.2...v1.7.3
[1.7.2]: https://github.com/Tom-Joad/scanbutler/compare/v1.7.1...v1.7.2
[1.7.1]: https://github.com/Tom-Joad/scanbutler/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/Tom-Joad/scanbutler/compare/v1.6.2...v1.7.0
[1.6.2]: https://github.com/Tom-Joad/scanbutler/compare/v1.6.1...v1.6.2
[1.6.1]: https://github.com/Tom-Joad/scanbutler/compare/v1.6.0...v1.6.1
[1.6.0]: https://github.com/Tom-Joad/scanbutler/compare/v1.5.1...v1.6.0
[1.5.1]: https://github.com/Tom-Joad/scanbutler/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/Tom-Joad/scanbutler/compare/v1.4.2...v1.5.0
[1.4.2]: https://github.com/Tom-Joad/scanbutler/compare/v1.4.1...v1.4.2
[1.4.1]: https://github.com/Tom-Joad/scanbutler/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/Tom-Joad/scanbutler/compare/v1.3.1...v1.4.0
[1.3.1]: https://github.com/Tom-Joad/scanbutler/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/Tom-Joad/scanbutler/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/Tom-Joad/scanbutler/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/Tom-Joad/scanbutler/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.13.0...v1.0.0
[0.13.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.11.1...v0.12.0
[0.11.1]: https://github.com/Tom-Joad/scanbutler/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.9.1...v0.10.0
[0.9.1]: https://github.com/Tom-Joad/scanbutler/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/Tom-Joad/scanbutler/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Tom-Joad/scanbutler/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Tom-Joad/scanbutler/releases/tag/v0.1.0
