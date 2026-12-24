#!/usr/bin/env bash
# Smoke test of the image: version, settings check, the watcher runs as
# PUID, creates the input folders (handing root-owned ones to PUID), runs
# both Paperless inputs and tag sharing against an unreachable Paperless,
# keeps the health check's heartbeat going,
# the OCR tools and language models are installed, a mail is drawn as a PDF, and a language beyond
# the built-in ones is downloaded (or left out when it can't be), and a scan
# with fax images pikepdf can't decode still gets its text layer. The web
# interface answers, a user made with docker exec logs in, and a setting
# saved on its settings page is used after the restart it triggers. The API
# puts a document into the scanner's inbox, and takes an image and returns a searchable PDF, against a fake Mistral in the
# container (tests/fake_mistral.py) and a fake Claude (tests/fake_claude.py);
# the real services are never called. Both keys without a chosen provider
# stop the container, and so do a key or a model the key check at start
# rejects; an unreachable service only warns.
# Usage: tests/smoke.sh <image>
# SMOKE_TESSDATA_URL replaces the tessdata_best download URL, e.g. a local
# mirror where GitHub isn't reachable.
set -euo pipefail

IMAGE=${1:?usage: smoke.sh <image>}
WORK=$(mktemp -d)
NAME=documentbutler-smoke-$$
SECRET=smoke-test-api-key-$$
PL_SECRET=smoke-test-paperless-token-$$
PL2_SECRET=smoke-test-paperless-2-token-$$
TESSDATA_URL=${SMOKE_TESSDATA_URL:-}
# Use the caller's IDs so the test can clean up; abc must not be root.
PUID=$(id -u); PGID=$(id -g)
[[ $PUID != 0 ]] || { PUID=1000; PGID=1000; }

cleanup() {
    docker rm -fv "$NAME" >/dev/null 2>&1 || true
    # The container writes some files as root, which the
    # calling user can't remove; clean up through a container.
    docker run --rm --entrypoint sh -v "$WORK:/w" "$IMAGE" -c 'rm -rf /w/*' >/dev/null 2>&1 || true
    rm -rf "$WORK"
}
trap cleanup EXIT

fail() { echo "FAIL: $*" >&2; docker logs "$NAME" >&2 2>&1 || true; exit 1; }

# Read the whole log first: with pipefail, `docker logs | grep -q` fails at
# random when grep exits early and docker logs gets SIGPIPE.
in_log() { local out; out=$(docker logs "$NAME" 2>&1); grep -qE -- "$1" <<<"$out"; }

# Wait until the container has left "running" (the init step stopped it).
wait_stopped() {
    for _ in $(seq 1 60); do
        [[ $(docker inspect -f '{{.State.Status}}' "$NAME") != running ]] && return 0
        sleep 1
    done
    return 1
}

echo "== version"
version=$(docker run --rm --entrypoint python3 "$IMAGE" -m scanbutler --version)
[[ $version =~ ^documentbutler\ [0-9]+\.[0-9]+\.[0-9]+(-dev)?$ ]] || fail "unexpected version '$version'"

echo "== OCR tools and language models"
langs=$(docker run --rm --entrypoint tesseract "$IMAGE" --list-langs 2>&1)
for lang in deu eng osd; do
    grep -qx "$lang" <<<"$langs" || fail "tesseract language $lang missing"
done
docker run --rm --entrypoint sh "$IMAGE" -c 'command -v gs && command -v unpaper' >/dev/null \
    || fail "ghostscript or unpaper missing"

