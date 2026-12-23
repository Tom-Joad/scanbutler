# Security policy

## Supported versions

Only the latest release receives fixes. Security fixes go into a new
release of the current major version.

## Reporting a vulnerability

Please do **not** open a public issue for security problems. Report them
privately through GitHub instead: on the [Security
tab](https://github.com/Tom-Joad/documentbutler/security), choose **Report a
vulnerability**. You will get an answer within a few days.

## Scope notes

Documentbutler handles personal documents and API keys (Anthropic, Mistral,
OpenAI). Reports about these are the most useful:

- document text, file names or an API key ending up in logs, the webhook
  payload or the image
- files left behind in Mistral's storage after a batch job, or batches left
  at Anthropic after their results were fetched
- path handling that could write or delete outside the configured folders,
  for example through a crafted `plan.json` or file name
- a password or token of a mail or cloud account reaching another server, a
  page or the log (they are stored in plain text in
  `WORK_DIR/ingress/accounts.json`, mode 600)
- a mail that makes Documentbutler load something from the network or a file while
  it is drawn as a PDF, or that changes the sender shown there
- anything that changes, moves or deletes something in a mailbox or cloud
  folder
- anything that gets past the web interface's login or the HTTP API's tokens
- a saved key or token showing up in a page, an answer or the log

The container starts as root (s6-overlay) and runs Documentbutler as a non-root
user. It listens on port 8080: the web interface, behind a login, and
`GET /api/status`, which answers without one, with counts only. With
`API_ENABLED=true` the HTTP API answers on the same port, behind its tokens.
Both speak plain HTTP and should only be reachable from your own network, or
through an HTTPS reverse proxy. `WEB_UI_ENABLED=false` without the API leaves
no port open.

## Supply chain

Images are built by GitHub Actions from version tags and manual workflow runs.
Third-party actions are pinned to commit SHAs. Dependencies are checked with
`pip-audit`, and the repository is scanned with `gitleaks`. Images are scanned
with Trivy and signed keylessly with cosign. To verify an image:

```bash
cosign verify ghcr.io/tom-joad/documentbutler:latest \
  --certificate-identity-regexp 'https://github.com/Tom-Joad/documentbutler/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```
