# Running Documentbutler on Unraid

The container runs permanently. With `PAPERLESS_URL` and a token set, it uploads
what lands in the Paperless inbox: scans, mail attachments and uploads. With
`PAPERLESS_2_TOKEN` there is a second inbox for a second Paperless user. The
scanner and stacks inboxes work without Paperless. A web interface on the *API
port* (8484) shows the queue, pauses and failed files; the container log has the
details.

## Install

1. **Add the template.** In the Unraid web UI, open the **Apps** tab
   (Community Applications), search for `documentbutler` and click **Install**.
   Alternatively, copy `documentbutler.xml` to
   `/boot/config/plugins/dockerMan/templates-user/` on the flash drive, then
   go to **Docker → Add Container** and pick `documentbutler` from the template
   dropdown.

2. **Fill in the settings.**

   | Setting | Value |
   |---|---|
   | Paperless | optional, e.g. `/mnt/user/<share>/scanbutler/paperless` |
   | `PAPERLESS_URL`, `PAPERLESS_TOKEN` | optional, enable the Paperless input; see below |
   | Scanner | e.g. `/mnt/user/<share>/scanbutler/scanner` |
   | Stacks | e.g. `/mnt/user/<share>/scanbutler/stacks` |
   | Config | `/mnt/user/appdata/scanbutler` |
   | `PUID`, `PGID` | `99`, `100` (nobody:users, like Unraid's shares) |
   | `ANTHROPIC_API_KEY` | your key for Claude (masked in the UI); not needed for OCR only (`STACKS_ENABLED=false`, added as a variable, and `SCANNER_NAMING=off`). A container created from an older template has `STACKS_TEXT_SOURCE=mistral` (advanced view): set it to `claude` or empty. With both keys set, `LLM_PROVIDER` and the text sources must say which provider does what; see [Choosing a provider](../README.md#choosing-a-provider) |
   | `MISTRAL_API_KEY` | advanced view, instead of the Anthropic key, for Mistral; `MISTRAL_LLM_MODEL` and `MISTRAL_MAX_RPS` are next to it |
   | `ANTHROPIC_MAX_RPS` | a little below your account's requests-per-second limit (Claude Console, Limits) |
   | `TITLE_LANGUAGE` | e.g. `English`; leave empty to use each document's language |
   | `NO_DATE_LABEL` | the word used when a document has no date, e.g. `undated` |
   | `OCRMYPDF_LANGUAGES` | `deu+eng`; add e.g. `+fra` for French, downloaded once at startup |
   | `OCRMYPDF_JOBS` | `auto`: follows the memory limit (`--memory=4g` in *Extra Parameters*) |
   | `QUEUE_WEBHOOK_URL` | optional, e.g. a Home Assistant webhook; see the [main README](../README.md#queue-webhook-home-assistant) |

   The advanced view has the remaining settings, among them `UMASK` (`002`:
   new files are writable for the `users` group). Don't add `--init` or
   `--user` to *Extra Parameters*: the image uses linuxserver.io's init
   system, which sets the user from `PUID`/`PGID` itself.

3. **Apply.** On first start, the container creates `inbox/`, `output/`,
   `archive/` and `failed/` under both Stacks and Scanner. The log shows
   `watching inbox` once for each.

If you run a private build of the image, Unraid needs a one-time
`docker login ghcr.io` before the first pull. Log in with a personal access
token that has the `read:packages` scope.

## Use

### Paperless

- With `PAPERLESS_URL` and `PAPERLESS_TOKEN` set, files in `paperless/inbox/`
  get the text layer and are uploaded to Paperless-ngx. Paperless, or an AI tagger
  such as [Zettelrobbe](https://github.com/admonstrator/zettelrobbe), does the
  naming and tagging.
- Clearly empty pages are left out of the upload; the original in
  `paperless/archive/` keeps them. `DROP_BLANK_PAGES=false` (advanced view)
  switches that off.
- `PAPERLESS_URL` must be reachable from inside the container. For a
  Paperless container on the same server, that is usually
  `http://<server-ip>:8000`. `localhost` does not work, because it would
  point at this container itself.
- Create the token in Paperless under *My Profile → API Auth Token*, for the
  user that should own the documents.
- With `PAPERLESS_TEXT_SOURCE=mistral` or `claude`, the document's content
  in Paperless comes from that provider's OCR. Tables then keep their columns
  as Markdown. Per 1,000 pages it costs about $1 with Mistral or $0.35 with
  Claude (prices as of 2026-12-03), and each file waits a minute or a few
  for the batch job.
- If Paperless is down, files wait in the inbox and are retried every 5
  minutes. A file that Paperless already has is not uploaded again; it
  moves to `failed/duplicates/`, and the log line `duplicate` names the
  Paperless document.
- For a second Paperless user, set `PAPERLESS_2_TOKEN` and the *Paperless 2*
  path in the advanced view. Files there are uploaded as that user and
  belong to them. See *A second Paperless user* in the project README.
- `PAPERLESS_SHARE_TAGS=true`, `PAPERLESS_SHARE_CORRESPONDENTS=true` and
  `PAPERLESS_SHARE_DOCUMENT_TYPES=true` make every tag, correspondent or
  document type ownerless, so that all Paperless users see the same ones.
  They need a superuser token. See *Shared tags, correspondents and
  document types* in the project README.

### Mailboxes, cloud folders and uploads

- The web interface's **Upload** page puts files into an input's inbox.
- On its **Sources** page the admin adds mail accounts and cloud folders.
  Their passwords are kept in plain text in the Config folder
  (`ingress/accounts.json`), so protect its backups. See *Mailboxes and cloud
  folders* in the [main README](../README.md#mailboxes-and-cloud-folders).

### Web interface

- Create the first user: open the container's console (or the Unraid terminal)
  and run `docker exec -it documentbutler documentbutler user add <name>`. The
  password is asked twice.
- Click the container's icon and choose **WebUI**, or open
  `http://<server-ip>:8484`, and log in.
- Over plain http the password crosses your network unencrypted. Behind an
  HTTPS reverse proxy, set `WEB_PUBLIC_URL` to its address to use passkeys.
  See *Web interface* in the project README, also for a forgotten password
  (`documentbutler user reset <name>`).
- **Settings** changes most settings in the browser. A template field with a
  value wins and locks that setting on the page; clear the field under
  **Edit** to manage it on the page. A container installed before 2.3.0
  still has values in fields such as the model names: clear the ones you
  want to set on the page. Unraid puts a field's default back when its
  value is empty, so clear the default too (click **Edit** next to the
  field) or remove the field. See *Settings page* in the project README.

### Scanner

- Set the scanner to save **PDF** files to a network folder, and point it at
  the SMB path of `scanner/inbox/`. The scanner's own text recognition can stay
  off, because every file gets a fresh OCR pass here.
- Each file becomes one document in `scanner/output/`, named by its content.
  It is never split, but blank pages are dropped. The original moves to
  `scanner/archive/`.
- By default, scanner files are named from the Tesseract text layer, without
  cloud OCR. That takes no batch wait and costs nothing. For handwriting or
  poor scans, set `SCANNER_TEXT_SOURCE=mistral` or `claude`.
- The SMB user the scanner logs in with needs write access to
  `scanner/inbox/`. The container reads and moves the files as
  `nobody:users`.

### Stacks

- Copy a scanned stack into `stacks/inbox/`, or into a sub-folder such as
  `stacks/inbox/Household/stack-01.pdf`. It is picked up once it has stopped
  growing for 60 seconds, so copying over SMB is safe.
- The documents appear in `stacks/output/Household/`. The original moves to
  `stacks/archive/Household/`.
- Each stack gets a folder under Config, `stacks/Household/stack-01-<hash>/`.
  Its `review.md` lists every document and flags uncertain splits.
- To correct a split, edit `plan.json` in that folder, then run:

  ```bash
  docker exec documentbutler documentbutler rebuild "stacks/Household/stack-01-<hash>"
  ```

### HTTP API

- Set `API_ENABLED=true`. Other programs on your network then reach the API
  at `http://<server-ip>:8484` (the *API port*).
- Each program needs a token. Open the container's console (or the Unraid
  terminal) and run
  `docker exec documentbutler documentbutler token add <program>`. The token is
  shown once; copy it into the program's settings.
- The program sends a PDF or a photo and fetches a searchable PDF whose text
  layer also holds handwriting. See *HTTP API* in the project README.

### Failures and pauses

- If a file fails, it moves to the `failed/` folder of its input, next to an
  `.error.txt`. Move it back into `inbox/` to retry; OCR that was already
  paid for is reused.
- If Mistral or Anthropic refuses the account, the inputs using that provider
  pause. This happens, for example, when the spending limit is reached or the
  key is rejected. The files stay in the inbox, and one file is retried every
  30 minutes. See the [main
  README](../README.md#spending-limit-and-paused-processing).

## Updating

New versions are published as `ghcr.io/tom-joad/documentbutler:latest`.
**Check for Updates** on the Docker page pulls them. A container you created
earlier keeps its settings, so settings added to the template later do not
appear on their own. Add them with **Add another Path, Port, Variable**; the
[changelog](../CHANGELOG.md) names new settings.

## Notes

- The template limits the container to 4 GB (`--memory=4g` in *Extra
  Parameters*), and OCR adapts to that limit. 1 GB is the tested minimum: it is
  slower, but it doesn't fail. For full speed, allow about 1 GB + 0.75 GB per
  CPU core, for example 5.5 GB on a 6-core server. More than that brings no
  further gain. See the main README under [System
  requirements](../README.md#system-requirements).

- Documentbutler runs as `PUID`/`PGID`, by default `nobody:users` (99:100) like
  Unraid's shares, with `UMASK=002`, so output files can be edited and
  deleted over SMB.
- If the text layer fails, `.error.txt` and the log show ocrmypdf's own
  message. A helper process `died with SIGKILL` means it ran out of memory.
  For errors that look like file-system problems (`Input/output error`,
  missing files), point Config at the pool directly, for example
  `/mnt/cache/appdata/scanbutler` instead of `/mnt/user/...`.
- Temporary page images go to `Config/tmp` on disk, not to RAM. A 500-page
  stack needs a few GB there while it is processed.
- The Config folder holds the full OCR text and a searchable copy of every
  file. A processed file's folder is deleted after `WORK_RETENTION_DAYS`
  (30 days); until then, `rebuild` can re-cut it. Folders of failed files
  stay until you delete them.
- Pages are sent to the provider's API. Uploaded batch files are deleted
  from Mistral's storage after each job; Claude batches are deleted at
  Anthropic as soon as their results are fetched. See
  [Privacy](../README.md#privacy) for where each provider processes and
  keeps them.
