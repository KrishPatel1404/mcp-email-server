# TODO

Updated 2026-12-22. Live with reads and drafts, running code from `f441668`. Yahoo sign-in and speed are done.

**Next up:** attachments on the phone and in the other two ChatGPT accounts (section 4). Final checks and security run once, at the very end.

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
- [x] Connect two more inboxes to Yahoo (2026-12-22)
- [ ] Check each one's ChatGPT account opens the right inbox
- [x] Load whole mailboxes in the background, with progress at `/yahoo/status`. Trialled on both big inboxes (about 98,000 emails with every folder): all found, unread counts match, nothing fetched twice after a restart, searches 3.6 s at most while loading, 336 MB of memory at peak
- [x] Full load on the live server (2026-12-22). Every folder's total and unread count matches Yahoo in all three inboxes
- [x] `/yahoo/connect` and `/yahoo/status` off unless `MCP_YAHOO_PAGES=1`
- [ ] Measure memory and speed with three inboxes

## 4. Attachments in ChatGPT

Goal: ask about an attachment, download it, or reuse it in a later message ("turn this Word file into a PDF"). Any file type. Scoped 2026-12-22, nothing built.

**It's only for ChatGPT**, so a link to download and re-upload is out. In every option OpenAI receives the file.

| Option | Seen working | Catch |
|---|---|---|
| 1. File inside the tool result, big ones in 256 KB pieces | PDFs up to 1 MB in one go ([7 Dec](https://github.com/Albretsen/MCPEmails/pull/677)), 3.3 MB in 13 pieces ([28 Oct, web](https://community.openai.com/t/1410336)) | Asks "Allow file materialization?" once per chat, [no permanent setting found](https://community.openai.com/t/1428590) |
| 2. A pointer (`resource_link`) that ChatGPT collects through the connector | A 10.7 MB zip in the older sandbox | [Still broken in the newer one on 26 Nov](https://community.openai.com/t/1409031) |
| 3. A file reference with a temporary web address | Only described by [third-party docs](https://docs.skybridge.tech/guides/files) | Needs a public URL, no test found |
| 4. We pull out the text or page images | Text results are documented | Loses the original file, uses our compute |

**Decided (Krish, 2026-12-22):** option 1, with option 4 as the fallback. Starts after big mailbox loading is live.

**Real sizes (152 attachments in 100 recent emails):** half are under 0.3 MB, average 0.9 MB, 30 are over 1 MB, 9 over 3.3 MB, biggest 22.8 MB. Mostly PDF and Word. So about 1 in 5 needs pieces.

 OpenAI documents files going *into* tools (`openai/fileParams`), but we found no documented format for files coming *out* ([reference](https://developers.openai.com/plugins/reference)). Unknown for all: Word, Excel, zip, the free plan, and how long the file stays usable.

**Tested 2026-12-22 with made-up files (ChatGPT web, free plan):** option 1 works.

- [x] PDF, Word, Excel and zip each arrived byte for byte. One approval covers the whole chat ("Allow Yahoo Mail for this conversation")
- [x] Word file turned into a PDF, with a preview and a download button
- [x] 3 MB file in 13 pieces, joined and matching, 41 s

**Built:** `get_attachment` (`mail_engine/attachments.py`). Any type, up to 26 MB, pieces of 700 KB, one inbox only, nothing on disk or in the logs. 50 of 50 real attachments came through whole, up to 24.2 MB (sizes and checksums only).

- [x] Real attachments in ChatGPT on the web (2026-12-22): 21 KB in one go and 1.7 MB in 3 pieces, both matching
- [x] Tools refreshed in the first ChatGPT account
- [x] Real use in ChatGPT on the web: questions answered from a file, Word to PDF, PDF to Word, a photo, several files at once (2026-12-22)
- [x] Faster: next pieces fetched ahead, likely files fetched early, several small files in one call
- [ ] Repeat the timed tests in ChatGPT once the free plan's daily data analysis limit resets
- [ ] "Give me a download link" for an untouched file: the link does not open (2 of 2). Files ChatGPT converts itself do open. Possible fix: tell it to save a copy first. Test once the free plan's limit resets (2026-12-23 after 9:17 PM)
- [x] With the daily limit used up, ChatGPT still reads small PDFs and photos (tested 2026-12-22), so sending just the text (option 4) isn't needed for those
- [ ] Same on the phone
- [ ] Refresh the tools in the other two ChatGPT accounts
- Not built: sending just the text (option 4), since option 1 works. Files over 26 MB are refused with a clear message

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
