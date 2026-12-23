# Documentbutler

[![Build and push image](https://github.com/Tom-Joad/documentbutler/actions/workflows/build-and-push.yml/badge.svg)](https://github.com/Tom-Joad/documentbutler/actions/workflows/build-and-push.yml)
[![Latest release](https://img.shields.io/github/v/release/Tom-Joad/documentbutler)](https://github.com/Tom-Joad/documentbutler/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Gets your paper and your mail into
[Paperless-ngx](https://docs.paperless-ngx.com/). Documentbutler takes scans
from the scanner and PDF attachments from your mailbox, makes them searchable
and uploads them. If you like, it also fills in title, date, tags and
correspondent. It runs as a Docker container and was called Scanbutler until
version 2.7.

**Scan to Paperless.** Let the scanner save to a network folder. Documentbutler
adds a text layer, drops the blank pages and uploads the document:

```
paperless/inbox/scan.pdf  →  text layer  →  Paperless-ngx document #1234
```

A [second inbox](#a-second-paperless-user) uploads for a second Paperless user.
Paperless, or an AI tagger working with it such as
[Zettelrobbe](https://github.com/admonstrator/zettelrobbe), can do the tagging,
or the container [does it itself](#filling-in-title-date-tags-and-more).

**Mail to Paperless.** Pick a [mail folder](#mailboxes-and-cloud-folders), and
the PDF attachments of the mails that arrive there, or that you move there, go to
Paperless. Rules can send them to the second user or skip them. It works with
IMAP, POP, Exchange Online (Microsoft 365), Outlook.com and your own Exchange
server. It only reads: nothing in the mailbox is moved, deleted or marked as
read.

**More ways in.** Files also arrive by [upload in the browser](#upload-page),
with the phone's camera if you want, from cloud folders and [from other
programs](#handing-in-documents). [Ways in](#ways-in) has the list.

Without Paperless, Documentbutler can [name scans by their
content](#scanning-to-a-folder) and save them to a folder. It can also [split a
pile of paper](#splitting-stacks) scanned in one go into its documents.

A [web interface](#web-interface) with a login shows what is waiting and what
failed. Most settings can be changed there.

The text layer comes from [ocrmypdf](https://ocrmypdf.readthedocs.io/) with
Tesseract and costs nothing. Filling in fields, naming and splitting take a
language model: [Claude](https://platform.claude.com/) by default, or
[Mistral](#mistral-not-tested-by-the-maintainer), or [OpenAI and compatible
servers](#openai-and-compatible-servers-not-tested-by-the-maintainer), local
ones included. The provider follows the API key you set; see [Choosing a
provider](#choosing-a-provider).

## Contents

- [Quick start](#quick-start)
- [Ways in](#ways-in)
- [Paperless-ngx input](#paperless-ngx-input)
- [Mailboxes and cloud folders](#mailboxes-and-cloud-folders)
- [Web interface](#web-interface)
- [E-invoices (ZUGFeRD, Factur-X)](#e-invoices-zugferd-factur-x)
- [Scanning to a folder](#scanning-to-a-folder)
- [Splitting stacks](#splitting-stacks)
- [How it works](#how-it-works)
- [Supported architectures and tags](#supported-architectures-and-tags)
- [System requirements](#system-requirements)
- [Configuration](#configuration)
- [Languages](#languages)
- [Choosing a provider](#choosing-a-provider)
- [Choosing the text source](#choosing-the-text-source)
- [OCR only, without an API key](#ocr-only-without-an-api-key)
- [API key check at start](#api-key-check-at-start)
- [Spending limit and paused processing](#spending-limit-and-paused-processing)
- [Rate limits and cost](#rate-limits-and-cost)
- [HTTP API](#http-api)
- [Queue webhook (Home Assistant)](#queue-webhook-home-assistant)
- [Privacy](#privacy)
- [Unraid](#unraid)
- [Upgrading from Scanbutler](#upgrading-from-scanbutler)
- [Upgrading from the previous major version](#upgrading-from-the-previous-major-version)
- [Development](#development)
- [Contributing](#contributing)

## Quick start

You need Docker, the address of your Paperless-ngx and an API token from it
(in Paperless: *My Profile*, *API Auth Token*).

```bash
git clone https://github.com/Tom-Joad/documentbutler.git
cd documentbutler
cp .env.example .env
```

Set these in `.env`, and `DATA_PATH`, `PUID`, `PGID` and `TZ` if needed:

```
PAPERLESS_URL=http://paperless:8000
PAPERLESS_TOKEN=your-paperless-api-token
ANTHROPIC_API_KEY=your-anthropic-api-key
```

The key comes from [Anthropic](https://platform.claude.com/). To go without
one, see [OCR only, without an API key](#ocr-only-without-an-api-key); for
another provider, see [Choosing a provider](#choosing-a-provider). Then start
the container:

```bash
docker compose up -d
docker compose logs -f
```

Now let the scanner save to `data/paperless/inbox/`, or copy a PDF there. It is
picked up once it has not changed for `STABLE_SECONDS` (60 s by default), so
copying a large scan over the network is safe.

For mail, uploads and the settings in the browser, create a user, then open
`http://<server>:8484`:

```bash
docker compose exec documentbutler documentbutler user add anna
```

The first user is the admin and can add a mailbox on the page **Sources**.
Choose a Paperless input as its target there, because a new account skips
everything until it has one; see [Setting up mail accounts and cloud
folders](#setting-up-mail-accounts-and-cloud-folders).

Compose uses the prebuilt image `ghcr.io/tom-joad/documentbutler`; to build it
yourself, see `docker-compose.yml`. Without Compose, the same container
(replace the paths, the user, the address and the keys):

```bash
docker run -d --name documentbutler \
  -e PAPERLESS_URL=http://paperless:8000 \
  -e PAPERLESS_TOKEN=your-paperless-api-token \
  -e ANTHROPIC_API_KEY=your-anthropic-api-key \
  -e PUID=1000 -e PGID=1000 -e TZ=Europe/Berlin \
  -p 8484:8080 \
  -v /path/to/documentbutler/config:/config \
  -v /path/to/documentbutler/data:/data \
  ghcr.io/tom-joad/documentbutler:latest
```

On first start, the container creates this layout under `DATA_PATH`:

```
paperless/    inbox/           archive/  failed/   (only with PAPERLESS_URL set)
paperless-2/  inbox/           archive/  failed/   (only with PAPERLESS_2_TOKEN set)
scanner/      inbox/  output/  archive/  failed/
stacks/       inbox/  output/  archive/  failed/
```

The Paperless inputs put files that Paperless already has into
`failed/duplicates/`, apart from real failures.

Its own data (plans, caches, review files) goes to `CONFIG_PATH`, mounted
at `/config`.

Sub-folders in an inbox are allowed and mirrored in `output/` and `archive/`.

To process a single file once, outside the inboxes:

```bash
docker compose exec documentbutler documentbutler process /data/some.pdf --profile stacks --folder "Household"
```

Commands run with `docker exec` act as the `abc` user, so their files get
the same owner as everything else.

## Ways in

| Way | Goes to | What you need |
|---|---|---|
| Folder: copy a file into `inbox/`, or let the scanner save there | every input | nothing |
| [Mailbox](#mailboxes-and-cloud-folders): PDF attachments, and the mail's text if you want it | Paperless, Scanner | an account on the [Sources page](#setting-up-mail-accounts-and-cloud-folders) |
| [Cloud folder](#mailboxes-and-cloud-folders): Google Drive, Nextcloud, OneDrive | Paperless, Scanner | an account on the [Sources page](#setting-up-mail-accounts-and-cloud-folders) |
| [Upload page](#upload-page), also with a phone's camera | Paperless, Scanner | a user of the web interface |
| [HTTP API](#handing-in-documents) | Paperless, Scanner | `API_ENABLED=true` and a token with a target |

"Paperless" means either Paperless input. Stacks only come through the folder:
that input would split the file. Everything that arrives lands in the input's
`inbox/` and is processed from there like a scan. The API can also
[return a searchable PDF](#http-api) without any of these inputs.

## Paperless-ngx input

Set `PAPERLESS_URL` and `PAPERLESS_TOKEN`, and everything that lands in
`paperless/inbox/` is uploaded to Paperless-ngx: scans, mail attachments and
uploads alike. Title, tags and the like can come from Paperless, from an AI
tagger such as [Zettelrobbe](https://github.com/admonstrator/zettelrobbe), or
from the container, see [Filling in title, date, tags and
more](#filling-in-title-date-tags-and-more). For each file:

1. ocrmypdf adds the Tesseract text layer, with the same settings as for the
   other inputs. By default, no paid service is involved; see
   [Content from cloud OCR](#content-from-cloud-ocr) for the option.
2. Blank pages are left out of the upload (`DROP_BLANK_PAGES`), recognised by
   the ink on the page, as for the other inputs. The original in `archive/`
   keeps every page. A file with nothing but blank pages is not uploaded; it
   moves to `failed/`. A digitally signed PDF is uploaded byte for byte,
   without a text layer and with every page, so its signature stays valid.
   Paperless keeps such a file as it is and uses its own text. With
   `PAPERLESS_TEXT_SOURCE=mistral`, `claude` or `openai`, the provider reads a
   copy of its pages, and the file itself is not changed.
3. The PDF is uploaded through `POST /api/documents/post_document/`, keeping
   its file name and adding `PAPERLESS_TAGS`, if set.
4. The container follows Paperless's consumption task until a document has
   been created. Only then does the original move to `archive/`, and the work
   copy is deleted. With `PAPERLESS_FILL` set, the model's title, date, tags
   and so on are written to the new document just before that.

### Content from cloud OCR

By default, the content field Paperless shows and searches comes from the
Tesseract text layer. In that text, tables lose their structure. Set
`PAPERLESS_TEXT_SOURCE=mistral`, `claude` or `openai`, and that provider reads
each file before the upload, through its batch API (`OCR_MODE=direct` skips it;
`openai` always reads directly). Right after Paperless confirms the new
document, its content is replaced with the provider's Markdown text. A lab
report then reads:

```
Laborbefund vom 30.09.2026

| Parameter | Ergebnis | Einheit | Referenz |
| --- | --- | --- | --- |
| Leukozyten | 6,2 | /nl | 3,9 - 10,2 |
```

The same page in Tesseract's text reads `Leukozyten 6,2 /nl 3,9 - 10,2`, one
line per row, with no columns.

- The PDF's own text layer stays Tesseract's, because only that one has word
  positions for search and selection in the file.
- Cost per 1,000 pages at batch price, as of 2026-12-03: about $1 with
  Mistral OCR, about $0.35 with Claude Haiku 5.5. No chat model is involved.
  Claude reads 5 pages per request, so no request comes near the
  100,000-token mark above which Haiku costs more.
- A page Claude refuses to read, or leaves out of its answer, keeps
  Tesseract's text in the content. The log shows
  `ocr pages unread, using the text layer` with the page numbers.
  With `openai`, a page the model answers with nothing usable does the
  same; the log shows `openai page text unusable`.
- An AI tagger such as Zettelrobbe should see the better text. The content is
  replaced a few seconds after the document appears, and taggers usually poll
  less often. If yours reacts instantly, it may read Tesseract's text first.
- If replacing the content fails, the document stays in Paperless with
  Tesseract's text. A warning is logged, and the file is not uploaded again.
- A pause of the provider (see [Spending
  limit](#spending-limit-and-paused-processing)) holds this input too, because
  it uses that provider. With the default `tesseract`, the input keeps
  uploading during a pause.

Failure handling:

- **Paperless unreachable, or token rejected.** The file stays in the inbox,
  and the input retries after 5 minutes. The same goes for a redirect or a
  login page in front of Paperless. A file that is still being consumed
  is not uploaded a second time after a restart: the task id is stored.
- **The answer to an upload gets lost** (a timeout, a restart). The next try
  uploads the same file again; if Paperless then calls it a duplicate, the
  existing document is this file's own. It gets its text and fields if it was
  added since the first upload, and the original goes to `archive/`.
- **Paperless rejects the document.** The file moves to `failed/` with
  Paperless's message in the `.error.txt`.
- **Duplicates** move to `failed/duplicates/`, without an `.error.txt`: there
  is nothing to fix. The log line `duplicate` names the Paperless document
  that already exists (`document`) and who noticed (`found_by`):
  - `ledger`: the same original was dropped in twice. Paperless's own
    duplicate check cannot catch this, because the text layer makes every
    upload a slightly different file. The container therefore keeps a
    register of uploaded originals in `/config/<input>/uploaded.json`, and
    checks it before any OCR or upload, so such a file costs nothing. Remove
    an entry there to upload that file again.
  - `paperless`: Paperless rejected the upload as a duplicate of an existing
    document.

Paperless decides by itself whether to run its own OCR. With the default
`PAPERLESS_OCR_MODE=auto`, it keeps the text layer added here. With `redo`
or `force`, it replaces it.

Sub-folders in `paperless/inbox/` are allowed and mirrored in `archive/`, but
Paperless itself doesn't see them. Use `PAPERLESS_TAGS`, or Paperless
workflows, to sort documents.

Tested with Paperless-ngx 3.2. The task format of version 2 is supported as
well.

### A second Paperless user

Paperless makes the uploading user the owner of a document. When several
people share one Paperless instance, each should own the documents scanned
for them; otherwise permissions that limit someone to their own documents
don't work.

Set `PAPERLESS_2_TOKEN` to the API token of a second Paperless user, and a
second inbox, `paperless-2/inbox/`, uploads as that user. Point a second
scanner profile, or a second network folder, at it.

| Setting | Default | |
|---|---|---|
| `PAPERLESS_2_TOKEN` | | enables the second input |
| `PAPERLESS_2_URL` | `PAPERLESS_URL` | set it to upload to a different instance |
| `PAPERLESS_2_DIR` | `/data/paperless-2` | |
| `PAPERLESS_2_TAGS` | | tag ids for this input |
| `PAPERLESS_2_TEXT_SOURCE` | `tesseract` | as `PAPERLESS_TEXT_SOURCE` |

`PAPERLESS_MAX_WAIT_MINUTES` applies to both. The second input works exactly
like the first, with its own duplicate register in
`/config/paperless-2/uploaded.json`: the same scan may go to both users. Every
call it makes, uploads and content replacement included, uses its own token.

### Filling in title, date, tags and more

The container can fill in a document's title, date, tags, correspondent,
document type and custom fields itself, like an AI tagger such as Zettelrobbe
does, but before the document reaches Paperless. One chat request per document
reads its text and proposes the values; they are written right after
Paperless has created the document. It is off by default. Switch it on by
listing the fields, for both Paperless inputs at once:

```
PAPERLESS_FILL=title,created,tags,correspondent,document_type
```

| Setting | Default | |
|---|---|---|
| `PAPERLESS_FILL` | | the fields to fill: `title`, `created` (the document's date), `tags`, `correspondent`, `document_type`, `custom_fields` |
| `PAPERLESS_FILL_EXISTING_ONLY` | `tags,document_type` | kinds that only take names that exist in Paperless; `none` lets the model create all three |
| `PAPERLESS_FILL_CUSTOM_FIELDS` | | names of the custom fields to fill, e.g. `Amount,Due date` |
| `PAPERLESS_FILL_PROMPT_FILE` | `/config/paperless-fill-prompt.txt` | your instructions for the model |
| `PAPERLESS_FILL_TOKEN` | | token of a Paperless user that may change the documents of both inputs |
| `PAPERLESS_FILL_MARKER_TAG` | | tag added to every document the container filled or tried to fill |
| `PAPERLESS_FILL_UNFILLED_TAG` | `scanbutler-unfilled` | tag added when the model couldn't fill a document |

The fill uses the chat model of `LLM_PROVIDER` and the best text there is:
the provider's Markdown with `PAPERLESS_TEXT_SOURCE=mistral`, `claude` or
`openai`, otherwise the Tesseract text layer. A long document is cut to
`METADATA_MAX_CHARS`, keeping its start and end.

**The prompt.** Write your instructions into
`/config/paperless-fill-prompt.txt`, or on the [settings page](#settings-page),
in plain words. The container adds the rest around them: the lists of your
tags, correspondents and document types (only those it fills), which of them
must come from the list, and the exact form of the answer. Without the file,
built-in English instructions are used: a short title in the document's
language, no addresses, the shortest common form of a company name, the date
only when the document states it, up to four tags. An example of your own:

```
You file letters and bills for a family in Germany.
- title: in German, at most five words, the kind of document and what it is about,
  such as "Stromrechnung Dezember" or "Kündigung Mobilfunkvertrag".
- correspondent: the company or office, without its legal form.
- tags: one or two from the list; "Steuer" for anything the tax return needs.
- Leave the date empty when the letter has none. Never use today's date.
```

Instructions that ask for more than the container can store, a language for
example, do no harm: Paperless-ngx has no field for it, and the answer
leaves it out. The file is read for every document, so a change applies to
the next one without a restart.

**Names.** A name the model proposes is compared with the existing ones by
rules, without asking a model: case, accents and umlauts (`Müller` is
`Mueller`), punctuation and word order are ignored, legal forms and articles
of correspondents (`Example GmbH` is `Example`), and the plural of tags and
document types (`Rechnungen` is `Rechnung`). A match uses the existing
object.

Correspondents are also matched more loosely, so short forms and slips
don't turn into new entries:

- by a name in the correspondent's Paperless match field: put
  `"Example Bank" "Example Leasing"` into the match field of `Example`, and
  both go to `Example`. Quoted phrases and comma-separated names count; a
  regular expression doesn't, and nor does any text under the algorithms
  *None* and *Auto*. Quote names of several words: with the
  matching algorithm *Any*, Paperless then uses the same phrases for its own
  matching, where an unquoted `Example Leasing` would match every document
  with the word `Leasing`.
- by leading words: `Example` is `Example Online`, and `Example Bank` is
  `Example` when there is no `Example Bank`. The shorter name needs at least
  five letters, so `Auto` doesn't take `Auto Example`. A short existing
  name takes every longer one that starts with it: a correspondent `Thomas`
  would also get `Thomas Example GmbH`, so give such entries their full
  name.
- written together or apart: `AutoExample` is `Auto Example`.
- with a one-letter slip in a word of eight letters or more:
  `Exampelton` is `Exampleton`. Shorter words stay apart, so `Möller` is not
  `Müller`.

A name that fits two correspondents this loosely, such as `Stadtwerke` next to
`Stadtwerke Nord` and `Stadtwerke Süd`, is left out. A name that matches
nothing is left out for the kinds in `PAPERLESS_FILL_EXISTING_ONLY`, and
created for the others, after the upload, with Paperless's automatic matching
off. With `PAPERLESS_SHARE_CORRESPONDENTS=true` a new correspondent is then
shared like any other ([Shared tags, correspondents and document
types](#shared-tags-correspondents-and-document-types)). The lists are read
from Paperless at most every 2 minutes.

**What is written.** One `PATCH` per document sets the title, the date
(checked to be a real date, not in the future), the correspondent, the
document type, the custom fields with a value, and the tags. Tags are added:
`PAPERLESS_TAGS`, tags from Paperless workflows and other custom fields stay.
Custom fields of the types text, long text, URL, date, boolean, integer,
number, monetary (`EUR12.50`) and select are filled; a value that doesn't
fit the type is left out. Document links can't be filled; such a field, or
one that doesn't exist, is named once in the log as `custom field type can't
be filled` or `custom field not found in Paperless, not filled`.

**A separate fill user.** By default, each input reads the lists and writes
the fields with its own token, so each sees only its own user's tags and
correspondents. `PAPERLESS_FILL_TOKEN` takes the token of a third Paperless
user instead, for both inputs. It needs no superuser rights, but:

- view permission for tags, correspondents, document types and custom
  fields, and add permission for the kinds it may create;
- view and change permission on every new document. A Paperless workflow
  does that: trigger "Consumption started" or "Document added", action
  "Assignment", with that user under "Grant view permissions" and "Grant
  change permissions".

The upload itself always uses the input's token, so the documents keep
belonging to their users. With the input's own token the content of a cloud
text source goes in the same `PATCH`; with a fill user it is replaced first,
as the input's user. What the fill user creates belongs to it, and the owner
of the document it was made for may see and change it; to show new tags and
correspondents to every user, use the `PAPERLESS_SHARE_*` settings. The fill
user works on one Paperless instance: it can't be combined with a
`PAPERLESS_2_URL` that points to another.

**Running alongside an AI tagger.** Set `PAPERLESS_FILL_MARKER_TAG` to the tag
your tagger skips, for example `ai-processed`. Every document the container
filled or tried to fill gets it, so the tagger leaves those documents alone,
and older ones keep their tagger. The tag may belong to the fill user and be
read-only for everybody else (`PAPERLESS_SHARE_TAGS_READONLY`).

**When it fails:**

- **Provider paused or unreachable** (see [Spending
  limit](#spending-limit-and-paused-processing)): the file stays in the inbox
  and nothing is uploaded, as with a cloud text source. With `PAPERLESS_FILL`
  set, the Paperless inputs always follow the chat provider's pause.
- **Less than 10 characters of text, no usable answer** (a refusal, a
  malformed or empty answer), **or lists the token may not read** (HTTP
  403): the document is uploaded without the fields and gets
  `PAPERLESS_FILL_UNFILLED_TAG`, created if missing. Search for that tag to
  find them.
- **Paperless refuses the fields** (HTTP 403: the fill user may not change the
  document, say): the document stays as uploaded, the warning
  `paperless fields not filled` is logged, and the input's own user adds the
  unfilled tag.
- If a custom field value is refused, the other fields are written without
  the custom fields (`paperless custom fields not accepted`).
- If the token may not create a new correspondent, document type or tag
  (HTTP 403), that name is left out and the other fields are written
  (`paperless object not created`).
- The answer is kept in the file's work folder until the upload is done, so a
  retry doesn't pay for it again, unless your lists of names changed in
  between.

The log names documents by their Paperless id and counts fields, tags and
new objects (`paperless fields filled`); titles, names and the text never
appear in it.

**Trying it on existing documents.** Before you switch an AI tagger off,
compare its work with the container's proposals:

```
docker exec documentbutler documentbutler fill --dry-run 1201 1202 1203
```

For each document id, one JSON line on the terminal holds the current values
(`current`) and the proposal (`proposed`); a name that would be created ends in
`(new)`, names that would be left out are under `left_out`. `result` shows the
document as it would be afterwards: the proposal over the current values, and
the tags it has plus the proposed ones and the marker tag (tags are only ever
added). A document without a proposal shows what it would get then: the marker
and the unfilled tag. Nothing is written to Paperless. The dry run reads with
`PAPERLESS_FILL_TOKEN`, or with `PAPERLESS_TOKEN` (`--profile paperless-2`:
`PAPERLESS_2_TOKEN`), and uses the document's content in Paperless as the text.
Its chat requests cost the same as for a new document and are counted in the
usage figures; the log gets only the number of documents.

**Cost and privacy.** One chat request per document; with Claude Haiku 5.5
well under a cent, a little more the longer your lists of tags and
correspondents. With Claude, the instructions and the lists are cached: a
document that follows within five minutes (in a batch: within the hour)
pays a tenth or less for them, the first one a quarter more. `cache_read`
and `cache_write` in the usage figures show it. The document's text and the
names in those lists go to the chat provider ([Privacy](#privacy)).

### Filling in existing documents

The documents already in Paperless can be filled in afterwards, from their
content in Paperless. They go to Claude as message batches: half the price,
answers within minutes to hours. This needs Claude as the chat provider of
the input (`--profile`, default `paperless`) and runs in the container:

```
docker exec documentbutler documentbutler fill --apply --only-empty --all
```

Without `--yes` that only prints an estimate as one JSON line: the number of
documents and batches, the tokens and, for the Claude 5.5 models, a rough
cost in dollars. Nothing is sent or written. Add `--yes` to start.

Which documents (several parts narrow it down together):

| Option | Documents |
|---|---|
| `--ids 1-500,612` | with these ids |
| `--tag NAME` | with this tag |
| `--created-from` / `--created-to YYYY-MM-DD` | dated within these days |
| `--added-from` / `--added-to YYYY-MM-DD` | added to Paperless within these days |
| `--all` | all of them; `--apply` needs one of these options |
| `--limit N` | at most N of them |

What may change, chosen for each run:

- `--only-empty` leaves the values a document already has: a correspondent,
  a document type, filled-in custom fields, and a title other than the file
  name Paperless started it with. The date always counts as set.
- `--overwrite` replaces them with the proposal.
- `--fields title,correspondent` limits the run to some of the fields of
  `PAPERLESS_FILL`.
- Tags are only ever added, never removed.

A document done gets the progress tag (`--progress-tag`, default
`scanbutler-backfill`) instead of the marker tag; one Claude can't fill (too
little text, no usable answer) gets the unfilled tag. Both are left out by the
next run, so stopping and starting again costs nothing twice; a run picks up
its stopped batch first, with the choices it was started with. If Paperless
goes away while the answers are written, the run ends and keeps the batch: the
next one writes the rest without asking Claude again. The tags are used by
their exact name (upper and lower case aside). To retry the unfilled ones,
select them with `--tag scanbutler-unfilled`. `fill --abandon` cancels a
stopped run's batch instead. The admin can do all of this on the web
interface's [Fill page](#web-interface) too.

Try a run first: `--dry-run` with the same options shows the first 10
documents of the selection (or `--limit`) as described above, with `result`
showing the progress tag. After the run, swap the progress tag for your
marker on every document in one go:

```
docker exec documentbutler documentbutler fill --retag scanbutler-backfill ai-processed
```

Documents go 500 to a batch. The log gets ids and counts, the terminal the
counts of documents filled, unfilled and not answered (a request that
failed or expired; the next run tries it again).

### Shared tags, correspondents and document types

Paperless gives every new tag, correspondent and document type an owner,
the user who created it, and other users only see those that have no owner
or are shared with them. On an instance with several users, what one of
them, or an AI tagger, creates is therefore invisible to everyone else.
Paperless has no setting that makes new ones ownerless.

Set `PAPERLESS_SHARE_TAGS=true`, `PAPERLESS_SHARE_CORRESPONDENTS=true` and
`PAPERLESS_SHARE_DOCUMENT_TYPES=true`, each on its own, and the container
takes care of it. Every `PAPERLESS_SHARE_TAGS_MINUTES` (default 1), it
removes the owner and any explicit permissions from every object of those
kinds that has an owner. Every user with the global permissions for that
kind may then see and change it.

- The token needs permission to change other users' objects, in practice a
  superuser's. With a weaker one, `objects could not be shared` (with `kind`:
  `tags`, `correspondents` or `document_types`) is logged once with HTTP 403,
  and the other kinds and the uploads carry on. The same happens while
  Paperless is unreachable.
- Shared correspondents show every user who writes to whom: a bank, an
  employer, a doctor. Switch them on only where all users may see that.
- `PAPERLESS_SHARE_TAGS_READONLY` (tags only) takes comma-separated tag names, for
  example `ai-processed`, a marker an AI tagger uses to find work. Those tags
  keep their owner, every other user may see them, and nobody else may
  change them. A read-only tag without an owner is left alone with a
  warning: give it one in Paperless.
- Paperless doesn't allow two ownerless objects of a kind with the same
  name, e.g. a correspondent that you and an AI tagger both created. Such
  an object stays as it is, and the log names it once as
  `objects not shared` with its `kind`, its `id` and the ownerless one it clashes
  with (`same_name_as`); all others are shared. Merge the two in Paperless,
  and it is shared in the next round.
- A check with nothing to do costs one list request per kind. The log says
  how many were shared, with their ids (`objects shared` with `kind`), never
  their names.
- Storage paths and custom fields keep their owners.

## Mailboxes and cloud folders

Documentbutler can fetch PDFs from mail accounts and cloud folders and put them
into the inbox of the Scanner input or a Paperless input. It only reads:
nothing at the source is moved, deleted or marked as read. The admin (the
first user) sets the accounts up on the **Sources** page of the [web
interface](#web-interface), with a connection test and a choice of folders.

| Account | Sign-in | Guide |
|---|---|---|
| IMAP or POP, such as Gmail | password or app password | [Mailboxes over IMAP and POP](docs/mail-accounts.md#mailboxes-over-imap-and-pop) |
| Exchange Online (Microsoft 365) | an app registration limited to one mailbox | [Exchange Online](docs/mail-accounts.md#exchange-online-microsoft-365) |
| Outlook.com | a code entered in the browser | [Outlook.com](docs/mail-accounts.md#outlookcom-personal-account) |
| Exchange server of your own | user name and password | [Exchange server](docs/mail-accounts.md#exchange-server-on-premises) |
| Google Drive | a service account that the folder is shared with | [Google Drive](docs/cloud-folders.md#google-drive) |
| Nextcloud | app password | [Nextcloud](docs/cloud-folders.md#nextcloud) |
| OneDrive | a code entered in the browser | [OneDrive](docs/cloud-folders.md#onedrive) |

**How far this is tested.** IMAP and POP were tested with a Dovecot mail
server, Exchange Online with a real mailbox. Your own Exchange server,
Outlook.com, OneDrive, Google Drive and Nextcloud were tested only against
simulated servers so far.

- **What is fetched**: PDF attachments, or PDF files in the picked folders,
  that arrived after the start date. The start date is the moment the account
  was set up unless you choose an earlier one. Mails you move into a picked
  folder later count too, however old they are, as long as they arrived after
  the start date. For mail accounts the text of the mail can be saved as a PDF
  too.
- **Where it goes**: the list of excluded file names is checked first, then
  your rules from top to bottom; the first rule whose conditions all match
  decides. Everything else goes to the default target, which can be "skip". A
  condition is a text that has to appear somewhere, upper and lower case being
  equal. With `*` or `?` it is a pattern for the whole text. New accounts come
  with a list of excluded names for what shops attach to every order, such as
  terms and conditions.
- **Once only**: every mail and file is fetched once, also after a restart.
  The same PDF goes to the same input only once, even when several accounts
  receive it. Moving the start date back looks at older mails again but
  doesn't repeat what was delivered. Documentbutler doesn't know what reached
  Paperless some other way, though: with an early start date, invoices you
  imported before can end up there twice, because the added text layer makes
  the file a different one.
- **Schedule**: every 10 minutes by default (1 to 1440), at most 50 documents
  per fetch by default (1 to 500); the rest follows with the next fetch.
- **Errors**: when a login is refused, the account pauses until you correct or
  resume it, so the mailbox isn't locked. When a server can't be reached, it
  is tried again at growing intervals of up to an hour, or your own interval
  if that is longer. A mail or file that can't be read is left out after three
  fetches and listed with the reason. In folders you picked, a mail without a
  PDF is listed too, unless mails there are skipped.
- **Load**: every fetch lists the mails since the start date, with their ID
  and date only, and opens those it doesn't know yet. With an early start
  date, avoid picking folders with tens of thousands of mails.

Where the passwords are kept is under [Privacy](#privacy). What was fetched is
recorded in `WORK_DIR/ingress/state.sqlite3`. If you delete that file,
everything since each account's start date is fetched again. If it is damaged,
Documentbutler sets it aside and goes on with what arrives from then on.

### Setting up mail accounts and cloud folders

The page **Sources** of the web interface lists the mail accounts and cloud
folders Documentbutler fetches from. Only the admin, the first user, sees it.

To add an account:

1. **New account**: pick the kind, give it a name and fill in the login.
2. **Test connection** logs in and lists the folders. Pick the ones to read.
   Without a choice it is the inbox, or the top folder of a cloud storage.
3. Choose the start date (empty: from now on), and whether only PDF
   attachments are fetched or the text of each mail too.
4. Set the rules and where everything else goes. A new account skips every
   document until you choose a target. The rules can be changed later; they
   then apply to what arrives from that moment. To have skipped mails looked
   at again, set an earlier start date.
5. **Preview** shows the newest PDFs of at least the last 30 days, where each
   would go and why. It fetches nothing.
6. **Save** with your current password. The first fetch starts right away.

Outlook.com and OneDrive need a sign-in in between: the account is saved
switched off, then the page shows a code and a link to Microsoft. Enter the
code there within 15 minutes. The page goes on by itself; pick the folders,
switch on **Fetch on schedule** and save again.

The list shows each account's state, its last and next fetch, and what
couldn't be fetched with the reason. **Fetch now** doesn't wait for the
schedule. **Resume** tries a paused account again after its login was refused.
The admin also finds state and errors on the status page.

Your current password is asked for when you save or delete an account, start a
sign-in, or preview a saved account. Stored passwords and tokens are never
shown again. If you change the server, the user name or anything else that
decides where a stored password would be sent, you have to enter that password
again.

Deleting an account leaves the fetched documents where they are. Documentbutler
forgets which mails and files it fetched, so the same account set up again
starts over.

### The mail's text as a PDF

The PDF starts with sender, recipients, date (in the container's time zone,
`TZ`), subject and the names of the attachments. The mail follows as it looks
on a wide screen. Mails wider than the page are scaled down to A4.

- **Nothing is loaded from the internet.** Pictures that are part of the mail
  are shown; linked ones, such as tracking pixels, are not, so the sender
  doesn't learn that the mail was read. Their alternative text is shown if
  they have one. SVG pictures are left out.
- Scripts and form fields are removed. Links to web pages, mail addresses and
  phone numbers still work.
- A mail that can't be drawn within 60 seconds is written as plain text
  instead. Plain text is cut after 500,000 characters, with a note.
- Latin, Greek and Cyrillic text and emoji are shown. The image has no fonts
  for Chinese, Japanese and Korean.

## Web interface

The container serves a web interface on the same port as the HTTP API (8080 in
the container; `docker-compose.yml` and the Unraid template publish it as
8484). It shows the queue of every input, whether processing is paused and why,
and the latest failed files with the start of their error note. The page
updates itself every 10 seconds. A [settings page](#settings-page) changes most
settings. Every page needs a login. `WEB_UI_ENABLED=false` turns it off.

**Log.** The admin (the first user) also gets a log page: the last 2,000
lines since the container started, newest at the bottom, every 2 seconds.
Filter by level, search, pause, or download the lines as a file. The
container log keeps everything; the page shows nothing from before a
restart, and nothing from commands run with `docker exec`. Other users
don't see it: the log names files and documents.

**Fill.** The admin also gets a page for [filling in existing
documents](#filling-in-existing-documents), with the choices of
`documentbutler fill`: which documents (ids, a tag, date ranges, all, at most
how many), which fields, only empty fields or overwrite, and the progress
tag.

- **Estimate** counts the documents and shows the batches, tokens and a
  rough cost.
- **Preview** asks the input's chat model about the first 10 documents and
  shows each as it is now and as the run would leave it, with the choice of
  keeping or overwriting. Nothing is written.
- **Start the run**, after an estimate and with your password, sends the
  documents in the background. The page shows the batch it is on and how
  many documents were filled; the run goes on when the page is closed.
- **Stop** cancels the batch in progress. What Claude answered by then is
  still written; the rest of the documents stay as they are.
- A restart, such as one from the settings page, ends the run. Its batch
  waits on the page, which offers to finish it (write what Claude
  answered) or abandon it.
- **Swap the progress tag** does what `fill --retag` does.

One run per input at a time: while one runs, from the page or from
`docker exec`, another refuses to start. The page says when a run from
`docker exec` is going on.

**Updating from 2.2.** The HTTP server now runs while the web interface is
on, so the container listens on `API_PORT` (8080) also without
`API_ENABLED`; the API's routes still need `API_ENABLED=true`. A container
without a published port works as before; publish the port to use the
interface. With host networking, where another service may already hold
8080, set `WEB_UI_ENABLED=false` or another `API_PORT`, or the service stops.

**Users.** There is no sign-up page. Create the first user (and any other)
in the container; the password is asked twice and needs at least 10
characters:

```bash
docker exec -it documentbutler documentbutler user add anna
docker exec documentbutler documentbutler user list
docker exec documentbutler documentbutler user remove anna
```

`--password-stdin` reads the password from the first line of stdin instead, for
scripts:
`echo "$PASSWORD" | docker exec -i documentbutler documentbutler user add anna --password-stdin`.
Until the first user exists, the log warns `no_user_yet` at every start and the
login page shows the command.

**Passwords over plain http.** The password login works without a reverse
proxy, at `http://<server>:8484`. Over plain http the password and the
login cookie cross the network unencrypted: anyone who can read the traffic
on the way can log in as you. Use it like that only on a network you trust,
and put an HTTPS reverse proxy in front of Documentbutler for anything else. The
login cookie is marked `Secure` whenever the request came over HTTPS.

**Passkeys.** A passkey logs in with the fingerprint, face or PIN of a phone
or computer instead of the password. Browsers allow passkeys only on a
secure address with a host name, so they need an HTTPS reverse proxy and
`WEB_PUBLIC_URL` set to its address (for example
`https://documentbutler.example.com`). Open the interface at exactly that
address, then add a passkey under **Account**. Without `WEB_PUBLIC_URL`, or
at another address, the account page says why passkeys aren't available.
Adding a passkey logs out every other browser of that user.

**Password login off.** A user with at least one passkey may switch the
password login off under **Account**: then only that user's passkeys log in.
The password stays and still confirms changes on the account page (adding
or removing a passkey, the switch itself, a new password). The last passkey
can't be removed while the password login is off.

**Forgotten password or lost passkey.** Set a new password in the
container. This also switches the password login on again and ends every
session of the user:

```bash
docker exec -it documentbutler documentbutler user reset anna
```

**Lockout.** After 5 wrong passwords for one user within 15 minutes, that
user can't log in with a password for up to 15 minutes; after 20
from one address, that address can't. Someone who knows a user name can
lock that user out on purpose this way; a passkey still works. The counts
are kept in memory, so a restart clears them. A changed password logs out
every other browser.

**Behind a reverse proxy.** Pass the original scheme and client address
(`X-Forwarded-Proto`, `X-Forwarded-For`), as most proxies do by default.
Documentbutler believes these headers from every address unless
`WEB_TRUSTED_PROXIES` names the proxy; set it when the port is also
reachable directly, or a client could pretend to come from another address
and dodge the lockout per address. While it is `*`, the first request with an
`X-Forwarded-For` header logs `INFO forwarded headers are believed from every
address` once per start, as a reminder.

**Status for other programs.** `GET /api/status` answers without a login,
with counts only, like the [queue webhook](#queue-webhook-home-assistant):
no file names, no settings, no error texts.

```json
{
  "version": "2.3.0", "queued": 3, "waiting": 2, "processing": 1, "failed": 0, "duplicates": 0,
  "paused": false, "paused_since": null,
  "profiles": {
    "stacks":  {"waiting": 1, "processing": 1, "failed": 0, "duplicates": 0},
    "scanner": {"waiting": 1, "processing": 0, "failed": 0, "duplicates": 0}
  }
}
```

The fields mean the same as in the webhook; `pause_reason` is left out,
because the provider's error text can say more than a count.

The user files live in `/config/web/` (`users.json`, `sessions.json`, mode
600). Only hashes of passwords and session tokens are stored there.

### Upload page

The page **Upload** of the web interface puts files into an input's inbox,
where Documentbutler handles them like a scan. Every user of the web interface can
use it.

- **Send to** lists the inputs that are switched on: Paperless, Paperless 2
  and Scan. Stacks are left out, because that input would split the file. The
  browser remembers your last choice.
- Drop files on the page or choose them. On a phone or tablet, **Take photo**
  opens the camera.
- PDF, JPEG, PNG, TIFF and WebP are accepted. Images become a PDF, turned
  upright.
- With two or more images, **Combine images into one document** makes one PDF
  of them in the order shown. **Move up** changes the order. Up to 100 images
  can be combined.
- Two files with the same name are both kept; the second gets a number.

HEIC photos can't be read. If an iPhone's photo is refused as HEIC, set
Settings, Camera, Formats to Most Compatible; new photos are then JPEG.

A document can be up to `API_MAX_UPLOAD_MB` in size (default 100 MB). The
limit also applies when the API is off. A reverse proxy may have its own,
smaller limit, such as `client_max_body_size` in nginx.

### Settings page

**Settings** changes most of what the tables under
[Configuration](#configuration) list in the browser, without container
variables. It has one card per section (providers, inputs, naming, Paperless,
blank pages, OCR, notifications, HTTP API, maintenance), each with a line on
what it does now. The card "What the AI fills in" holds a switch per field for
[filling in Paperless fields](#filling-in-title-date-tags-and-more) and the
prompt. **Edit** opens a card's fields, **Review changes** lists what will
change, and the current password saves it. Changes in several open sections are
saved together: an address and its key, or a second provider and the settings
that pick one.

- **A container variable wins.** A variable that is set and not empty in
  the container decides its setting; its field is locked and says so. Only
  settings the container leaves unset or empty can be changed on the page.
  Clear a variable (or remove it) to manage that setting on the page.
- **Only the admin** (the first user; after `user remove` of the admin, the
  oldest remaining user) changes settings; other users see them. Saving needs
  the current password.
- **Keys and tokens are write-only.** API keys, Paperless tokens and the
  queue webhook address (its id works like a password) show only as set or
  not set. A new value replaces the old one; **Remove** deletes it. Changing
  an API or Paperless address needs its key or token entered again, since it
  would be sent to the new address, and an address is locked while its key
  or token comes from a container variable.
- **Checked before saving.** The page checks the changes as the service
  would at its start, the API key check included, and saves nothing that
  would stop the container: the error appears next to the form. A key or
  model saved here that the provider refuses later (revoked, retired) doesn't
  stop the container: that provider is held until a new value is saved, see
  [API key check at start](#api-key-check-at-start).
- **Saving restarts Documentbutler** inside the container, and the page reloads
  when it answers again. A stack in the middle of its run goes on where it
  stopped, as after `docker restart`: plans and OCR results are kept.
  The prompt is the exception: it is read for every document, so a change
  to it alone applies to the next one without a restart. Emptied, it goes
  back to the built-in instructions, which the empty field shows.
- **Not on the page:** folders and paths (`DATA_DIR`, `*_DIR`, `WORK_DIR`,
  `TMPDIR`, `PAPERLESS_FILL_PROMPT_FILE`: the page edits the text of that
  file), `API_PORT`, the `WEB_*` settings (a wrong value could lock everyone
  out or break the reverse proxy), `OCRMYPDF_EXTRA_ARGS` (ocrmypdf options can
  load code), `TESSDATA_URL`, and the container's `PUID`, `PGID`, `UMASK` and
  `TZ`. They stay container variables.

Each save is logged as `settings_saved` with the user and the names of the
changed settings, never their values. The settings live in
`/config/settings.json` (mode 600), readable and editable by hand while the
container is stopped:

```json
{
  "version": 1,
  "settings": {
    "ANTHROPIC_LLM_MODEL": "claude-sonnet-5-5",
    "TITLE_LANGUAGE": "German"
  }
}
```

Values are strings, as in the environment; names the page doesn't offer are
ignored. The `docker exec documentbutler documentbutler ...` commands read the
file too. A file that isn't valid stops the container at its start with
`config_invalid`, like a wrong variable.

**Unraid.** Unraid passes every field of its template as a variable, so a
field with a value locks that setting on the page. The template leaves the
optional settings empty and names their default in the description. A
container installed from an older template keeps its values (Unraid never
updates the template of an installed container): clear a field under
**Edit** in Unraid to manage that setting on the page.

## E-invoices (ZUGFeRD, Factur-X)

A ZUGFeRD or Factur-X invoice is a PDF with the same invoice as XML inside.
Documentbutler keeps that XML, and every other file inside the PDF, when it adds
the text layer, leaves out blank pages or uploads to Paperless-ngx:

- **Scanner and Paperless inputs:** always. The XML stays an associated file
  of the PDF, and the metadata that announces the invoice stays too.
- **Stacks:** only if the stack turns out to be a single document. If it is
  split, the files are left out, because nothing says which document they
  belong to; the log says so.

The result no longer claims to be PDF/A: the text layer changes the file. If
you need PDF/A-3 in Paperless, set `OCRMYPDF_EXTRA_ARGS=--output-type pdfa-3`;
the files of the scanner input are put together anew and never claim it.

The scanner input also names an e-invoice from its XML, without asking a model:
`Rechnung Muster GmbH 4711 2026-10-01.pdf`, with `Gutschrift` for a credit
note. A long company name is cut after a word, at 40 characters at most. The
word follows `TITLE_LANGUAGE` (English, German, French, Italian, Spanish,
Dutch; English for any other). By default it follows the language of the page.
Reading the page may still use your provider, see `SCANNER_TEXT_SOURCE`. With
`SCANNER_NAMING=off` the file keeps its name.

Documentbutler reads the seller, number, date and type of the invoice (UN/CEFACT
CII, ZUGFeRD 1.0 to 2.x). It does not check whether the invoice is valid or
whether the XML and the page agree. If the XML can't be read, the file is
processed like any other.

## Scanning to a folder

Without Paperless, or for papers that shouldn't go there, point the scanner at
`scanner/inbox/`. Each file is one document. It gets a text layer, loses its
blank pages and is named after its content:

```
scanner/inbox/20261002_141503.pdf
        ↓
scanner/output/Insurance renewal notice 2026-09-28.pdf
```

The name comes from the Tesseract text by default, so there is no cloud OCR and
no waiting for a batch. For handwriting or poor scans, see [Choosing the text
source](#choosing-the-text-source). Titles are written in the language of each
document unless you set `TITLE_LANGUAGE`.

This suits Fujitsu (now Ricoh) ScanSnap scanners such as the iX1600 well. When
they scan straight to a network folder (SMB), they save image-only PDFs: the OCR
is done by the ScanSnap software on a computer. With this inbox, or the
Paperless one, no computer has to run for it.

## Splitting stacks

Scan a whole pile of paper in one go, hundreds of pages if need be and without
separator sheets, and put the file into `stacks/inbox/`. The container finds
where each document begins from the content alone and splits the scan:

```
stacks/inbox/Household/stack-01.pdf  (500 pages)
        ↓
stacks/output/Household/Blood count 2026-09-30.pdf
stacks/output/Household/CT report chest 2026-09-30.pdf
stacks/output/Household/Electricity bill 2026-08-14.pdf
...
```

A cloud OCR model reads the pages, because its structured text makes splitting
more reliable:
[Claude](https://platform.claude.com/docs/en/build-with-claude/pdf-support) or
[Mistral OCR](https://docs.mistral.ai/capabilities/document_ai/basic_ocr/)
through the batch API, at half the regular price, or OpenAI and compatible
servers in direct requests. A chat model of the same provider then decides where
documents begin and names them. [How it works](#how-it-works) has the details.

### Reviewing and correcting splits

Without separator sheets, splitting cannot be perfect. Every input file gets
a work directory, `/config/<input>/<sub-folder>/<file name>-<hash>/`. It holds:

- `review.md`: every document with its page range. A document is flagged ⚠
  when it starts mid-document (for example on "page 3 of 5"), when it is a
  single, nearly empty page, or when the model was unsure.
- `decisions.json`: the model's verdict and reason for every page.
- `plan.json`: the split plan, meant to be edited by hand. Page numbers are
  1-based ranges such as `"4-6, 9"`.

To fix a split, edit `plan.json`: change `pages`, or merge and split entries.
Set `title` to `""` to have the title and date generated again. Then run:

```bash
docker compose exec documentbutler documentbutler rebuild "stacks/Household/stack-01-1a2b3c4d"
```

The files listed in `written_files` are replaced, as long as they are still the
files the plan wrote (`written_sha256`); a file that was changed or replaced in
the meantime stays, and the new document gets a free name. Nothing is OCR'd
again.

## How it works

These are the steps for the scanner and stacks inputs. What happens to a file
for Paperless is under [Paperless-ngx input](#paperless-ngx-input); its text
layer and blank pages are handled as in steps 2 and 5.

1. **OCR** (stacks by default). Pages go to Claude in chunks of 5 through
   Anthropic's [Message Batches
   API](https://platform.claude.com/docs/en/build-with-claude/batch-processing).
   A job takes minutes instead of seconds and costs half as much. Job ids and
   results are stored as soon as they exist, so an interrupted run never pays
   for a page twice. A batch, with its results, is deleted at Anthropic as soon
   as its results are fetched. A chunk that fails inside a batch, or whose
   batch no longer exists, is sent again directly, at full price. A page Claude
   refuses or leaves out gets Tesseract's text instead; the log shows
   `ocr pages unread, using the text layer` with the page numbers.
   `OCR_MODE=direct` skips the batch API.

   With Mistral, pages go to Mistral OCR in chunks of 50 through its [batch
   API](https://docs.mistral.ai/capabilities/batch/), with the same resume
   rules. Uploads and results are deleted from Mistral's file storage
   afterwards; if the container dies in between, the next run of that file
   deletes what was recorded. An upload whose answer was lost to a timeout may
   remain in Mistral's file storage, because the request is not repeated
   blindly: check the Files page of the Mistral console if that matters to you.

   With OpenAI or a compatible server, each page goes as an image in its own
   direct request: there is no batch, whatever `OCR_MODE` says. The cache and
   the fallback to Tesseract's text work as with Claude.

   Scanner files skip this step by default. Their text comes from the Tesseract
   layer that step 5 adds anyway. Either input can be switched with
   `STACKS_TEXT_SOURCE` / `SCANNER_TEXT_SOURCE`; see [Choosing the text
   source](#choosing-the-text-source).
2. **Blank pages.** A page is dropped only when nothing speaks for content,
   typically the back of a duplex scan. Three things have to hold:
   - its image shows next to no ink, pale print included
     (`BLANK_MAX_INK_PERCENT`);
   - there are no small dark marks on it, such as a page number, a
     signature or a stamp;
   - the Tesseract text layer has not a single word there.

   A page in doubt is kept: a blank page too many does no harm, a missing
   one does. The print of the other side showing through and fold lines do
   not count as content. The cloud OCR text plays no part, because OCR models
   sometimes invent whole paragraphs on an empty page. `DROP_BLANK_PAGES=false`
   switches the dropping off for all inputs.
3. **Boundaries** (stacks only). A chat model reads overlapping windows of 12
   pages and decides, page by page, whether a new document starts. It looks at
   letterheads, salutations, headings, dates, layout changes and sentences
   that run across pages. Each page's verdict comes from the window where it
   had the most context on both sides. Explicit "page *k* of *n*" markers
   override the model. A second copy of a document becomes a file of its own,
   for example `... (2).pdf`.
4. **Naming.** Each document gets a short title of 1 to 6 words, naming its
   type and the detail that sets it apart, plus the date it is about. For
   reports and lab results, that is the examination or sampling date. For
   letters, it is the issue date. An [e-invoice](#e-invoices-zugferd-factur-x)
   in the scanner input is named from its own data instead.
5. **Text layer.** ocrmypdf adds Tesseract's text, choosing the mode per
   file:
   - **Pure scans** (no text at all): `--force-ocr`. Pages are deskewed, the
     image Tesseract reads is cleaned, and poor scans are upsampled to 300
     dpi.
   - **Tagged PDFs**, which carry a logical structure tree: kept as they are.
     These are born-digital files such as office documents or online bank
     statements. Their text is the original, and re-OCR would discard the
     structure.
   - **Digitally signed PDFs**: passed on unchanged, without a new text
     layer, because any change would break the signature. ocrmypdf refuses
     them anyway. They are born digital and normally carry their own text.
     A stack that is split, or a scan that is renamed, is written as new
     PDFs, and those no longer carry the signature. To OCR signed files
     anyway, add `--invalidate-digital-signatures` to `OCRMYPDF_EXTRA_ARGS`.
   - **Other PDFs that already contain text**, such as scans that carry the
     scanner's own OCR: `--redo-ocr`. An old OCR layer is replaced, while real
     digital text stays as it is. Forcing OCR would turn such pages into
     pictures of themselves, many times the size. There is no image cleaning
     in this mode: ocrmypdf rasterizes at the resolution of the sharpest image
     on a page, and cleaning a page with a high-resolution logo at that size
     can exhaust the memory.

   Images sharper than 600 dpi, such as a high-resolution logo, are first
   downsampled with Ghostscript. Text and vector graphics stay untouched.
   Without this, ocrmypdf would rasterize the whole page at the image's
   resolution. Every mode also runs within limits, so one odd page can't
   exhaust the server. Tesseract sees at most `OCRMYPDF_MAX_OCR_MPIXELS` per
   page, and each page and each run has a time limit. The visible page is never
   downsampled.

   If a mode fails, a simpler one is tried before the file counts as failed.
   The last resort OCRs only pages without text and does no image processing.
   The log and `.error.txt` show ocrmypdf's actual error message. The image
   ships Tesseract's
   [`tessdata_best`](https://github.com/tesseract-ocr/tessdata_best) models
   for German and English. They are slower than the defaults, but hold up much
   better on poor scans. Other languages are downloaded on first use, see
   [Languages](#languages).
6. **Output.** Each document's pages are cut from the searchable scan into
   `<input>/output/<sub-folder>/<title> <date>.pdf`. The PDF's title and
   subject metadata are set as well.

The original file then moves to `archive/`. A file that fails moves to
`failed/` together with an `.error.txt`. Move it back into `inbox/` to retry:
OCR that was already paid for is reused.

A scan that arrives under the same file name while the first one is still
being processed stays in the inbox and is processed next. A finished file that
can't be moved, for example because `PUID`/`PGID` may read but not change the
folder, stays in the inbox too; the log says
`file can't be moved out of the inbox` once. It is not processed again: only
the move is tried again, every 10 minutes.

To check that a PDF really has a text layer, open it and search for a word
with Ctrl+F, or select the text. In the document's font list, the invisible
layer shows up as `GlyphLessFont`.

## Supported architectures and tags

| Architecture | Available |
| :---: | :---: |
| x86-64 | ✅ |
| arm64 | ✅ |

One image for both: Docker picks the right one.

| Tag | Meaning |
|---|---|
| `latest` | The latest release |
| `2.1.0`, `2.1` | A specific release / the latest patch of a minor version |
| `sha-<commit>` | A specific build |

Images are built by GitHub Actions for every version tag (and manual workflow
runs), published to `ghcr.io/tom-joad/documentbutler` and signed keylessly with
Sigstore.

## System requirements

| | Minimum | Recommended |
|---|---|---|
| Memory for the container | 1 GB | 4 GB |
| CPU | 64-bit x86 (amd64) or ARM (arm64) | 4 or more cores |
| Disk, work folder | a few GB free | several GB free for 500-page stacks |
| Software | Docker 20.10 or newer | |
| Network | HTTPS to `api.anthropic.com`, `api.mistral.ai` or the server in `OPENAI_API_BASE`, depending on the provider; optionally Paperless and Home Assistant on the LAN, and the servers of your [mail and cloud accounts](#mailboxes-and-cloud-folders) | |

The container adapts to its memory. With `OCRMYPDF_JOBS=auto`, the default,
it runs as many OCR pages in parallel as its memory limit allows: 1 GB as a
base plus 0.75 GB per page. It never runs more than one page per CPU the
container may use, and Docker's `--cpus` and `--cpuset-cpus` limits are
respected. Less memory therefore makes processing slower, never makes it
fail.

All inputs share that budget, and scanner and Paperless files go first:

- A file gets one job per page, as many as are free. A two-page scan takes
  two jobs and leaves the rest to others.
- When jobs are scarce, waiting scanner and Paperless files are served before
  stacks. The same goes for requests to the provider (Mistral or Claude).
- Stacks get their text layer in pieces of 20 pages. A scan therefore waits
  for one piece at most, even while a 500-page stack is running.
- The scanner and Paperless inputs work on several files at once.

Beyond a certain point, more memory no longer helps: the CPUs become the
limit. Full speed needs about 1 GB + 0.75 GB × CPU cores, so 5.5 GB for 6
cores, or 7 GB for 8. The startup log shows the outcome:
`"memory_gb":6.0,"cpus":6,"ocr_jobs_total":6`.

Measured with a worst-case file: four A4 pages, each holding a colour image
at 1550 dpi. The images are downsampled to 600 dpi first, see
`OCRMYPDF_MAX_IMAGE_DPI`.

| Container memory | Parallel pages | Peak memory | Time |
|---|---|---|---|
| 768 MB | 1 | 625 MB | 53 s |
| 4 GB | 4 | 1.64 GB | 24 s |

For scale: 156 ordinary scanned pages took about 4.5 minutes on a 12-thread
desktop CPU. Expect a low-power NAS CPU to be several times slower. That is
fine for a folder watcher, but a 500-page stack may then take hours.

**Synology and other NAS systems:** in Container Manager, set the memory limit
under *Resources* to at least 1 GB, or 4 GB if available. NAS models with
32-bit ARM CPUs (armv7) are not supported; check your model's CPU
architecture. Map `/data` to a shared folder and `/config` to a folder for
the container's own data, and set `PUID`/`PGID` to a user that may write
there, as with any linuxserver.io container.

**Local DNS names:** some DNS servers, a Cloudflare Gateway override with only
an IPv4 address among them, answer with "name not found" (NXDOMAIN) when asked
for the IPv6 address of a name that only has an IPv4 one. The image's C library
(musl) then treats the whole name as unknown. Documentbutler retries such a
lookup for IPv4 and IPv6 alone, so `PAPERLESS_URL` and the webhooks work
anyway. Other Alpine-based containers may still fail on the same names; a DNS
server that answers "no IPv6 address" instead (NOERROR without data) fixes it
for all of them.

## Configuration

All settings are environment variables. [`.env.example`](.env.example) lists
them with comments. Most of them can also be set on the web interface's
[settings page](#settings-page); a container variable wins over it.

**Container** (linuxserver.io conventions)

The image is built on [linuxserver.io](https://www.linuxserver.io/)'s
Alpine base and behaves like their containers: it starts as root, gives the
`abc` user the IDs below and runs Documentbutler as `abc`.

| Parameter | Default | Purpose |
|---|---|---|
| `-p 8080` | | The [web interface](#web-interface) and, with `API_ENABLED=true`, the [HTTP API](#http-api) |
| `-e PUID` | `911` | User ID that owns new files; use the owner of your data folder (Unraid: `99`) |
| `-e PGID` | `911` | Group ID for new files (Unraid: `100`) |
| `-e UMASK` | `022` | Permission mask for new files; `002` makes them writable for the group |
| `-e TZ` | `Etc/UTC` | Time zone, e.g. `Europe/Berlin` |
| `-v /config` | | Work folder: plans, caches, review files, the Paperless upload ledger, temporary page images and downloaded languages |
| `-v /data` | | The inputs: `stacks/`, `scanner/`, `paperless/`, `paperless-2/` |

Don't run the container with `--user` or `--init`: the base image's init
system (s6-overlay) has to start as root and as process 1. Docker mods
(`DOCKER_MODS`) work as with any linuxserver.io image.

**Provider** (see [Choosing a provider](#choosing-a-provider))

| Variable | Default | Purpose |
|---|---|---|
| `LLM_PROVIDER` | the provider that is set up | `mistral`, `claude` or `openai`: whose chat model splits and names. Required when more than one provider is set up and an input names files |
| `OCR_MODE` | `batch` | `batch` (half price, minutes) or `direct` (full price, seconds), for Claude and Mistral; OpenAI is always direct |
| `BATCH_POLL_SECONDS` | `15` | How often a running batch job is checked |
| `BATCH_MAX_WAIT_HOURS` | `24` | A job still running after this is cancelled; its chunks are retried directly |
| `PAUSE_RETRY_MINUTES` | `30` | Probe interval while paused, see [Spending limit](#spending-limit-and-paused-processing) |

**Claude**

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | | Required by inputs that call Claude: stacks and named scanner files when Claude is their provider (the default), a Paperless input with `TEXT_SOURCE=claude`, the HTTP API with `API_TEXT_SOURCE=claude`. See [OCR only, without an API key](#ocr-only-without-an-api-key) |
| `ANTHROPIC_LLM_MODEL` | `claude-haiku-5-5` | Model for splitting and naming |
| `ANTHROPIC_OCR_MODEL` | `claude-haiku-5-5` | Model that reads the pages |
| `ANTHROPIC_EFFORT` | `low` | `low`, `medium`, `high`, `xhigh` or `max`; `low` is enough for reading, splitting and naming |
| `ANTHROPIC_MAX_RPS` | `1` | Requests per second across all workers; set it below your account's limit |
| `ANTHROPIC_INFERENCE_GEO` | `global` | `us` keeps processing in the US, at 1.1 times the price; see [Privacy](#privacy) |
| `ANTHROPIC_API_BASE` | `https://api.anthropic.com/v1` | API endpoint |
| `ANTHROPIC_TIMEOUT` | `300` | Seconds per request |

**Mistral** (see [Mistral](#mistral-not-tested-by-the-maintainer))

| Variable | Default | Purpose |
|---|---|---|
| `MISTRAL_API_KEY` | | Required by inputs that call Mistral: stacks and named scanner files when Mistral is their provider, a Paperless input with `TEXT_SOURCE=mistral`, the HTTP API with `API_TEXT_SOURCE=mistral`. See [OCR only, without an API key](#ocr-only-without-an-api-key) |
| `MISTRAL_LLM_MODEL` | `mistral-large-4-0` | Model for splitting and naming |
| `MISTRAL_REASONING_EFFORT` | `low` for Mistral Large 4, else unset | For reasoning models: `low`, `medium` or `high`. `low` is enough for splitting and naming. Not sent unless set for other models, as Mistral Large 3 rejects it |
| `MISTRAL_OCR_MODEL` | `mistral-ocr-latest` | OCR model |
| `MISTRAL_MAX_RPS` | `1` | Requests per second across all workers; set it below your account's limit |
| `MISTRAL_API_BASE` | `https://api.mistral.ai/v1` | API endpoint; see [Privacy](#privacy) for the EU endpoint |
| `MISTRAL_TIMEOUT` | `300` | Seconds per request |

**OpenAI and compatible servers** (see [OpenAI and compatible
servers](#openai-and-compatible-servers-not-tested-by-the-maintainer))

| Variable | Default | Purpose |
|---|---|---|
| `OPENAI_API_KEY` | | Required by inputs that call OpenAI, as for the other keys; may stay empty for a server that needs no key when `OPENAI_API_BASE` is set |
| `OPENAI_API_BASE` | `https://api.openai.com/v1` | Server address up to `/v1`: OpenAI, OpenRouter, Gemini's compatibility, LM Studio, Ollama and others. Any other address sets the provider up, also without a key |
| `OPENAI_LLM_MODEL` | `gpt-6-luna` | Model for splitting and naming |
| `OPENAI_OCR_MODEL` | `gpt-6-luna` | Model that reads the page images; must accept images |
| `OPENAI_REASONING_EFFORT` | `low` with OpenAI, else unset | Sent as `reasoning_effort`; `off` never sends it |
| `OPENAI_MAX_RPS` | `1` | Requests per second across all workers; set it below your account's limit |
| `OPENAI_TIMEOUT` | `300` | Seconds per request; more for a local server on a CPU |

**Folders and inputs**

| Variable | Default | Purpose |
|---|---|---|
| `DATA_DIR` | `/data` | Parent of the default folders below |
| `STACKS_DIR` / `SCANNER_DIR` | `$DATA_DIR/stacks`, `$DATA_DIR/scanner` | Root of each input; `inbox/`, `output/`, `archive/` and `failed/` live below it |
| `STACKS_ENABLED` / `SCANNER_ENABLED` | `true` | Switch an input off |
| `SCANNER_NAMING` | `on` | `off`: scanner files keep their file name and get only the Tesseract text layer; no cloud provider, see [OCR only, without an API key](#ocr-only-without-an-api-key) |
| `STACKS_TEXT_SOURCE` / `SCANNER_TEXT_SOURCE` | the provider / `tesseract` | Text for splitting and naming: `mistral` (Mistral OCR), `claude`, `openai` or `tesseract` (free, from the text layer). The scanner falls back to the provider when `OCRMYPDF_ENABLED=false`. Required for stacks when more than one provider is set up |
| `WORK_DIR` | `/config` | OCR results, plans and review files |
| `WORK_RETENTION_DAYS` | `30` | Days after which the work folder of a processed file is deleted; `rebuild` works until then. A `rebuild` restarts the count. `0` keeps everything. A fraction is rounded and a negative value counts as 0, with a warning in the log |
| `TMPDIR` | `$WORK_DIR/tmp` | Temporary page images, several GB for a large stack; on disk, not in RAM |
| `POLL_INTERVAL` | `30` | Seconds between inbox checks |
| `STABLE_SECONDS` | `60` | A file must stay unchanged this long before it is picked up. A PDF that isn't completely written (no `%%EOF` at its end), or an empty one, waits up to 10 minutes longer and then moves to `failed/`. Any file still waiting after 10 minutes is named once in the log as `file still waiting`, with the reason |

**Paperless-ngx input**

| Variable | Default | Purpose |
|---|---|---|
| `PAPERLESS_URL` | | Base URL of Paperless-ngx, e.g. `http://paperless:8000`; setting it enables the input |
| `PAPERLESS_TOKEN` | | API token of the Paperless user that should own the documents |
| `PAPERLESS_DIR` | `$DATA_DIR/paperless` | Root of the input; `inbox/`, `archive/` and `failed/` live below it |
| `PAPERLESS_TAGS` | | Comma-separated tag ids to add on upload, e.g. `3,7` |
| `PAPERLESS_TEXT_SOURCE` | `tesseract` | `mistral`, `claude` or `openai` replaces the document's content in Paperless with that provider's text, tables included; see [below](#content-from-cloud-ocr) |
| `PAPERLESS_MAX_WAIT_MINUTES` | `30` | How long to wait for Paperless to consume a file before trying again later |
| `PAPERLESS_2_TOKEN` | | API token of a second Paperless user; setting it enables `paperless-2/inbox/`, whose uploads belong to that user; see [A second Paperless user](#a-second-paperless-user) |
| `PAPERLESS_2_URL` | `PAPERLESS_URL` | Paperless URL for the second input |
| `PAPERLESS_2_DIR` | `$DATA_DIR/paperless-2` | Root of the second input |
| `PAPERLESS_2_TAGS` | | Comma-separated tag ids for uploads through the second input |
| `PAPERLESS_2_TEXT_SOURCE` | `tesseract` | As `PAPERLESS_TEXT_SOURCE`, for the second input |
| `PAPERLESS_FILL` | | What the chat model fills in for both Paperless inputs, comma-separated: `title`, `created`, `tags`, `correspondent`, `document_type`, `custom_fields`; empty: off; see [Filling in title, date, tags and more](#filling-in-title-date-tags-and-more) |
| `PAPERLESS_FILL_EXISTING_ONLY` | `tags,document_type` | Which of `tags`, `correspondent` and `document_type` only take names that exist in Paperless; `none`: all may be created |
| `PAPERLESS_FILL_CUSTOM_FIELDS` | | Comma-separated names of the Paperless custom fields to fill; needs `custom_fields` in `PAPERLESS_FILL` |
| `PAPERLESS_FILL_PROMPT_FILE` | `/config/paperless-fill-prompt.txt` | Your own instructions for the model; the built-in ones when the file doesn't exist |
| `PAPERLESS_FILL_TOKEN` | | API token of a Paperless user that may see and change the documents of both inputs; reads the lists and sets the fields. Empty: each input's own token |
| `PAPERLESS_FILL_MARKER_TAG` | | Tag name added to every document the container filled or tried to fill, e.g. `ai-processed` |
| `PAPERLESS_FILL_UNFILLED_TAG` | `scanbutler-unfilled` | Tag name added to documents the model couldn't fill |
| `PAPERLESS_SHARE_TAGS` | `false` | `true` removes the owner from every tag, so all users see it; needs a superuser token; see [Shared tags, correspondents and document types](#shared-tags-correspondents-and-document-types) |
| `PAPERLESS_SHARE_CORRESPONDENTS` | `false` | The same for correspondents |
| `PAPERLESS_SHARE_DOCUMENT_TYPES` | `false` | The same for document types |
| `PAPERLESS_SHARE_TAGS_MINUTES` | `1` | How often they are checked, for all three kinds |
| `PAPERLESS_SHARE_TAGS_READONLY` | | Comma-separated tag names that keep their owner and are only visible to other users, e.g. `ai-processed` |

**Naming**

| Variable | Default | Purpose |
|---|---|---|
| `TITLE_LANGUAGE` | each document's language | For example `English` or `German` |
| `FILENAME_PATTERN` | `{title} {date}` | `{title}` is required; `{date}` is `YYYY-MM-DD` |
| `NO_DATE_LABEL` | `undated` | Replaces `{date}` when no date is found |

**Splitting and blank pages**

| Variable | Default | Purpose |
|---|---|---|
| `BOUNDARY_WINDOW` / `BOUNDARY_STEP` | `12` / `6` | Pages per model request, and how far each window moves on |
| `REVIEW_CONFIDENCE` | `0.75` | Below this model confidence, a document is flagged |
| `DROP_BLANK_PAGES` | `true` | `false` switches blank-page dropping off: blank pages stay with the document before them, and in Paperless uploads |
| `BLANK_MAX_INK_PERCENT` | `0.1` | A page with less visible ink than this, no small dark marks and no word in its text layer is blank. `0` switches the ink check off: `BLANK_MAX_CHARS` decides then, and Paperless uploads keep every page |
| `BLANK_MAX_CHARS` | `15` | Only with `BLANK_MAX_INK_PERCENT=0`: pages with no image and at most this much text are blank |
| `METADATA_MAX_CHARS` | `24000` | Text per document sent for naming; longer documents are shortened in the middle |

**Text layer**

| Variable | Default | Purpose |
|---|---|---|
| `OCRMYPDF_ENABLED` | `true` | `false` keeps the scan's own text layer, if any |
| `OCRMYPDF_LANGUAGES` | `deu+eng` | Tesseract languages, joined with `+`, e.g. `deu+eng+fra`; see [Languages](#languages) |
| `TESSDATA_URL` | tessdata_best `4.1.0` on GitHub | Where languages that aren't built in are downloaded from; a mirror must serve the same files |
| `OCRMYPDF_JOBS` | `auto` | Parallel OCR pages, shared by all inputs; `auto` follows the memory and CPU limits, see [System requirements](#system-requirements) |
| `OCRMYPDF_MAX_IMAGE_DPI` | `600` | Images sharper than this are downsampled before OCR; plenty for text, and it bounds each page's memory. `0` disables it |
| `OCRMYPDF_EXTRA_ARGS` | | Appended to the ocrmypdf call |
| `OCRMYPDF_MAX_OCR_MPIXELS` | `50` | Larger page images are downsampled for OCR only. Peak memory is about jobs × 16 bytes × this value; A4 at 600 dpi is about 35 |
| `OCRMYPDF_PAGE_TIMEOUT` | `300` | Seconds Tesseract may spend on one page; the page is kept either way |
| `OCRMYPDF_FILE_TIMEOUT_MINUTES` | `120` | An ocrmypdf run taking longer is stopped, and the next mode is tried |
| `OCRMYPDF_SKIP_BIG_MPIXELS` | `200` | Last-resort mode only: pages above this are kept without new OCR |

**Web interface** (see [Web interface](#web-interface))

| Variable | Default | Purpose |
|---|---|---|
| `WEB_UI_ENABLED` | `true` | `false` turns the web interface off; the HTTP server then runs only for the API |
| `WEB_PUBLIC_URL` | | The address you open the web interface at, such as `https://documentbutler.example.com`: an `https://` host name (only `http://localhost` may use http), no IP address, no path. Passkeys need it |
| `WEB_SESSION_DAYS` | `90` | Days a login lasts without being used (1-3650); every visit extends it |
| `WEB_TRUSTED_PROXIES` | `*` | Addresses whose `X-Forwarded-For` and `X-Forwarded-Proto` headers are believed. Set it to your reverse proxy's address if the port is reachable by others |

**HTTP API** (see [HTTP API](#http-api))

| Variable | Default | Purpose |
|---|---|---|
| `API_ENABLED` | `false` | `true` adds the API to the HTTP server (port 8080 in the container) |
| `API_TEXT_SOURCE` | the provider that is set up | `mistral`, `claude` or `openai`: who reads the pages next to Tesseract. Required when more than one provider is set up |
| `API_PORT` | `8080` | Port of the HTTP server (web interface and API) inside the container (1-65535); change it only together with the published port |
| `API_MAX_UPLOAD_MB` | `100` | Largest file the API and the [upload page](#upload-page) accept, also when the API is off |
| `API_RESULT_HOURS` | `24` | Hours a finished job and its results are kept (at least 1) |

**Throughput, webhook and logging**

| Variable | Default | Purpose |
|---|---|---|
| `OCR_CHUNK_PAGES` | `50` | Pages per OCR request; at most 5 with Claude, 1 with OpenAI |
| `OCR_CONCURRENCY` / `LLM_CONCURRENCY` | `3` / `4` | Parallel requests; the provider's `*_MAX_RPS` still applies |
| `QUEUE_WEBHOOK_URL` | | Report queue counts here, see [below](#queue-webhook-home-assistant) |
| `QUEUE_WEBHOOK_CHECK_SECONDS` | `10` | How often the queue is counted |
| `QUEUE_WEBHOOK_HEARTBEAT_SECONDS` | `300` | Resend interval without changes |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. Logs are JSON lines on stdout (on stderr for `process`, `rebuild`, `token` and `user`, so their result on stdout stays clean). Every line logged while a file is being worked on names it in `source` (folder and name below the inbox) |

## Languages

`deu`, `eng` and `osd` (page orientation) are built into the image. Any
other language in `OCRMYPDF_LANGUAGES` is downloaded at startup, once:

- Models come from
  [`tessdata_best`](https://github.com/tesseract-ocr/tessdata_best) at the
  pinned tag `4.1.0`. Every download is checked against a SHA-256 list shipped
  in the image; a file that doesn't match is discarded.
- They are kept in `/config/tessdata` and survive image updates. Delete a
  file there to download it again.
- Codes are Tesseract's three-letter ones: `fra`, `ita`, `spa`, `pol`,
  `tur`, `chi_sim` and so on, 124 in total. A misspelt code stops the
  container with a hint, e.g. `unknown language 'ger' (did you mean 'deu'?)`.
- Without internet access, a language that isn't downloaded yet is left out
  with a warning, and the rest keeps working; the built-in languages always
  do. A local mirror can stand in via `TESSDATA_URL`.

The start of the log says what is in use:

```json
{"event":"languages ready","languages":"deu+eng+fra","downloaded":["fra"],"cached":[],"missing":[]}
```

More languages make OCR slower; list only the ones your documents use.

## Choosing a provider

Documentbutler reads pages and asks a chat model through one of three providers:
Claude by Anthropic (`ANTHROPIC_API_KEY`), Mistral (`MISTRAL_API_KEY`), or
OpenAI and servers compatible with it (`OPENAI_API_KEY`, or `OPENAI_API_BASE`
for a server that needs no key). The provider follows the one you set up:

- Only `ANTHROPIC_API_KEY`: Claude for everything.
- Only `MISTRAL_API_KEY`: Mistral for everything, as in earlier versions.
- Only `OPENAI_API_KEY` or `OPENAI_API_BASE`: OpenAI or the compatible server
  for everything, see [OpenAI and compatible
  servers](#openai-and-compatible-servers-not-tested-by-the-maintainer).
- None: Tesseract only, see [OCR only, without an API
  key](#ocr-only-without-an-api-key). An input that needs a provider asks for
  `ANTHROPIC_API_KEY`.
- More than one: say which provider does what. `LLM_PROVIDER` picks the chat
  model (`claude`, `mistral` or `openai`), `STACKS_TEXT_SOURCE` and
  `SCANNER_TEXT_SOURCE` (or `PAPERLESS_TEXT_SOURCE`) the OCR of each input, and
  `API_TEXT_SOURCE` the reader of the HTTP API. If one that matters for your
  enabled inputs is left unset, nothing is processed: the container logs
  `WARNING: provider not chosen, nothing is processed` and stops at start with
  `ERROR: MISTRAL_API_KEY and ANTHROPIC_API_KEY are both set, …`, naming the
  settings to set. With all of them set, the providers can run side by side,
  for example Claude for stacks and Mistral for the HTTP API.

The `starting` log line names the provider of each input, for example
`"providers": {"stacks": {"text": "claude", "llm": "claude"}, "scanner":
{"text": "tesseract", "llm": "claude"}}`.

### Mistral (not tested by the maintainer)

Mistral is supported and gets fixes, but the maintainer doesn't use it and
can't test it himself. This covers Mistral OCR for page text, Mistral's chat
model for splitting and naming, and the HTTP API's line correction with Mistral
(`API_TEXT_SOURCE=mistral`). Keys come from the [Mistral
console](https://console.mistral.ai/). Questions and bug reports are welcome: send the
version, the `starting` line and the log lines around the problem, and the
settings you use (without keys). Fixes are made from that information, and you
check the release with the fix. Security and privacy problems are fixed as
anywhere else (see [SECURITY.md](SECURITY.md)).

Each provider keeps its own request rate (`MISTRAL_MAX_RPS`,
`ANTHROPIC_MAX_RPS`, `OPENAI_MAX_RPS`) and its own pause, see
[Spending limit](#spending-limit-and-paused-processing).

**How they compared.** One test stack was put together from 21 real
documents (203 pages of scanned German letters, statements and medical
paperwork; several files held more than one letter). The boundaries between
the 21 files were known; extra splits inside a file are mostly the letters
it bundles, so they show how finely each run cut, not how many errors it
made.

| | Mistral OCR + Mistral Large 4 | Claude Haiku 5.5 for both | Tesseract + Claude Haiku 5.5 | Claude Haiku 5.5 + Claude Sonnet 5.5 |
|---|---|---|---|---|
| Boundaries between files found | 21 of 21 | 21 of 21 | 21 of 21 | 21 of 21 |
| Documents in all | 103 | 96 | 98 | 100 |
| Flagged for review | 1 | 14 | 17 | 7 |
| Cost of the run, batch OCR, prices as of 2026-12-03 | about $0.85 | about $0.15 | about $0.08 | about $1.55 |

Every run found all 21 boundaries. Mistral cut a little finer and flagged
fewer documents in `review.md`. Claude flags more, so there is more to look
through, but a flagged document is not a wrong split. Splitting and naming
took about 13 minutes with Mistral Large 4 and between one and two minutes
with Claude.

Reading the pages, Claude Haiku 5.5 agreed with the majority of three readings
on 99.8 % of numbers and words in a check of 24 pages. In an earlier comparison
of 238 pages it was at least as accurate as Mistral OCR; unlike Mistral OCR, it
also read the text of pages that are mostly a picture, such as copies, and it
returned nothing for empty pages. Handwriting: see [HTTP API](#http-api). One
household's documents, German only, little handwriting: treat these numbers
only as a rough hint.

### OpenAI and compatible servers (not tested by the maintainer)

Documentbutler speaks OpenAI's Chat Completions protocol
(`POST <OPENAI_API_BASE>/chat/completions` with a Bearer key). That covers
OpenAI itself and every server that uses the same protocol: OpenRouter,
Gemini's OpenAI compatibility, IONOS, LM Studio, Ollama, vLLM, LiteLLM and
others. It can read the page text (`STACKS_TEXT_SOURCE=openai`,
`SCANNER_TEXT_SOURCE=openai`, `PAPERLESS_TEXT_SOURCE=openai`), split and
name documents (`LLM_PROVIDER=openai`) and correct the lines of the HTTP API
(`API_TEXT_SOURCE=openai`).

This provider is supported and gets fixes, but the maintainer doesn't use it
and can't test it himself. He tried it once, against Ollama with small
models, to see that the protocol works; how well a given model reads and
names documents is up to the model. Questions and bug reports are welcome:
send the version, the `starting` line and the log lines around the problem,
the server and model you use, and your settings (without keys). Fixes are
made from that information, and you check the release with the fix.

| Setting | Default | Meaning |
| --- | --- | --- |
| `OPENAI_API_KEY` | | The key. Can stay empty for a server that needs none (a local one). |
| `OPENAI_API_BASE` | `https://api.openai.com/v1` | The server's address up to `/v1`. Any other address counts as set up, also without a key. |
| `OPENAI_OCR_MODEL` | `gpt-6-luna` | Model that reads the page images. It must accept images (a vision model). |
| `OPENAI_LLM_MODEL` | `gpt-6-luna` | Model for splitting and naming. |
| `OPENAI_REASONING_EFFORT` | `low` with OpenAI, not sent otherwise | Sent as `reasoning_effort` (`none`, `low`, `medium`, …). `off` never sends it, for an OpenAI model that doesn't reason; other servers get it only when set, as some reject it. |
| `OPENAI_MAX_RPS` | `1` | Requests per second, a little below your account's limit; `0` turns the throttle off. |
| `OPENAI_TIMEOUT` | `300` | Seconds to wait for one answer. A local server on a CPU may need more. |

Examples (keys shortened):

```yaml
# OpenAI
OPENAI_API_KEY: sk-...

# OpenRouter: its models are named <maker>/<model>
OPENAI_API_KEY: sk-or-...
OPENAI_API_BASE: https://openrouter.ai/api/v1
OPENAI_OCR_MODEL: <maker>/<a vision model>
OPENAI_LLM_MODEL: <maker>/<model>

# Gemini through its OpenAI compatibility
OPENAI_API_KEY: AIza...
OPENAI_API_BASE: https://generativelanguage.googleapis.com/v1beta/openai
OPENAI_OCR_MODEL: gemini-4-hydrogen
OPENAI_LLM_MODEL: gemini-4-hydrogen

# LM Studio on another computer, no key
OPENAI_API_BASE: http://<host>:1234/v1
OPENAI_OCR_MODEL: <a vision model loaded in LM Studio>
OPENAI_LLM_MODEL: <a model loaded in LM Studio>

# Ollama, no key
OPENAI_API_BASE: http://<host>:11434/v1
OPENAI_OCR_MODEL: granite3.2-vision:2b
OPENAI_LLM_MODEL: qwen2.5:7b
OPENAI_TIMEOUT: 900
```

Model names change; use the ones your server lists. Things to know:

- **Direct requests only.** There is no batch API for this provider: page
  text always goes as direct requests, whatever `OCR_MODE` says, so there is
  no batch discount.
- **One page per request.** Each page is rendered as a JPEG and sent alone:
  many local vision models read one image at a time. `OCR_CONCURRENCY`
  requests run side by side, within `OPENAI_MAX_RPS`.
- **A vision model for page text.** `OPENAI_OCR_MODEL` must accept images;
  a text-only model fails every page. Small local models read noticeably
  worse than the large hosted ones: a page they answer with nothing usable
  keeps Tesseract's text.
- **Answer formats.** Requests ask for a JSON schema. A server that refuses
  that (HTTP 400 naming `response_format` or the schema) is asked for a
  plain JSON object instead, and one that refuses that too for text, with
  the schema in the prompt; the log says so once with
  `answer format refused, using a simpler one`.
- **A local server keeps the documents in your network.** With
  `OPENAI_API_BASE` pointing at a server in your network (Ollama, LM Studio,
  vLLM), page images and text never leave it. With OpenAI, OpenRouter or
  Gemini they go to that service, as with Claude or Mistral.
- **Keyless servers.** Without `OPENAI_API_KEY` no `Authorization` header is
  sent. Next to another provider's key, a set `OPENAI_API_BASE` counts as a
  second provider: say which one does what, as described above.

## Choosing the text source

Splitting and naming read the text of each page. Per input, it can come from
Mistral OCR (`mistral`), from Claude (`claude`), from OpenAI or a compatible
server (`openai`) or from the Tesseract text layer (`tesseract`). The Tesseract
layer is added to every output PDF either way. By default, stacks use the
provider that is set up and scanner files use `tesseract`. For `openai`, cost
and quality depend on the server and model; see [OpenAI and compatible
servers](#openai-and-compatible-servers-not-tested-by-the-maintainer).

| | `mistral` | `claude` | `tesseract` |
|---|---|---|---|
| Cost per 1,000 pages, batch, prices as of 2026-12-03 | about $1 | about $0.35 | none |
| Extra waiting time | about a minute per batch job | a few minutes per batch job | none |
| Tables, headers, footers | structured; headers and footers separate | structured; headers and footers separate | plain text |
| Poor scans, handwriting | better than Tesseract | better than Tesseract; better than Mistral on handwriting in one test | weaker |

A comparison of Mistral OCR with Tesseract (measured with version 0.6.0 on
2026-10-02, not repeated since) on one test stack used the same text layer for
both sources. The stack held 80 real documents (156 pages of mostly clean
office and medical scans):

| | `mistral` | `tesseract` |
|---|---|---|
| Boundaries found | 77 of 80 | 75 of 80 |
| Clear misses | 0 | 2, both flagged for review (image-heavy pages with little text) |
| Same document type in the title | | 64 of 81 documents |
| Same date | | 73 of 81 documents; the differences favoured neither source |

The remaining misses of both runs were debatable cases. One example is two
X-ray views of the same examination that had been filed as two documents.

Mistral OCR splits somewhat better. For naming alone, as with scanner files,
the difference was not measurable, which is why stacks default to the provider
and scanner files to `tesseract`. If your scanner files are handwritten or of
poor quality, `SCANNER_TEXT_SOURCE=mistral` (or `claude`) may be worth the
cost. For Claude, see the comparison under [Choosing a
provider](#choosing-a-provider).

## OCR only, without an API key

With `SCANNER_NAMING=off`, the scanner input only makes each file
searchable and keeps the name the scanner gave it:

```
scanner/inbox/Office/03102026104645.pdf
        ↓
scanner/output/Office/03102026104645.pdf   (Tesseract text layer added)
```

- Only Tesseract (ocrmypdf) runs: no cloud OCR, no chat model, no cost.
- Blank pages are dropped as usual (`DROP_BLANK_PAGES`), recognised by the
  ink on the page.
- A second file with the same name in the same folder becomes
  `03102026104645 (2).pdf`; nothing is overwritten.
- It needs `OCRMYPDF_ENABLED=true` (the default); `SCANNER_TEXT_SOURCE`
  doesn't apply.

An API key is only required when an enabled input calls its provider. To
run without any key, switch the stacks off and the scanner's naming off:

```
STACKS_ENABLED=false
SCANNER_NAMING=off
```

A Paperless input with the default `PAPERLESS_TEXT_SOURCE=tesseract` needs no
key either, as long as `PAPERLESS_FILL` is empty. Splitting stacks always needs
a provider: finding where one document ends and the next begins takes the chat
model. Without a key, nothing pauses for a spending limit, since nothing calls
a provider.

## API key check at start

Right after the `starting` line, the container checks the key of each
provider it will call, once and free of charge: it asks the provider for the
configured models (Claude and OpenAI: `GET /v1/models/<model>`, Mistral:
`GET /v1/models`), which uses no tokens. Only providers that an enabled
input or the HTTP API calls are checked; without a provider (OCR only) there
is no check. A compatible server at `OPENAI_API_BASE` is checked the same way,
without a key if none is set. The result is one log line per model:

| Log line | Meaning | Container |
| --- | --- | --- |
| `INFO api_key_ok` with `provider`, `model` | key accepted, model available | starts |
| `ERROR api_key_invalid` with `provider`, `status` | the key was rejected (HTTP 401 or 403) | **stops**, or holds the provider (below) |
| `ERROR model_unknown` with `provider`, `model` | the model doesn't exist (or, with Claude, is retired): check `ANTHROPIC_OCR_MODEL`, `ANTHROPIC_LLM_MODEL`, `MISTRAL_OCR_MODEL`, `MISTRAL_LLM_MODEL`, `OPENAI_OCR_MODEL` or `OPENAI_LLM_MODEL`. With `openai`, only when the server's answer names the model as not found (OpenAI, Ollama); a plain 404 from a server without this path only warns | **stops**, or holds the provider (below) |
| `WARNING model_deprecated` with `model` and `retires_at` | Claude still serves the model, but will retire it | starts |
| `WARNING api_key_unchecked` with `provider`, `reason` | no answer to judge by: no network, a timeout, a busy service (`timeout`, `connect_error`, `http_503`, …) | starts |

A wrong key or model stops the container instead of failing every file the same
way; fix the setting and start it again. The settings page checks a key or
model before saving it, but one can still be revoked or retired later. If every
refused key or model was set on the [settings page](#settings-page) (not by a
container variable) and the web interface is on, the container starts anyway,
since the page is where it can be fixed: it holds that provider. Nothing is
sent to it, the files of inputs that use it wait in their inboxes, API jobs for
it fail at once, and the Fill page doesn't start. The status page shows it as
paused with what to do, for example
`claude: the API key was refused (HTTP 401) at start; set a new key under Settings`,
and the log has `ERROR processing held` with the same `reason`. There is no
probe; saving the settings restarts Documentbutler, which checks again. A key
or model from a container variable, or any refusal with `WEB_UI_ENABLED=false`,
stops the container as before. A network problem only warns: files wait as
during any outage. A request gives up after 10 seconds without progress; only a
failed connection (refused, or the name not found) is tried once more, after 2
seconds. After a timeout or a failed connection, a provider's other model isn't
checked. The key and the provider's answer are never logged.

The check can't tell whether credit is left: only a paid request shows
that. An empty balance still shows up on the first file, as described next.

## Spending limit and paused processing

Mistral, Anthropic, OpenAI or a compatible server can refuse an account, for
example because its spending limit is reached, its credit is used up or its API
key is rejected. In that case, processing pauses instead of moving file after
file to `failed/`.

A refusal is an HTTP 401, 402 or 403, or a 429 that is not the ordinary
per-second rate limit. From Anthropic, a 400 or 429 that speaks of the credit
balance, billing or a usage limit counts as well. From OpenAI or a compatible
server, a 429 counts when it speaks of a quota, billing or credit (OpenAI's
`insufficient_quota`), and a 400 that says the API key is not valid (Gemini).
No provider documents every way a reached spending limit is answered, so this
errs on the side of pausing.

Each provider pauses on its own: only the inputs that use the refused
provider wait, the others carry on. While paused:

- Files stay in their inboxes, including the one that hit the limit.
- The log shows `processing paused` with the provider's name and error
  text, and the webhook reports `"paused": true`.
- Every `PAUSE_RETRY_MINUTES`, one file is tried as a probe. Once it goes
  through, processing resumes on its own and the log shows
  `processing resumed`. That happens, for example, after you raise the limit
  or a new billing month starts.

## Rate limits and cost

Hosted providers limit requests and tokens per minute; the limits depend on the
model and the account tier. Look yours up in Mistral's console under **API ›
Limits**, or on the Limits page of the [Claude
Console](https://platform.claude.com/) (see Anthropic's [rate
limits](https://platform.claude.com/docs/en/api/rate-limits)); for OpenAI or a
compatible service, in its own console. Set `MISTRAL_MAX_RPS`,
`ANTHROPIC_MAX_RPS` or `OPENAI_MAX_RPS` a little below the requests-per-second
limit of your chat model. If a request still runs into the limit, all workers
of that provider pause together and retry. Requests for scanner and Paperless
files take the next free slot, ahead of those for a stack.

Splitting needs one request per 6 pages, and naming one request per document.
A 500-page stack holding about 200 documents takes roughly 280 requests.
Mistral Large 4 reasons before it answers, so a request takes 10 to 20
seconds; with the default `LLM_CONCURRENCY=4` that is about 20 minutes. Its
limits are far higher than Large 3's (16 requests per second on the account
it was tested with), so a higher `LLM_CONCURRENCY` shortens this. A scanner
file needs a single request and, with the default text source, no OCR. Every
answer is cached in the work directory.

With Claude Haiku 5.5 a request takes a few seconds; the 203-page test
stack under [Choosing a provider](#choosing-a-provider) was split and named
in under two minutes.

Cost per 1,000 pages, prices as of 2026-12-03, rounded from the runs
described under [Choosing a provider](#choosing-a-provider):

| | Mistral | Claude (Haiku 5.5) |
|---|---|---|
| OCR, batch (the default) | about $1 | about $0.35 |
| OCR, direct (`OCR_MODE=direct`, HTTP API) | about $2 | about $0.70 |
| Splitting and naming a stack | about $3 | about $0.40 |
| Naming scanner files (Tesseract text) | well under a cent per file | well under a cent per file |
| Filling in Paperless fields (`PAPERLESS_FILL`) | well under a cent per document | well under a cent per document |

Neither provider has a free tier for this use. Haiku 5.5 costs more for a
request above 100,000 prompt tokens; Documentbutler's requests stay far below.
`ANTHROPIC_INFERENCE_GEO=us` adds 10 %. Check [Mistral's
pricing](https://docs.mistral.ai/inference/pricing) and [Anthropic's
pricing](https://platform.claude.com/docs/en/about-claude/pricing) for current
figures.

With OpenAI or a compatible service, cost depends on the model and was not
measured. Page text goes as direct requests at full price, one page each;
there is no batch discount. A local server costs nothing per request, and is
as fast as its hardware: on a small machine without a GPU a page can take
minutes, so raise `OPENAI_TIMEOUT`.

The queue webhook reports the tokens and pages Documentbutler used, today and
this month, see [Usage in tokens and pages](#usage-in-tokens-and-pages).

## HTTP API

Other programs can hand Documentbutler a file and get back a searchable PDF: a
recipe app sending a photo of a handwritten recipe card, for example. With
`API_ENABLED=true` the container answers on port 8080.

The text layer of these PDFs is made for handwriting. Tesseract reads the
page as usual, and the provider set by `API_TEXT_SOURCE` reads the same page
image:

- **Mistral** (`mistral`): Mistral OCR's text is lined up with the lines
  Tesseract found.
- **Claude** (`claude`): Claude gets the page image together with
  Tesseract's lines, numbered, and answers with each line corrected, plus
  the lines Tesseract missed and the line each one follows. It returns no
  positions; those stay Tesseract's.
- **OpenAI** (`openai`): the same as Claude, with the model in
  `OPENAI_OCR_MODEL`, which must accept images.

In each case, a line both read alike keeps Tesseract's words, which sit
exactly on the printed words, so a search hit or a selection fits word by
word. Every other line (handwriting, faint print) gets the provider's
reading instead, on the same line; lines Tesseract didn't find at all are
put into the gap where they belong. Search then finds handwritten words too;
their highlight covers about the right part of the line. API jobs use direct
requests, not the batch API: a page takes seconds and costs well under a
cent.

On three photos of handwritten recipe cards, checked against a hand-made
transcription, Claude's line correction put 93 % of the reference words
into the text layer and Mistral 89 %; both placed 32 of 33 lines on the
right line.

**Tokens.** Every calling program gets its own token. Create it in the
container; it is shown once:

```bash
docker exec documentbutler documentbutler token add recipe-app
docker exec documentbutler documentbutler token list
docker exec documentbutler documentbutler token remove recipe-app
```

To [hand in documents](#handing-in-documents), a token also needs
[targets](#token-targets).

Only a hash of each token is stored (`/config/api/tokens.json`). Changes
apply without a restart. A program sees only the jobs it created.

**Jobs.** Send the token as `Authorization: Bearer <token>`.

| Request | Answer |
|---|---|
| `POST /api/v1/jobs?filename=…&callback_url=…` with the file as the body | `202`, the job with its `id` |
| `GET /api/v1/jobs` | the program's jobs |
| `GET /api/v1/jobs/{id}` | `status`: `queued`, `running`, `done` or `failed` (with `error`) |
| `GET /api/v1/jobs/{id}/result.pdf` | the searchable PDF (`409` until `done`) |
| `GET /api/v1/jobs/{id}/result.json` | per page: `text` (the text layer), `markdown` (the provider's reading, with headings and lists), `lines_from_mistral` (lines that took the provider's text; the name stays for compatibility) |
| `DELETE /api/v1/jobs/{id}` | `204`; removes the job and its files at once |

The body is the file itself (no form encoding): a PDF, JPEG, PNG, TIFF or WebP.
Both query parameters are optional; `filename` names the result. Photos are
turned upright by their orientation tag. An image may have up to 200 frames
(pages) and 4000 megapixels in all; a bigger one is refused with `413` before
anything is decoded, and so is a file that isn't a readable image (`422`). With
`callback_url`, Documentbutler posts
`{"id", "status": "ok"|"failed", "message", "links"}` there when the job is
finished; the program then fetches the results with its token. If the provider
can't read a page (an outage, the spending limit), the job fails with the
provider's error; a page is never sent twice. Jobs run one after the other,
ahead of stacks waiting for OCR, keep to the provider's `*_MAX_RPS` together
with the folder inputs, and survive a restart. While the web interface or the
API is on, the container's health check also asks the server's `/health`.
Finished jobs are removed after `API_RESULT_HOURS`.

```bash
TOKEN=sb_...
curl -H "Authorization: Bearer $TOKEN" --data-binary @recipe.jpg \
     "http://NAS-IP:8484/api/v1/jobs?filename=recipe.jpg"
curl -H "Authorization: Bearer $TOKEN" http://NAS-IP:8484/api/v1/jobs/ID
curl -H "Authorization: Bearer $TOKEN" -o recipe.pdf http://NAS-IP:8484/api/v1/jobs/ID/result.pdf
```

The API speaks plain HTTP. Keep the port inside your network, or put a
reverse proxy with HTTPS in front of it.

### Handing in documents

`POST /api/v1/documents` puts a file into an input's inbox, where it is
handled like a scan. The token has to name the target:

```sh
docker exec documentbutler documentbutler token add my-program --targets scanner,paperless
```

```sh
curl -X POST "http://NAS-IP:8484/api/v1/documents?target=scanner&filename=Letter.pdf" \
  -H "Authorization: Bearer $TOKEN" \
  --data-binary @Letter.pdf
```

The request body is the file itself. `target` is `scanner`, `paperless` or
`paperless-2`. The answer is a 202 with the name the document got in the
inbox:

```json
{"target": "scanner", "name": "Letter.pdf"}
```

There is no job and no result to fetch. If you want the searchable PDF back,
use `/api/v1/jobs`.

| Status | Meaning |
|---|---|
| 401 | No valid token |
| 403 | The token has no targets, or not this one |
| 409 | The input is switched off |
| 413 | The file is larger than `API_MAX_UPLOAD_MB`, or the image has too many pixels |
| 415 | Not a PDF, JPEG, PNG, TIFF or WebP file |
| 422 | Unknown target, an empty file or a damaged image |
| 503, 507 | The document could not be written; 507 means the disk is full |

After an error, or when the connection breaks off during the upload, nothing
is put into the inbox.

### Token targets

```sh
docker exec documentbutler documentbutler token list
docker exec documentbutler documentbutler token targets my-program paperless
docker exec documentbutler documentbutler token targets my-program none
```

`token list` shows each token's name, creation time and targets. A change
takes effect without a restart. Tokens from earlier versions have no targets
until you set some. Every token can still use `/api/v1/jobs`, whatever its
targets are.

If you go back to version 2.7 or earlier, your tokens keep working. Adding or
removing a token there drops the targets of all tokens.

## Queue webhook (Home Assistant)

With `QUEUE_WEBHOOK_URL` set, the container POSTs the queue state as JSON.
It sends whenever a number changes, and again every
`QUEUE_WEBHOOK_HEARTBEAT_SECONDS`, so the receiver catches up after a
restart. The payload holds counts only, never file names:

```json
{
  "queued": 3, "waiting": 2, "processing": 1, "failed": 0, "duplicates": 0,
  "paused": false, "pause_reason": null, "paused_since": null,
  "profiles": {
    "stacks":  {"waiting": 1, "processing": 1, "failed": 0, "duplicates": 0},
    "scanner": {"waiting": 1, "processing": 0, "failed": 0, "duplicates": 0}
  }
}
```

- `queued` is `waiting + processing`.
- `processing` can be more than 1: the scanner and Paperless inputs work on
  several files at once.
- `failed` counts the PDFs in the `failed/` folders, without duplicates.
- `duplicates` counts the PDFs in `failed/duplicates/`: files Paperless
  already has. Only the Paperless inputs put files there.
- `profiles` has one entry per enabled input; `paperless` appears only when
  `PAPERLESS_URL` is set, `paperless-2` only when `PAPERLESS_2_TOKEN` is.
- `paused`, `pause_reason` and `paused_since` are always present. The last
  two are `null` unless processing is paused. `pause_reason` is the
  provider's raw error text, up to 300 characters. `paused_since` is an ISO 8601
  timestamp in UTC.

Every send and every failure appears in the container log, with the error
text but never the URL. An unchanged error is repeated at most once per
heartbeat interval. If the receiver is unreachable, processing carries on.

For Home Assistant, a trigger-based template entity reads the webhook. Pick a
long random `webhook_id`, because anyone who knows it can post to it:

```yaml
template:
  - triggers:
      - trigger: webhook
        webhook_id: documentbutler-queue-CHANGE-ME
        allowed_methods: [POST]
        local_only: true
    sensor:
      - name: Documentbutler queue
        unique_id: documentbutler_queue
        state: "{{ trigger.json.queued }}"
        unit_of_measurement: files
        attributes:
          waiting: "{{ trigger.json.waiting }}"
          processing: "{{ trigger.json.processing }}"
          stacks_waiting: "{{ trigger.json.profiles.stacks.waiting | default(0) }}"
          scanner_waiting: "{{ trigger.json.profiles.scanner.waiting | default(0) }}"
      - name: Documentbutler failed
        unique_id: documentbutler_failed
        state: "{{ trigger.json.failed }}"
        unit_of_measurement: files
      - name: Documentbutler duplicates
        unique_id: documentbutler_duplicates
        state: "{{ trigger.json.duplicates | default(0) }}"
        unit_of_measurement: files
    binary_sensor:
      - name: Documentbutler paused
        unique_id: documentbutler_paused
        state: "{{ trigger.json.paused | default(false) }}"
        attributes:
          reason: "{{ trigger.json.pause_reason }}"
          since: "{{ trigger.json.paused_since }}"
```

Then set
`QUEUE_WEBHOOK_URL=http://<home-assistant>:8123/api/webhook/documentbutler-queue-CHANGE-ME`.

### Usage in tokens and pages

The payload also carries `usage`: how much Documentbutler used each provider
today and this month, as the providers count it. It holds tokens and pages,
not money, because prices differ by account and change. Multiply by your
own prices, for example in Home Assistant (below).

```json
"usage": {
  "day": "2026-12-12",
  "today": {
    "claude": {
      "claude-haiku-5-5": {
        "direct": {"input": 2330, "output": 154, "cache_read": 0, "cache_write": 0, "pages": 0},
        "batch":  {"input": 25000, "output": 9000, "cache_read": 0, "cache_write": 0, "pages": 0}
      }
    }
  },
  "month_start": "2026-12-01",
  "month": {
    "claude": {"claude-haiku-5-5": {"direct": {"input": 41200, "output": 3100, "cache_read": 0, "cache_write": 0, "pages": 0}, "batch": {"input": 250000, "output": 90000, "cache_read": 0, "cache_write": 0, "pages": 0}}},
    "mistral": {"mistral-ocr-latest": {"batch": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "pages": 120}}}
  }
}
```

- `today` and `month` are grouped by provider (`claude`, `mistral`, `openai`),
  then by model as set in the settings (`ANTHROPIC_OCR_MODEL`,
  `MISTRAL_LLM_MODEL` and so on), then by `direct` or `batch`. Batch requests
  usually cost half, so they are counted apart.
- Each of these has all five counters: `input` (prompt tokens at the full
  price, without cache reads and writes), `output` (answer tokens, thinking
  included), `cache_read`, `cache_write` and `pages`. Mistral OCR is billed
  per page, so it counts `pages` and no tokens.
- A provider, model or mode appears once it was used in that day or month;
  until then it is missing, and `today` or `month` can be `{}`. Templates
  need a default (`| default(0)`).
- `day` and `month_start` are local dates in the container's time zone
  (`TZ`); at midnight `today` starts again from `{}`, on the first of the
  month `month` does too.
- The counts are kept in `/config/usage.json`, so a restart keeps them. The
  file holds the days of this and the previous month and the months of the
  last two years. Delete it to start from zero. A file Documentbutler can't
  read is moved to `usage.json.bad`, and counting starts again.
- Only Documentbutler's own requests are counted, from the HTTP API's too. The
  numbers are an approximation: a request that fails on the way, after the
  provider has already billed it, is missing, and a batch whose results
  were being saved when the container stopped is counted again when they
  are fetched once more.
- A change of only the usage is sent at most once a minute; otherwise it
  goes along with the next report.

A cost sensor with your own prices goes into the `sensor:` list of the
template above (a webhook id can be used by only one trigger). The prices
here are placeholders: put in what your provider charges you per million
tokens, and per 1,000 pages for Mistral OCR.

```yaml
      - name: Documentbutler cost this month
        unique_id: documentbutler_cost_month
        unit_of_measurement: USD
        state: >
          {# YOUR prices, per million tokens; batch is taken as half price. #}
          {% set prices = {
               "claude-haiku-5-5": {"input": 0.1, "output": 0.5, "cache_read": 0.01, "cache_write": 0.125},
               "mistral-large-4-0": {"input": 0.5, "output": 1.5, "cache_read": 0.05, "cache_write": 0} } %}
          {% set price_per_1000_pages = 2.0 %}
          {% set ns = namespace(total=0) %}
          {% set month = (trigger.json.usage | default({})).month | default({}) %}
          {% for provider, models in month.items() %}
            {% for model, modes in models.items() %}
              {% for mode, n in modes.items() %}
                {% set factor = 0.5 if mode == "batch" else 1 %}
                {% for kind, price in (prices[model] | default({})).items() %}
                  {% set ns.total = ns.total + n[kind] * price / 1000000 * factor %}
                {% endfor %}
                {% set ns.total = ns.total + n.pages * price_per_1000_pages / 1000 * factor %}
              {% endfor %}
            {% endfor %}
          {% endfor %}
          {{ ns.total | round(2) }}
```

## Privacy

Every page of a stack is sent to the provider's API, first for OCR, then for
splitting and naming. Stacks and named scanner files always send text to the
chat model, even with `tesseract` as the text source; so do the Paperless
inputs with `PAPERLESS_FILL` set, together with the names of your tags,
correspondents and document types. With `OPENAI_API_BASE` pointing at a server
in your own network (Ollama, LM Studio, vLLM), nothing leaves the network. Only
use this for documents you are entitled to process that way. If the documents
belong to someone else, get their consent first, especially for health or
financial records.

Where the provider processes and keeps your pages:

| | Mistral | Claude (Anthropic) |
|---|---|---|
| Where it runs | `api.mistral.ai` (the default) is not tied to a region. The EU endpoint (`MISTRAL_API_BASE=https://api.eu.mistral.ai/v1`) keeps processing in data centres in EU and EFTA countries, at 1.1 times the price; it has no batch API, so set `OCR_MODE=direct` with it (not tested with Documentbutler) | Anywhere Anthropic runs it (`ANTHROPIC_INFERENCE_GEO=global`), or only in the US (`us`); there is no EU option. Data at rest is stored in the US |
| Batch jobs | uploads and results are deleted by Documentbutler after each job | kept by Anthropic for up to 29 days; Documentbutler deletes each batch as soon as its results are fetched |
| Direct requests | see Mistral's terms | deleted by Anthropic within 30 days |
| Flagged by the provider's safety checks | see Mistral's terms | kept for up to 2 years |

EU processing is only possible with Mistral's EU endpoint or with Tesseract
alone (see [OCR only, without an API key](#ocr-only-without-an-api-key)).
Details: Mistral's [regional
inference](https://docs.mistral.ai/inference/regional-inference) and
Anthropic's [data
residency](https://platform.claude.com/docs/en/manage-claude/data-residency)
and [data
retention](https://platform.claude.com/docs/en/manage-claude/api-and-data-retention).

With OpenAI or a compatible service (OpenRouter, Gemini, IONOS and others),
where pages are processed and how long they are kept is up to that service:
check its terms. Documentbutler uses no batch API there, so nothing is uploaded
to it besides the requests themselves.

- The work directories hold the full OCR text of every input file and a
  searchable copy of it. They are deleted `WORK_RETENTION_DAYS` (30) days
  after the file was processed; until then, `rebuild` can re-cut it. Folders
  of failed stacks stay until you delete them. For the Paperless inputs, the
  work folder of an upload that failed or was interrupted is removed after
  the same number of days; after a successful upload it is removed at once.
  Leftovers in `/config/tmp` (temporary page images) go after 2 days.
- Logs contain file names, page numbers and counts, never document text.
  The file names are there on purpose: the log has to show which file is
  being worked on. Keep this in mind before sharing a log, and redact the
  names.
- The Paperless input keeps no copy once a document is confirmed in Paperless
  (a failed upload keeps its work folder, see the first point). Only the
  register of uploaded originals remains: checksum, file name, document id and
  date.
- API jobs keep the uploaded file, the provider's reading and the results in
  `/config/api/jobs/` until `API_RESULT_HOURS` (24) after they finished, or
  until the program deletes the job.
- The queue webhook and `GET /api/status` of the web interface send counts
  only: files, and in the webhook also the tokens and pages used per model.
  The status page shows file names and error texts, behind the login.
- The web interface keeps its users (password hashes, passkeys) and the
  hashes of the login sessions in `/config/web/`, readable by the container's
  user only.
- Settings made on the settings page are kept in `/config/settings.json`,
  keys and tokens included, in plain text like container variables and
  readable by the container's user only.
- [Mail and cloud accounts](#mailboxes-and-cloud-folders) are kept in
  `/config/ingress/accounts.json` (`WORK_DIR/ingress/`) with their passwords,
  keys and tokens in plain text, readable by the container's user only (mode
  600). Protect backups of that folder. `state.sqlite3` next to it records
  what was fetched.
- For these accounts Documentbutler contacts only the server you enter, or
  Microsoft (`login.microsoftonline.com`, `graph.microsoft.com` and the
  download addresses OneDrive names) or Google (`oauth2.googleapis.com`,
  `www.googleapis.com`). Pictures and other content linked in a mail are never
  loaded, so its sender doesn't learn that it was read. What was fetched is then
  processed like any scan, which includes sending its text to your provider
  where the input does that.
- `/config/usage.json` holds token and page counts per provider, model and
  day; nothing about the documents.
- Languages beyond the built-in ones are downloaded from GitHub (or
  `TESSDATA_URL`) at startup. The request names only the language file.

## Unraid

A Docker template and step-by-step instructions are in
[`unraid/`](unraid/README-UNRAID.md).

## Upgrading from Scanbutler

With version 2.8.0 Scanbutler became Documentbutler. Nothing has to be done at
once: every release still appears as `ghcr.io/tom-joad/scanbutler` too, with the
same content.

To move to the new image, replace `ghcr.io/tom-joad/scanbutler` with
`ghcr.io/tom-joad/documentbutler` in your compose file, `docker run` command or
Unraid template (field *Repository*) and create the container again. Keep the
folders as they are.

- The `docker-compose.yml` in this repository now names its service and
  container `documentbutler`. If you use it unchanged, run
  `docker compose down` before you update the file. Otherwise the old container
  keeps running and holds the port.
- The examples here use `docker exec documentbutler documentbutler ...`. The
  first word is your container's name, so an existing container called
  `scanbutler` needs `docker exec scanbutler documentbutler ...`. Inside, the
  command `scanbutler` still works.
- Settings, folders, users, tokens and the Paperless tags
  `scanbutler-unfilled` and `scanbutler-backfill` keep their names.
- Images up to 2.7.0 are signed under the old repository name. To [verify
  one](SECURITY.md#supply-chain), put `scanbutler` in place of
  `documentbutler` in the certificate identity.

## Upgrading from the previous major version

Version 2.0.0 makes Claude the documented default. An installation keeps the
provider its key names; nothing switches on its own.

- **Only `MISTRAL_API_KEY` set:** it keeps working as before; the `providers`
  field of the `starting` line says `mistral`. To move to Claude, replace the
  key with `ANTHROPIC_API_KEY`, and set any of `STACKS_TEXT_SOURCE`,
  `SCANNER_TEXT_SOURCE`, `PAPERLESS_TEXT_SOURCE`, `PAPERLESS_2_TEXT_SOURCE`,
  `LLM_PROVIDER` and `API_TEXT_SOURCE` that say `mistral` to `claude`, or
  remove them. On Unraid, a container made from an older template has
  `STACKS_TEXT_SOURCE=mistral` in the advanced view.
- **No key set** (OCR only): nothing changes. If you switch on an input that
  needs a provider, the error now asks for `ANTHROPIC_API_KEY` instead of
  `MISTRAL_API_KEY`.
- **Both keys set:** the settings already say which provider does what,
  and nothing changes.

Work folders read by Mistral stay valid: `rebuild` re-cuts them from the
text already stored and reads nothing again. Only a title you cleared in
such a work folder's `plan.json` needs `MISTRAL_API_KEY`, because the
pages' text is asked for again from the provider that read them.

## Development

CI runs the tests on the runner (`pip install -r requirements-dev.txt`,
then `pytest -q`) and the smoke test against the built image. The tests also
need Tesseract, Ghostscript, Pango and a few fonts; the workflow's
"System packages" step has the list for Ubuntu. Locally, use a
virtual environment the same way:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q -n auto
docker build -t documentbutler:dev .
```

The tests replace Mistral, Claude and OpenAI with fakes and need no API key. A
smoke test checks the built image itself (watcher, health check, OCR models,
file owners), also without a key:

```bash
tests/smoke.sh documentbutler:dev
```

CI runs both together with `pip-audit`, shellcheck and `gitleaks` on every
push. pip-audit skips CVE-2026-137940 (pillow 13.0.0, ImageMath only, which
Documentbutler doesn't use) until pillow ships a fix: an accepted exception of
2026-12-22. Images are built only for version tags (`v*`) and manual runs of
the workflow (`workflow_dispatch`), for `linux/amd64` and `linux/arm64`. Each
image is signed with cosign and ships an SBOM and provenance.

See [CHANGELOG.md](CHANGELOG.md) for the release history and
[SECURITY.md](SECURITY.md) for reporting vulnerabilities.

## Contributing

Bug reports, ideas and pull requests are welcome. Please **never attach real
documents**, OCR text or unredacted file names to an issue. The log lines and
settings the issue form asks for are almost always enough. If a problem only
shows with one particular file, describe it (pages, scanner, what is special
about it) instead of sharing it.

For pull requests: keep the tests passing (see [Development](#development)),
add a test for new behaviour, and add a line to the changelog.

## Disclaimer

This is an independent project, not affiliated with or endorsed by Mistral AI,
Anthropic, OpenAI, Microsoft, Google, Nextcloud, Paperless-ngx or any scanner
manufacturer. Product names belong to their owners.

Splitting and naming are automated and can be wrong. Check `review.md` and
the results before relying on them, for example before discarding paper
originals. The software comes without warranty; see the [license](LICENSE).

## License

[MIT](LICENSE)
