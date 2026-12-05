Batch list/search metadata and compatible text previews to reduce IMAP round
trips while preserving read-only access, attachment exclusion, and per-message
preview limits. On servers advertising ESEARCH, SEARCHRES, and CONTEXT=SEARCH
(including Dovecot 2.3), retrieve only the newest requested UID window instead
of downloading every match. Standard UID search remains available for servers
without these extensions.