echo "== a scan with fax images pikepdf can't decode still gets its text layer"
TESTS=$(cd "$(dirname "$0")" && pwd)
text=$(docker run --rm --entrypoint sh -v "$TESTS:/tests:ro" "$IMAGE" -c '
    cd /tmp && python3 /tests/ccitt_pdf.py fax.pdf && python3 -c "
from pathlib import Path
import pypdfium2
from scanbutler import logging_setup, pdfops
logging_setup.configure()
pdfops.configure_jobs(2)
pdfops.make_searchable(Path(\"fax.pdf\"), Path(\"out.pdf\"), \"deu+eng\", \"\")
print(pypdfium2.PdfDocument(\"out.pdf\")[0].get_textpage().get_text_range())
"' 2>&1) || fail "no text layer for the fax scan: $text"
grep -q "Leukocytes" <<<"$text" || fail "the fax scan's text layer lacks its text: $text"
grep -q '"input_streams_unreadable"' <<<"$text" || fail "no warning about the unreadable fax images"

echo "== a mail becomes a PDF as any user, with nothing but /tmp to write to; the Exchange library loads"
text=$(docker run --rm --read-only --tmpfs /tmp --user 12345:12345 --network none --entrypoint python3 \
    -v "$TESTS:/tests:ro" "$IMAGE" /tests/mail_pdf.py 2>&1) || fail "no PDF of a mail: $text"
grep -q "mail ok" <<<"$text" || fail "no PDF of a mail: $text"

echo "== without an API key the container stops with a configuration error naming Claude's"
docker run -d --name "$NAME" "$IMAGE" >/dev/null
wait_stopped || fail "the container keeps running without an API key"
in_log '^ERROR: ANTHROPIC_API_KEY' || fail "no ERROR message naming ANTHROPIC_API_KEY without a key"
docker rm -fv "$NAME" >/dev/null

echo "== both keys and no provider chosen: the container stops with a configuration error"
docker run -d --name "$NAME" -e MISTRAL_API_KEY="$SECRET" -e ANTHROPIC_API_KEY="$SECRET-claude" "$IMAGE" >/dev/null
wait_stopped || fail "the container keeps running with both keys and no provider chosen"
# The init step's settings check warns and stops the container; the error
# names the settings to set.
in_log '^WARNING: provider not chosen, nothing is processed' || fail "no WARNING with both keys"
in_log '^ERROR: MISTRAL_API_KEY and ANTHROPIC_API_KEY are both set.*nothing is processed.*LLM_PROVIDER' \
    || fail "no ERROR naming LLM_PROVIDER with both keys"
docker rm -fv "$NAME" >/dev/null

echo "== OCR only: no key needed with the stacks off and SCANNER_NAMING=off"
docker run -d --name "$NAME" -e STACKS_ENABLED=false -e SCANNER_NAMING=off "$IMAGE" >/dev/null
for _ in $(seq 1 60); do
    in_log '"event":"starting"' && break
    sleep 1
done
in_log '"event":"starting"' || fail "no start without a key in OCR-only mode"
if in_log '"event":"config_invalid"'; then fail "configuration error in OCR-only mode"; fi
docker rm -fv "$NAME" >/dev/null

echo "== a misspelt language stops the container with a configuration error"
docker run -d --name "$NAME" -e MISTRAL_API_KEY="$SECRET" -e OCRMYPDF_LANGUAGES=deu+ger "$IMAGE" >/dev/null
wait_stopped || fail "the container keeps running with OCRMYPDF_LANGUAGES=deu+ger"
in_log "^ERROR: OCRMYPDF_LANGUAGES: unknown language 'ger' \\(did you mean 'deu'\\?\\)" \
    || fail "no ERROR message for OCRMYPDF_LANGUAGES=deu+ger"
docker rm -fv "$NAME" >/dev/null

echo "== a language that can't be downloaded is left out"
docker run -d --name "$NAME" -e MISTRAL_API_KEY="$SECRET" -e MISTRAL_API_BASE=http://127.0.0.1:9 \
    -e OCRMYPDF_LANGUAGES=deu+eng+por -e TESSDATA_URL=http://127.0.0.1:9 "$IMAGE" >/dev/null
for _ in $(seq 1 60); do
    in_log '"event":"languages ready"' && break
    sleep 1
done
in_log '"event":"language not available, left out".*"language":"por"' || fail "no warning for the missing language"
in_log '"event":"languages ready","languages":"deu\+eng".*"missing":\["por"\]' || fail "por wasn't left out"
[[ $(docker inspect -f '{{.State.Status}}' "$NAME") == running ]] || fail "stopped without the language"
docker rm -fv "$NAME" >/dev/null

echo "== the key check at start: a rejected key and an unknown model stop the container"
# The fake Claude runs before /init, so it answers the check: with
# /tmp/fake-claude-refuse every request gets a 401.
start_fake_claude() {
    docker run -d --name "$NAME" -e ANTHROPIC_API_KEY="$SECRET-claude" -e ANTHROPIC_API_BASE=http://127.0.0.1:8998/v1 \
        -e OCRMYPDF_LANGUAGES=deu "$@" -v "$TESTS:/tests:ro" --entrypoint sh "$IMAGE" -c \
        "${PRE:-true}; python3 /tests/fake_claude.py & exec /init" >/dev/null
}
PRE='touch /tmp/fake-claude-refuse' start_fake_claude
wait_stopped || fail "the container keeps running with a rejected key"
in_log '"event":"starting".*' || fail "no starting line before the key check"
in_log '"level":"ERROR","event":"api_key_invalid","provider":"claude","status":401' || fail "no api_key_invalid ERROR"
out=$(docker logs "$NAME" 2>&1)
[[ $(grep -n '"event":"starting"' <<<"$out" | cut -d: -f1) -lt $(grep -n '"api_key_invalid"' <<<"$out" | cut -d: -f1) ]] \
    || fail "the key check is logged before the starting line"
if in_log '"event":"watching inbox"'; then fail "the watcher started with a rejected key"; fi
if in_log "$SECRET-claude"; then fail "the Anthropic key is in the log"; fi
docker rm -fv "$NAME" >/dev/null
start_fake_claude -e ANTHROPIC_LLM_MODEL=unknown-model
wait_stopped || fail "the container keeps running with an unknown model"
in_log '"level":"ERROR","event":"model_unknown","provider":"claude","model":"unknown-model"' || fail "no model_unknown ERROR"
in_log '"level":"INFO","event":"api_key_ok","provider":"claude","model":"claude-haiku-5-5"' || fail "no api_key_ok for the OCR model"
docker rm -fv "$NAME" >/dev/null

echo "== start (downloads fra; both Paperless inputs and tag sharing on)"
mkdir -p "$WORK/config" "$WORK/data"
DATA_MODE=$(stat -c %a "$WORK/data")
# An input folder Docker would have created itself belongs to root; the
# init must hand it to abc.
docker run --rm --entrypoint sh -v "$WORK/data:/d" "$IMAGE" -c 'mkdir /d/paperless-2' >/dev/null
# Nothing listens on port 9: Paperless and Mistral count as unreachable.
docker run -d --name "$NAME" -e PUID="$PUID" -e PGID="$PGID" -e UMASK=002 -e MISTRAL_API_KEY="$SECRET" \
    -e MISTRAL_API_BASE=http://127.0.0.1:9 \
    -e OCRMYPDF_LANGUAGES=deu+eng+fra ${TESSDATA_URL:+-e TESSDATA_URL="$TESSDATA_URL"} \
    -e PAPERLESS_URL=http://127.0.0.1:9 -e PAPERLESS_TOKEN="$PL_SECRET" \
    -e PAPERLESS_2_TOKEN="$PL2_SECRET" -e PAPERLESS_SHARE_TAGS=true \
    -e PAPERLESS_SHARE_CORRESPONDENTS=true -e PAPERLESS_SHARE_DOCUMENT_TYPES=true \
    -v "$WORK/config:/config" -v "$WORK/data:/data" "$IMAGE" >/dev/null
for _ in $(seq 1 60); do
    in_log '"event":"watching inbox"' && break
    sleep 2
done
in_log '"event":"starting".*"version"' || fail "no starting line with the version"
# Only a Mistral key: the starting line names it, and nothing warns about it
# but the key check, which couldn't reach Mistral and lets the container start.
in_log '"event":"starting".*"stacks":\{"text":"mistral"' || fail "the starting line does not name Mistral"
in_log '"level":"WARNING","event":"api_key_unchecked","provider":"mistral","reason":"connect_error"' \
    || fail "no WARNING that the key could not be checked"
if docker logs "$NAME" 2>&1 | grep -v '"api_key_unchecked"' | grep -E '"level":"WARNING".*[Mm]istral' >/dev/null; then
    fail "a warning about Mistral at start"
fi
in_log 'BASED ON IMAGES FROM LINUXSERVER\.IO' || fail "the startup banner is not ours"
if in_log 'Based on images from linuxserver\.io'; then fail "the base image's banner is still shown"; fi
in_log '"event":"watching inbox"' || fail "the watcher did not start"
in_log '"event":"languages ready","languages":"deu\+eng\+fra","downloaded":\["fra"\]' \
    || fail "fra was not downloaded"
[[ $(stat -c %u "$WORK/config/tessdata/fra.traineddata") == "$PUID" ]] || fail "the model isn't owned by PUID"
langs=$(docker exec "$NAME" env TESSDATA_PREFIX=/config/tessdata tesseract --list-langs 2>&1)
for lang in deu eng fra osd; do
    grep -qx "$lang" <<<"$langs" || fail "tesseract doesn't see $lang in the work folder"
done

# The health check's own command (heartbeat and the web interface's /health).
# The server and the first heartbeat follow the inboxes; slow machines (or an
# emulated arm64) need a moment for them.
for _ in $(seq 1 60); do
    in_log '"event":"web interface listening"' && docker exec "$NAME" test -f /tmp/scanbutler.heartbeat && break
    sleep 2
done
docker exec "$NAME" python3 -m scanbutler.health || fail "no fresh heartbeat"

echo "== the web interface: login page, public counts, a user made with docker exec logs in"
in_log '"event":"no_user_yet"' || fail "no warning about the missing user"
in_log '"event":"web interface listening"' || fail "the web interface did not start"
WEB_PASSWORD=smoke-test-web-password-$$
printf '%s\n' "$WEB_PASSWORD" | docker exec -i "$NAME" documentbutler user add smoke --password-stdin 2>/dev/null \
    || fail "user add failed"
docker exec "$NAME" documentbutler user list | grep '^smoke' >/dev/null || fail "user list misses the user"
web=$(docker exec "$NAME" python3 -c "
import sys, httpx
base = 'http://127.0.0.1:8080'
login = httpx.get(base + '/login')
assert login.status_code == 200 and 'Log in' in login.text, login.status_code
status = httpx.get(base + '/api/status').json()
assert set(status['profiles']) >= {'stacks', 'scanner'} and 'pause_reason' not in status, status
assert httpx.get(base + '/', follow_redirects=False).status_code == 303
with httpx.Client(base_url=base, headers={'X-Scanbutler': '1'}) as client:
    answer = client.post('/api/session', json={'username': 'smoke', 'password': sys.argv[1]})
    assert answer.status_code == 200, answer.text
    assert client.get('/api/status/details').status_code == 200
print('web ok')
" "$WEB_PASSWORD" 2>&1) || fail "web interface: $web"
[[ $(stat -c %u "$WORK/config/web/users.json") == "$PUID" ]] || fail "users.json not owned by PUID"
[[ $(docker exec "$NAME" stat -c %a /config/web/users.json) == 600 ]] || fail "users.json readable by others"
if docker exec "$NAME" grep -rqs "$WEB_PASSWORD" /config /tmp /app; then fail "the web password was written to a file"; fi
if in_log "$WEB_PASSWORD"; then fail "the web password is in the log"; fi

echo "== the settings page: a saved value is used after the restart, a variable wins"
saved=$(docker exec "$NAME" python3 -c "
import sys, httpx
with httpx.Client(base_url='http://127.0.0.1:8080', headers={'X-Scanbutler': '1'}, timeout=60) as client:
    client.post('/api/session', json={'username': 'smoke', 'password': sys.argv[1]}).raise_for_status()
    refused = client.put('/api/settings', json={'password': sys.argv[1], 'changes': {'OCRMYPDF_LANGUAGES': 'deu'}})
    assert refused.status_code == 400 and 'container variable' in refused.text, refused.text
    answer = client.put('/api/settings', json={'password': sys.argv[1], 'changes': {'WORK_RETENTION_DAYS': '7'}})
    assert answer.json()['restart'] is True and answer.json()['changed'] == ['WORK_RETENTION_DAYS'], answer.text
print('saved')
" "$WEB_PASSWORD" 2>&1) || fail "settings page: $saved"
for _ in $(seq 1 30); do
    [[ $(docker logs "$NAME" 2>&1 | grep -c '"event":"starting"') == 2 ]] && break
    sleep 2
done
in_log '"event":"restarting for new settings"' || fail "no restart after saving settings"
docker logs "$NAME" 2>&1 | grep '"event":"starting"' | tail -1 | grep '"work_retention_days":7' >/dev/null \
    || fail "the saved WORK_RETENTION_DAYS is not used after the restart"
[[ $(docker inspect -f '{{.State.Running}}' "$NAME") == true ]] || fail "the container stopped after saving settings"
[[ $(stat -c %u "$WORK/config/settings.json") == "$PUID" ]] || fail "settings.json not owned by PUID"
[[ $(docker exec "$NAME" stat -c %a /config/settings.json) == 600 ]] || fail "settings.json readable by others"
docker exec "$NAME" documentbutler check-config 2>&1 || fail "check-config refuses the saved settings"

USERS=$(docker exec "$NAME" ps -eo user,args | awk '/python3 -m scanbutler run/ && !/awk/ {print $1}')
[[ -n $USERS ]] || fail "watcher not running"
[[ $USERS != *root* ]] || fail "watcher runs as root"

# abc's home must be readable by abc: ocrmypdf looks for fonts below it.
# No `| head`: with pipefail, an early exit of head can fail the pipeline.
PIDS=$(docker exec "$NAME" pgrep -f "python3 -m scanbutler run")
PID=${PIDS%%$'\n'*}
# Read as abc: root may not read another user's environ without ptrace.
WATCHER_HOME=$(docker exec --user abc "$NAME" sh -c "tr '\\0' '\\n' < /proc/$PID/environ" | sed -n 's/^HOME=//p')
[[ $WATCHER_HOME == /config ]] || fail "the watcher's HOME is '$WATCHER_HOME', not /config"

in_log '"event":"watching inbox","profile":"paperless-2"' || fail "the second Paperless input did not start"
for _ in $(seq 1 30); do
    in_log '"event":"objects could not be shared","kind":"tags"' && break
    sleep 1
done
in_log '"event":"objects could not be shared","kind":"tags"' || fail "tag sharing did not run"
in_log '"event":"objects could not be shared","kind":"correspondents"' || fail "correspondent sharing did not run"
in_log '"event":"objects could not be shared","kind":"document_types"' || fail "document type sharing did not run"
[[ $(docker inspect -f '{{.State.Status}}' "$NAME") == running ]] || fail "stopped with Paperless unreachable"

for dir in stacks/inbox scanner/inbox paperless/inbox paperless-2 paperless-2/inbox; do
    [[ -d $WORK/data/$dir ]] || fail "$dir was not created"
    [[ $(stat -c %u "$WORK/data/$dir") == "$PUID" ]] || fail "$dir not owned by PUID"
done
[[ $(stat -c %u "$WORK/config") == "$PUID" ]] || fail "/config not owned by PUID"
# A handed-over folder gets the mode UMASK asks for (002 -> 775), so the group
# can delete what the app saves; a folder that already belonged to someone
# keeps its mode.
[[ $(stat -c %a "$WORK/data/paperless-2") == 775 ]] || fail "a handed-over folder is not 775 with UMASK=002"
[[ $(stat -c %a "$WORK/data") == "$DATA_MODE" ]] || fail "a folder owned by someone else changed its mode"

# The API key and the tokens are never written to a file or the log.
for secret in "$SECRET" "$PL_SECRET" "$PL2_SECRET"; do
    if docker exec "$NAME" grep -rqs "$secret" /config /data /tmp /app; then
        fail "a secret was written to a file"
    fi
    if in_log "$secret"; then fail "a secret is in the log"; fi
done

echo "== the API returns a searchable PDF with Mistral's text where Tesseract read nothing"
docker rm -fv "$NAME" >/dev/null
start_api() {
    docker run -d --name "$NAME" -e PUID="${1:-$PUID}" -e PGID="${2:-$PGID}" -e API_ENABLED=true -e MISTRAL_API_KEY="$SECRET" \
        -e MISTRAL_API_BASE=http://127.0.0.1:8999 -e STACKS_ENABLED=false \
        -e SCANNER_NAMING=off -e STABLE_SECONDS=1 -e POLL_INTERVAL=2 \
        -e OCRMYPDF_LANGUAGES=deu -v "$TESTS:/tests:ro" -v "$WORK/api-config:/config" "$IMAGE" >/dev/null
    docker exec -d "$NAME" python3 /tests/fake_mistral.py
    for _ in $(seq 60); do in_log '"event":"api listening"' && break; sleep 1; done
}
start_api
in_log '"event":"api has no token yet' || fail "no warning about the missing token"
# The command's name until 2.7.0 still works.
token=$(docker exec "$NAME" scanbutler token add smoke) || fail "token add failed"
[[ $token == sb_* ]] || fail "unexpected token: $token"
docker exec "$NAME" documentbutler token list | grep '^smoke' >/dev/null || fail "token list misses the token"
for _ in $(seq 40); do docker exec "$NAME" test -f /tmp/scanbutler.heartbeat && break; sleep 1; done
docker exec "$NAME" python3 -m scanbutler.health || fail "health check fails with the API on"
text=$(docker exec "$NAME" python3 /tests/api_roundtrip.py "$token" 2>&1) || fail "api round trip: $text"
grep -q "Zimtschnecken" <<<"$text" || fail "the result's text layer lacks Mistral's text: $text"

echo "== a document sent through the API comes out of the scanner input, once its token has the target"
text=$(docker exec "$NAME" python3 /tests/api_document.py "$token" 403 2>&1) || fail "a token without targets: $text"
docker exec "$NAME" documentbutler token targets smoke scanner >/dev/null || fail "token targets failed"
text=$(docker exec "$NAME" python3 /tests/api_document.py "$token" 202 2>&1) || fail "document through the API: $text"
grep -q "Zimtschnecken" <<<"$text" || fail "the document has no text layer: $text"
[[ $(docker exec "$NAME" stat -c %U /data/scanner/output/Letter.pdf) == abc ]] || fail "the document isn't owned by abc"
[[ $(stat -c %u "$WORK/api-config/api/tokens.json") == "$PUID" ]] \
    || fail "tokens.json not owned by PUID"
[[ $(docker exec "$NAME" stat -c %a /config/api/tokens.json) == 600 ]] || fail "tokens.json readable by others"
if docker exec "$NAME" grep -rqs "$token" /config /tmp /app; then fail "the API token was written to a file"; fi
if in_log "$token"; then fail "the API token is in the log"; fi

echo "== the token and a finished job survive a re-created container"
kept=$(docker exec "$NAME" python3 /tests/api_roundtrip.py "$token" keep 2>&1) || fail "api round trip: $kept"
job=$(tail -n 1 <<<"$kept")
docker rm -fv "$NAME" >/dev/null
start_api
for _ in $(seq 40); do docker exec "$NAME" test -f /tmp/scanbutler.heartbeat && break; sleep 1; done
job_status() {
    docker exec "$NAME" python3 -c "
import sys, httpx
answer = httpx.get('http://127.0.0.1:8080/api/v1/jobs/' + sys.argv[2], headers={'Authorization': 'Bearer ' + sys.argv[1]})
print(answer.status_code, answer.json().get('status'))
" "$token" "$job" 2>&1
}
status=$(job_status) || fail "job lookup after re-create: $status"
[[ $status == "200 done" ]] || fail "after re-creating the container the job says: $status"

echo "== a changed PUID/PGID hands /config over; the token and the job still work"
docker rm -fv "$NAME" >/dev/null
NEW_PUID=$((PUID + 1)); NEW_PGID=$((PGID + 1))
start_api "$NEW_PUID" "$NEW_PGID"
for _ in $(seq 40); do docker exec "$NAME" test -f /tmp/scanbutler.heartbeat && break; sleep 1; done
status=$(job_status) || fail "job lookup after the PUID change: $status"
[[ $status == "200 done" ]] || fail "after changing PUID the job says: $status"
[[ $(stat -c %u "$WORK/api-config/api/tokens.json") == "$NEW_PUID" ]] || fail "tokens.json was not handed to the new PUID"
if in_log 'Permission denied'; then fail "permission errors after changing PUID"; fi

echo "== a page Mistral refuses fails the job after one request, not one per ocrmypdf mode"
docker exec "$NAME" sh -c 'rm -f /tmp/fake-mistral-calls; touch /tmp/fake-mistral-refuse'
text=$(docker exec "$NAME" python3 /tests/api_roundtrip.py "$token" refused 2>&1) || fail "refused round trip: $text"
calls=$(docker exec "$NAME" sh -c 'wc -l < /tmp/fake-mistral-calls')
[[ $calls == 1 ]] || fail "Mistral was asked $calls times for one refused page"

echo "== the API with Claude: Tesseract's lines corrected, a missing line added"
docker rm -fv "$NAME" >/dev/null
CLAUDE_SECRET=smoke-test-anthropic-key-$$
docker run -d --name "$NAME" -e PUID="$PUID" -e PGID="$PGID" -e API_ENABLED=true -e ANTHROPIC_API_KEY="$CLAUDE_SECRET" \
    -e ANTHROPIC_API_BASE=http://127.0.0.1:8998/v1 -e STACKS_ENABLED=false -e SCANNER_ENABLED=false \
    -e OCRMYPDF_LANGUAGES=deu -v "$TESTS:/tests:ro" "$IMAGE" >/dev/null
docker exec -d "$NAME" python3 /tests/fake_claude.py
for _ in $(seq 60); do in_log '"event":"api listening"' && break; sleep 1; done
in_log '"api":\{"text":"tesseract\+claude"\}' || fail "the starting line doesn't name Claude for the API"
token=$(docker exec "$NAME" documentbutler token add smoke) || fail "token add failed"
text=$(docker exec "$NAME" python3 /tests/api_roundtrip.py "$token" 2>&1) || fail "api round trip with Claude: $text"
grep -q "Zimtschnecken" <<<"$text" || fail "the result's text layer lacks Claude's line: $text"
if in_log "$CLAUDE_SECRET"; then fail "the Anthropic key is in the log"; fi
if docker exec "$NAME" grep -rqs "$CLAUDE_SECRET" /config /data /tmp /app; then
    fail "the Anthropic key was written to a file"
fi
docker exec "$NAME" sh -c 'rm -f /tmp/fake-claude-calls; touch /tmp/fake-claude-refuse'
text=$(docker exec "$NAME" python3 /tests/api_roundtrip.py "$token" refused 2>&1) || fail "refused round trip with Claude: $text"
calls=$(docker exec "$NAME" sh -c 'wc -l < /tmp/fake-claude-calls')
[[ $calls == 1 ]] || fail "Claude was asked $calls times for one refused page"

echo "== a taken API port stops the service instead of leaving it half running"
docker rm -fv "$NAME" >/dev/null
docker run -d --name "$NAME" -e API_ENABLED=true -e API_PORT=8080 -e MISTRAL_API_KEY="$SECRET" \
    -e MISTRAL_API_BASE=http://127.0.0.1:9 -e STACKS_ENABLED=false -e SCANNER_ENABLED=false --entrypoint sh "$IMAGE" -c \
    'python3 -c "import socket,time; s=socket.socket(); s.bind((\"0.0.0.0\", 8080)); s.listen(); time.sleep(600)" &
     sleep 1; exec /init' >/dev/null
for _ in $(seq 60); do in_log '"event":"stopped: an input or the API is no longer running"' && break; sleep 1; done
in_log '"event":"stopped: an input or the API is no longer running"' || fail "the service kept running without its API"

echo "OK"
