# TODO

Status: Yahoo connect flow + read-only hardening and security fixes built, tested and deployed (rev `f929e05`, 2026-12-22). Yahoo connected through the new page. Next: reconnect ChatGPT, revoke the old Thunderbird token and reconnect. Speed and multi-account not started.

## 1. Speed

Make requests way faster. Baseline (2026-12-22, run locally): list 5 = 5.4 s, read 1 = 4.0 s, read 5 = 19.1 s.

- [x] Baseline timing
- [x] Fix the token refresh lock that can freeze the server
- [ ] One connection for batch reads
- [ ] One fetch for many emails
- [ ] Reuse IMAP connections, reconnect when dead
- [ ] Fast path for "newest N"
- [ ] Fetch only the headers shown
- [ ] Add timing logs, measure on the server and from ChatGPT
- [ ] Compare with the baseline

## 2. Multi-account support

One hosted server handles different accounts for different ChatGPT connections.

- [ ] Decide who the accounts are for
- [ ] Each connection logs in to one account
- [ ] Limit every tool and resource to that account
- [ ] Per-account XOAUTH2 settings and tokens
- [ ] Profile tool so ChatGPT can label connections
- [x] Hide write tools in remote mode
- [ ] Test that one connection can't reach another account

## 3. Yahoo sign-in flow

A much more refined version of the Yahoo OAuth sandbox flow.

- [x] "Connect Yahoo" page on the server
- [x] Paste back the redirect URL
- [x] Check IMAP login, then save tokens per account
- [x] Never log codes or tokens
- [x] Request mail scope only (`mail-w`), refuse calendar and contacts
- [x] Hide write tools when the deployment grants no mutations
- [x] Fix the token refresh lock (event loop freeze)
- [x] Set `MCP_YAHOO_*` in app.env, rebuild image, deploy (rev `5dc91b5`, then `d4dbb6d`, `f929e05`)
- [x] Security review pass (`docs/private/planning/security-review-2026-12-22.md`), deployed
- [x] Real connect from `/yahoo/connect` (2026-12-22 01:35 UTC, token on disk 0600, refresh OK)
- [x] Fix connect form rejected as cross-site (Safari `Origin: null`, referrer policy)
- [ ] ChatGPT reconnect + phone check
- [ ] Revoke Thunderbird in Yahoo, reconnect, verify no token in logs
- [x] Clear reconnect message when a token stops working
