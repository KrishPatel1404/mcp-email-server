# TODO

Updated 2026-12-22. Live with reads and drafts, running code from `1bab09b`. Yahoo sign-in and speed are done.

**Next up:** add the other two inboxes (section 3). Final checks and security run once, at the very end.

## 1. Final verification and security testing

- [ ] Run `docs/private/FINAL-CHECKS.md` (local only) once Krish is happy with the functionality. New checks and security items go in that file, not here

Early checks, done 2026-12-22:

- [x] ChatGPT on the phone: list 5 emails (2026-12-22, took 10 s)
- [x] `/yahoo/connect` on mobile data with Tailscale off gives 403 (2026-12-22, `/login` and `/mcp` too)
- [x] Delete leftover local token files (2026-12-22)
- [x] Reconnect the ChatGPT plugin after the `a3fe524` deploy, list 5 on web (2026-12-22, took 14 s, was 34 s)

## 2. Speed

Baseline (2026-12-22, run locally, about 250 emails): list 5 = 5.4 s, read 1 = 4.0 s, read 5 = 19.1 s. Nearly all of it is IMAP.
On the server (2026-12-22, inside the container): first list with no index = 31.6 s, first list after a restart = 6.9 s now that the index is kept, repeat list = about 6 s.
Target (estimate): about 1 s, 1 s and 2 s.

Before, from the phone on Wi-Fi, app's own timer (2026-12-22): list 5 = 10 s, unread this week = 11 s, read 5 = 31 s, latest invoice = 32 s, latest PDF = 35 s and failed.

Built as the mail engine (`mail_engine/`, see `REMOTE_AUTH.md`), live since 2026-12-22 (`8e03782`). In the container, once warm: about 0.4 s for lists, filters, attachments and cached reads, 1 to 2 s for text search.

- [x] Account name is optional with one account
- [x] Find out why building the index took 30 s: Yahoo works out attachment info slowly, so it's now done in the background and saved
- [x] Reuse connections, one fetch for many emails, only the headers and parts needed
- [x] Attachment search by name and type (Yahoo refuses the search the old filter used)
- [x] Search inside PDFs through Yahoo, conversations, "needs a reply", people only
- [x] Draft replies (off until `draft` is allowed on the server)
- [x] Timing logs
- [x] Deploy, reconnect ChatGPT and refresh its tools
- [x] Same five phone tests again on mobile data. From send to the server's answer in the logs: 3.1 to 3.7 s each, all correct
- [x] Vague "find me that email about..." for one from yesterday and one from October: 4.2 to 4.4 s
- [x] Draft replies work from the phone (needed `MCP_EMAIL_SERVER_ALLOWED_RECIPIENTS=*` on the server)
- [x] Save drafts over the open Yahoo connection: 7.0 s down to 1.5 s in the server logs (`8f78e1e`)
- [ ] Newer MCP version: ChatGPT tries 2026-07-28 first and falls back, which costs about 0.2 s per call. Needs an MCP SDK update

## 3. Multi-account

One hosted server handles different accounts for different ChatGPT connections.

Live since 2026-12-22 with one inbox. See "Several inboxes" in `REMOTE_AUTH.md`.

- [x] Decide who the accounts are for: all Krish's own. One ChatGPT user links to one Yahoo inbox, chosen once when connecting
- [x] Pick the inbox when signing in. It stays with that login through renewals
- [x] Every tool is locked to that inbox, and tools that could list accounts are gone
- [x] Own Yahoo sign-in per inbox, added from `/yahoo/connect` without a restart
- [x] ChatGPT logins survive a restart (`MCP_REMOTE_LOGINS_PATH`, hashed)
- [x] Tests that one login can't reach another inbox
- [x] Deploy and turn it on (2026-12-22, `1bab09b`). ChatGPT stayed signed in through a restart
- [ ] Connect two more inboxes and their ChatGPT accounts, check each one
- [ ] Measure memory and speed with three inboxes

## Done

**Remote server (2026-12-21)**

- [x] OAuth with one static client, owner password login and lockout
- [x] OpenAI IP gate, refreshed hourly
- [x] Yahoo IMAP login with a refresh token
- [x] Image build with GitHub Actions
- [x] Deployed and used from ChatGPT on web and phone

**Yahoo sign-in (2026-12-22)**

- [x] "Connect Yahoo" page: paste back the redirect URL, check IMAP login, save the token per account
- [x] Mail scope only, calendar and contacts refused
- [x] Never log codes or tokens
- [x] Fix the form being rejected as cross-site in Safari
- [x] Self-review of security, then deployed
- [x] Real connect from the page, refresh from the saved token works
- [x] Fix the login page blocking the redirect back to ChatGPT (`52ac9ed`)
- [x] Reconnect the ChatGPT plugin, list 5 emails on web (took 34 s)
- [x] Revoke the old Yahoo access, reconnect, no tokens in the logs

**Hardening and prep (2026-12-22)**

- [x] Hide 13 write tools when no mutations are granted
- [x] Fix the token refresh lock that could freeze the server
- [x] Baseline timing, speed plan and multi-account plan
- [x] Show the "reconnect Yahoo" message in ChatGPT and log token failures (`a3fe524`)
- [x] Keep the mail index across restarts (`/data`)
