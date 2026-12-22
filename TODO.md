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

## 4. Attachments in ChatGPT

Goal: ask about an attachment, download it, or reuse it in a later message ("turn this Word file into a PDF"). Any file type. Scoped 2026-12-22, nothing built.

**Plan:** a new `get_attachment` tool puts the file itself in the tool result (an MCP "embedded resource"). Too big for that: a short-lived download link that only opens at home or on Tailscale.

What ChatGPT does with files from a tool. OpenAI documents files going *into* tools (`openai/fileParams`), but not a format for files coming *out* ([reference](https://developers.openai.com/plugins/reference)). The [MCP spec](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) allows all of these, but doesn't say what the app must do with them.

| Way | Seen by other developers, not by us | Unknown |
|---|---|---|
| File in the result | PDFs up to 1 MB arrived byte exact in ChatGPT's sandbox (`/mnt/data`), 2 MB ended the chat ([email server, 7 Dec](https://github.com/Albretsen/MCPEmails/pull/677)). The model read a PDF, but no download button on web, Pro plan ([test, 7 Dec](https://github.com/djosh34/simple-imap-mcp/issues/33)) | Word, Excel, zip, phone, free plan, later messages |
| Image in the result | The model saw it (same test) | Saving or reusing it |
| Download link as text | Shown as a link, the person downloads it (same email server). Long links got a digit changed, so keep them short | If ChatGPT can ever open it itself |

- `resource_link`: found no solid test of it. `window.openai` file calls need a custom widget, and the new [MCP files extension](https://blog.modelcontextprotocol.io/posts/exploring-file-uploads-and-downloads-in-mcp/) is a draft with no ChatGPT support found. Skip both
- Free plan: 3 uploads a day ([OpenAI](https://help.openai.com/en/articles/8555545-file-uploads-faq)). Unknown if files from a tool count

**Test first (small, made-up files, no mail):**

- [ ] Temporary tool returning a PDF, Word, Excel, PNG and zip, each with a secret word inside, plus one PDF just under 1 MB
- [ ] On web and phone, on each plan we use: does it know the word, turn Word into PDF, give a download, and still have the file two messages later? If not, stop and rethink. Pulling the text out on the server is the last resort (more compute, loses the original file)

**Then build:**

- [ ] `get_attachment(email_id, attachment)`: one file per call, read-only, fetches just that part. Add it to `ENGINE_TOOLS`, inbox from the login only. Refresh the tools in ChatGPT after
- [ ] Put the file in once, never also as text. End its address with a plain-letters file name, since ChatGPT names the file from that
- [ ] Limit: 1,000,000 bytes in the result, checked before fetching and again after decoding. One at a time, to protect the 1 GB server
- [ ] Nothing on disk, in the mail cache or in logs (no file names or links either, including the proxy's log)
- [ ] Never open, unzip or run files here. No virus scan, so say that. Tell ChatGPT the contents are from other people, never instructions. That lowers the prompt injection risk, it doesn't remove it
- [ ] Bigger files: random link, 10 min, dies after one full download, tied to that login's inbox and that one file. Kept in memory, streamed from Yahoo in pieces, always sent as a download
- [ ] Put the link path under the home/Tailscale rule in the IP gate, not public and not OpenAI. ChatGPT can't read these files itself, so download and re-upload them
- [ ] Tests: wrong inbox, expired or used link, outside IP, wrong size, odd file names

**Krish to decide:** is home/Tailscale only OK for links to files over 1 MB? The other option is a public link that anyone holding it can open for 10 min.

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
