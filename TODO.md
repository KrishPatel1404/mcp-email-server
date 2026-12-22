# TODO

Status: Yahoo connect flow and read-only hardening built and tested locally. Not deployed yet. Speed and multi-account not started.

## 1. Speed

Make requests way faster. Baseline (2026-12-22, run locally): list 5 = 5.4 s, read 1 = 4.0 s, read 5 = 19.1 s.

- [x] Baseline timing
- [ ] Fix the token refresh lock that can freeze the server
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
- [ ] Hide write tools in remote mode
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
- [ ] Set `MCP_YAHOO_*` in app.env, rebuild image, deploy
- [ ] Security review pass and post-deploy checks (`docs/private/planning/yahoo-signin-plan.md`)
- [ ] Revoke Thunderbird in Yahoo, reconnect, verify no token in logs
- [ ] Clear reconnect message when a token stops working
