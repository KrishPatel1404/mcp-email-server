# TODO

Updated 2026-12-22. Live and read-only, running code from `a3fe524`. Yahoo is connected through the new page.

**Next up:** speed (section 2). The Yahoo sign-in is finished and checked.

## 1. Final verification and security testing

All done 2026-12-22:

- [x] ChatGPT on the phone: list 5 emails (2026-12-22, took 10 s)
- [x] `/yahoo/connect` on mobile data with Tailscale off gives 403 (2026-12-22, `/login` and `/mcp` too)
- [x] Delete leftover local token files (2026-12-22)
- [x] Reconnect the ChatGPT plugin after the `a3fe524` deploy, list 5 on web (2026-12-22, took 14 s, was 34 s)

## 2. Speed

Baseline (2026-12-22, run locally, about 250 emails): list 5 = 5.4 s, read 1 = 4.0 s, read 5 = 19.1 s. Nearly all of it is IMAP.
On the server (2026-12-22, inside the container): first list with no index = 31.6 s, first list after a restart = 6.9 s now that the index is kept, repeat list = about 6 s.
Target (estimate): about 1 s, 1 s and 2 s.

- [ ] Skip the account step: ChatGPT takes a while to list and choose the account before it gets any mail. Make it 1 account per ChatGPT plugin and auto-select it, so there's no listing or choosing (ties into section 3)
- [ ] Find out why building the mail index takes about 30 s on the server when a fresh-index list took about 6 s locally
- [ ] One connection for batch reads (biggest win, smallest change)
- [ ] One fetch for many emails
- [ ] Reuse IMAP connections, reconnect when dead
- [ ] Fast path for "newest N"
- [ ] Fetch only the headers shown
- [ ] Add timing logs, measure on the server and from ChatGPT
- [ ] Compare with the baseline (the local benchmark scripts lost their token file, so run them inside the container)

## 3. Multi-account

One hosted server handles different accounts for different ChatGPT connections.

- [ ] Decide who the accounts are for (blocks the rest)
- [ ] Each connection logs in to one account
- [ ] Limit every tool and resource to that account
- [ ] Per-account XOAUTH2 settings and token manager (token files are already per account)
- [ ] Profile tool so ChatGPT can label connections
- [ ] Test that one connection can't reach another account

## 4. Fork upkeep

- [ ] Run the Yahoo connect, Yahoo OAuth and read-only catalog tests in `fork-image.yml` (they only run locally today)
- [ ] Test that fails if upstream adds a write tool we don't hide
- [ ] Keep `docs/private/` out of local docs builds (breaks `test_docs.py`)
- [ ] Independent security review of the connect page (only self-reviewed so far)
- [ ] Remaining code and server items from the private review (`docs/private/REVIEW-2026-12-21.md`)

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
