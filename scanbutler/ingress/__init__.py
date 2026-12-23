"""Ingress: documents fetched from mailboxes and cloud folders into the inputs' inboxes.

`model` holds what the parts share. Each source module (imap, pop, graph, ews,
gdrive, nextcloud) reads one kind of account and never changes anything there.
`store` keeps the accounts, `state` what was fetched already, `rules` picks the
target, `deliver` puts files into an inbox, `fetcher` runs it all.
"""
