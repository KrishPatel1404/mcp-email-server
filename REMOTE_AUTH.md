# Remote auth for ChatGPT custom MCP (fork only)

`streamable-http --remote-auth` (or `MCP_REMOTE_AUTH=1`) puts two locks in front of the MCP endpoint:

1. **IP gate**: `/mcp` and `/token` only accept OpenAI's connector IPs (from `https://openai.com/chatgpt-connectors.json`, refreshed hourly; changes and every denied IP are logged). The login page only accepts private ranges (LAN + Tailscale). Discovery files under `/.well-known/` are public. Every other path returns 404.
2. **Owner OAuth**: the MCP SDK's built-in OAuth server with one static client and one owner password. PKCE S256, no dynamic client registration, 1 h access tokens, rotating refresh tokens held in memory.

Code: `mcp_email_server/remote_auth/`. Tests: `tests/test_remote_auth.py`.

## Request paths

| Path | Who can reach it | Purpose |
|---|---|---|
| `/.well-known/oauth-authorization-server` | anyone | OAuth discovery |
| `/.well-known/oauth-protected-resource/mcp` | anyone | Resource discovery (linked from the 401) |
| `/authorize`, `/login` | `MCP_REMOTE_LOGIN_ALLOWED_CIDRS` | Owner signs in once in a browser |
| `/yahoo/connect`, `/yahoo/connect/callback` | `MCP_REMOTE_LOGIN_ALLOWED_CIDRS` | Connect or reconnect the Yahoo mailbox (owner password, then paste the Yahoo redirect URL). 404 unless `MCP_YAHOO_PAGES=1` |
| `/yahoo/status` | `MCP_REMOTE_LOGIN_ALLOWED_CIDRS` | How far each inbox has loaded. 404 unless `MCP_YAHOO_PAGES=1` |
| `/token` | OpenAI IPs | ChatGPT swaps the code / refresh token |
| `/mcp` | OpenAI IPs + a valid bearer token | MCP calls |
| anything else | nobody (404) | |

The login page's CSP `form-action` allows itself plus the origin of the validated redirect URI. Browsers also apply `form-action` to the redirect after the form post, so with only `'self'` the sign-in stops before it gets back to ChatGPT.

## Yahoo connect page

With `MCP_YAHOO_ENABLED=1` and `MCP_YAHOO_PAGES=1` (restart after changing it), open `https://<your host>/yahoo/connect` from LAN or Tailscale:

1. Enter the owner password (same password and lockout as `/login`).
2. Open the Yahoo sign-in link, approve access.
3. Yahoo redirects to `http://127.0.0.1/?code=...`, which does not load. Paste that full URL back.
4. The server checks `state`, swaps the code for tokens, proves an IMAP XOAUTH2 login for the configured mailbox, then saves the refresh token to `<MCP_YAHOO_TOKEN_DIR>/<account>.json` (0600). Nothing is saved if any step fails.

The token file is the source of truth after the first connect; `MCP_XOAUTH2_REFRESH_TOKEN` only seeds a first start when no file exists. Reconnecting replaces the old token; the next mail request uses it without a restart. Rotated refresh tokens are written back to the same file.

Only the Yahoo mail scope is requested (`MCP_YAHOO_SCOPE`, default `mail-w`; `mail-r` also allowed). Calendar and contacts scopes are refused. Yahoo has no read-only mail scope, so read-only access is enforced by this server: with no mutation grants, write tools (`send_email`, `delete_emails`, `move_emails`, `download_attachment`, `email_command`, ...) are hidden from the advertised catalog at startup.

### Yahoo settings

| Variable | Required | Default | Notes |
|---|---|---|---|
| `MCP_YAHOO_ENABLED` | to use the page | off | `1` turns on the token file store |
| `MCP_YAHOO_PAGES` | no | off | `1` turns on `/yahoo/connect` and `/yahoo/status`. Only needed while adding or reconnecting an inbox, so leave it off otherwise. While off they return 404 to everyone |
| `MCP_YAHOO_CLIENT_ID` | yes | | Yahoo OAuth client ID |
| `MCP_YAHOO_REDIRECT_URI` | no | `http://127.0.0.1` | Must be accepted by Yahoo for that client |
| `MCP_YAHOO_SCOPE` | no | `mail-w` | Only `mail-w` / `mail-r` accepted |
| `MCP_YAHOO_TOKEN_DIR` | no | `/data/yahoo` | Files are named after `MCP_EMAIL_SERVER_ACCOUNT_NAME` |
| `MCP_YAHOO_AUTH_ENDPOINT` / `_TOKEN_ENDPOINT` | no | Yahoo endpoints | Must be https |
| `MCP_YAHOO_FLOW_TTL_SECONDS` | no | `600` | How long the connect page stays valid |

The existing `MCP_XOAUTH2_*` settings stay: `MCP_XOAUTH2_ENABLED=1` and `MCP_XOAUTH2_USER` still decide which IMAP login uses XOAUTH2.

## Settings

| Variable | Required | Default | Notes |
|---|---|---|---|
| `MCP_REMOTE_AUTH` | yes | off | `1` to turn this on |
| `MCP_REMOTE_PUBLIC_URL` | yes | | `https://<your host>` with no path. Issuer = this, resource = this + `/mcp` |
| `MCP_REMOTE_OWNER_PASSWORD` | yes | | 16+ chars. The only password the login page accepts |
| `MCP_REMOTE_CLIENT_ID` | yes | | 8+ chars. Paste into ChatGPT's OAuth settings |
| `MCP_REMOTE_CLIENT_SECRET` | yes | | 16+ chars. Paste into ChatGPT's OAuth settings |
| `MCP_REMOTE_CLIENT_AUTH_METHOD` | no | `client_secret_post` | Or `client_secret_basic` if ChatGPT's token call fails with "Client secret is required" |
| `MCP_REMOTE_REDIRECT_URIS` | yes | | Comma-separated. Copy the exact redirect URL ChatGPT shows on the plugin form |
| `MCP_REMOTE_TRUSTED_PROXIES` | yes | | Reverse proxy IP(s). `X-Real-IP` is only read from these. A request from any other peer that carries `X-Real-IP` / `X-Forwarded-For` / `Forwarded` is denied |
| `MCP_REMOTE_LOGIN_ALLOWED_CIDRS` | yes | | Where the login page works. Keep it tight, e.g. your exact LAN `/24` plus `100.64.0.0/10` (Tailscale). Don't use whole RFC 1918 ranges |
| `MCP_REMOTE_SCOPE` | no | `mail` | |
| `MCP_REMOTE_ACCESS_TOKEN_TTL` | no | `3600` | seconds |
| `MCP_REMOTE_REFRESH_TOKEN_TTL` | no | `2592000` | seconds (30 days) |
| `MCP_REMOTE_OPENAI_REFRESH_SECONDS` | no | `3600` | How often to re-fetch OpenAI's list (min 300). OpenAI publishes no update schedule and calls the list best effort |
| `MCP_REMOTE_LOCKOUT_ATTEMPTS` / `_SECONDS` | no | `5` / `900` | Global lockout for wrong passwords |
| `MCP_REMOTE_EXTRA_MCP_CIDRS` | no | none | Extra CIDRs for `/mcp` + `/token`. Testing only |

Also set the normal transport settings: `MCP_HOST=0.0.0.0`, `MCP_PORT=9557` and `MCP_ALLOWED_HOSTS=<your host>` (the SDK's Host check).

Generate secrets with `openssl rand -base64 32`. Keep them in a root-only env file on the server, never in git.

## Keep the mail index across restarts

The first `list_emails_metadata` call reads the headers of the whole mailbox into a local index (`db.sqlite3`, next to the config file). If that sits in the container's temp space, every restart rebuilds it. Put it on the writable volume:

```
MCP_EMAIL_SERVER_CONFIG_PATH=/data/config.toml
```

The file itself doesn't need to exist. The folder must be private to the container user (0700). The index holds senders, recipients and subjects, not bodies, so treat backups of it as private. It's safe to delete: the server rebuilds it.

## Reverse proxy (Nginx Proxy Manager)

- Forward to the container on port 9557, with websockets support on.
- NPM sends `X-Real-IP $remote_addr`. Put NPM's IP in `MCP_REMOTE_TRUSTED_PROXIES`.
- **Required NPM fix:** NPM's global `nginx.conf` enables nginx `realip` for private and CDN (Cloudflare, CloudFront) ranges, reading `X-Real-IP` from the client. So a LAN device or a CDN-routed request can set its own `X-Real-IP` (for example an OpenAI IP or a LAN IP), and NPM passes it on as `$remote_addr`. Turn that off for this host. In the proxy host's **Advanced** tab add `real_ip_header X-Unused-<random string>;`, using a random name only you know, so `$remote_addr` is always the real peer. Test it: from the LAN, `curl -H 'X-Real-IP: <an OpenAI IP>' https://<host>/mcp` must return 403.
- Only the proxy should be able to reach port 9557. Block it from everything else with a firewall (the app still checks: an unknown peer sending forwarding headers is denied).
- Don't add an NPM access list. The app does the IP filtering per path.

## ChatGPT setup

1. Plugins -> Add -> Add custom MCP server. Server URL: `https://<your host>/mcp`. Authentication: OAuth.
2. Copy the redirect URL shown on the form into `MCP_REMOTE_REDIRECT_URIS` and restart.
3. In advanced OAuth settings, enter the client ID and secret.
4. Connect. A browser tab opens the login page (only works on LAN / Tailscale). Enter the owner password.

After a container restart, tokens are gone: reconnect in ChatGPT and sign in again.

## Limits

- If ChatGPT tool calls fail with 403, check the logs for `IP gate denied POST /mcp from <ip>`: OpenAI sometimes calls from IPs before they're in its list. The next hourly refresh usually fixes it.

- The wrong-password lockout is global, so anyone inside the login CIDRs can keep the owner locked out (but can't log in). Keep the CIDRs tight.
- OpenAI's IPs are shared by all ChatGPT users. The gate only proves a call came from ChatGPT, so OAuth is what proves it's you.
- The SDK doesn't send the RFC 9207 `iss` value in the authorization response, so ChatGPT may show a per-connector `/connector/oauth/<id>` redirect URL. Use whatever it shows.

## Yahoo (or other) IMAP login with OAuth2 instead of a password

Code: `mcp_email_server/xoauth2.py`, hooked into `_imap_login()` in `mcp_email_server/emails/classic.py`. Tests: `tests/test_xoauth2.py`.

When `MCP_XOAUTH2_ENABLED=1`, IMAP logins for `MCP_XOAUTH2_USER` use `AUTHENTICATE XOAUTH2` with an access token from the provider instead of `LOGIN`. Every other account still uses its password.

| Variable | Required | Default | Notes |
|---|---|---|---|
| `MCP_XOAUTH2_ENABLED` | yes | off | `1` to turn this on |
| `MCP_XOAUTH2_USER` | yes | | The IMAP user (email) this applies to. Must equal the account's user name |
| `MCP_XOAUTH2_CLIENT_ID` | yes | | OAuth app client ID |
| `MCP_XOAUTH2_CLIENT_SECRET` | depends | | OAuth app client secret. Sent in the form body. Leave empty for a public client (tested with Yahoo) |
| `MCP_XOAUTH2_REFRESH_TOKEN` | yes | | First refresh token. A saved rotated token in the state file wins over this |
| `MCP_XOAUTH2_REDIRECT_URI` | Yahoo: yes | | The redirect URI the app was registered with |
| `MCP_XOAUTH2_TOKEN_ENDPOINT` | no | Yahoo's `https://api.login.yahoo.com/oauth2/get_token` | https only |
| `MCP_XOAUTH2_STATE_PATH` | recommended | | Writable file for a rotated refresh token (saved 0600). In Docker, a small volume owned by the container user |
| `MCP_XOAUTH2_REFRESH_MARGIN_SECONDS` | no | `300` | Refresh this long before expiry |

The account itself still needs `MCP_EMAIL_SERVER_PASSWORD` set to any placeholder (the env account needs a non-empty password). It's never sent when XOAUTH2 applies.

Behaviour: one access token is cached and shared, refreshed under a lock. If IMAP rejects the token, the cache is cleared so the next call gets a new one. Token errors only show the provider's error code (e.g. `invalid_grant`), never tokens or secrets.

If you see `IMAP XOAUTH2 token refresh failed: ... (invalid_grant)`, the refresh token was revoked or expired. The read tools return this error to ChatGPT with "reconnect Yahoo at /yahoo/connect", and it's logged as `XOAUTH2 token refresh failed`. Other token errors are logged too, but ChatGPT only sees a generic failure. Reconnect on that page. Without `MCP_YAHOO_ENABLED`, set a new `MCP_XOAUTH2_REFRESH_TOKEN` instead.

Safety details: XOAUTH2 command lines are dropped from `aioimaplib` and `asyncio` logs, and the IMAP wire logger is held at INFO or above, because the token travels base64-encoded and aioimaplib's own masking misses it. After a failed refresh the module waits 2 minutes (15 minutes after `invalid_grant`) before calling the provider again. The state file remembers which env token it came from: setting a new `MCP_XOAUTH2_REFRESH_TOKEN` replaces a saved one. SMTP still logs in with the password, so sending from an XOAUTH2-only account isn't supported.

## Mail engine (fast reads and search)

Off by default. With `MCP_MAIL_ENGINE_ENABLED=1` the server keeps one index of the mailbox in memory and answers from it. Each call first asks the mail server what changed in every folder (one round trip), so results are never older than about 5 seconds.

| Variable | Default | Meaning |
|---|---|---|
| `MCP_MAIL_ENGINE_ENABLED` | off | Turn it on |
| `MCP_MAIL_ENGINE_CACHE_PATH` | empty | SQLite file (0600) for headers, read/starred/replied flags and attachment names, so a restart is quick. About 1.3 MB per 1,000 emails. Empty keeps everything in memory. Safe to delete |
| `MCP_MAIL_ENGINE_TIMEZONE` | `UTC` | For dates without an offset, and for dates in results |
| `MCP_MAIL_ENGINE_SYNC_SECONDS` | 60 | Background check, which also keeps the connections alive |
| `MCP_MAIL_ENGINE_MAX_MESSAGES` | 0 | Newest messages indexed per folder. 0 = all of them |
| `MCP_MAIL_ENGINE_WARM_BODIES` | 1000 | Newest messages whose text stays in memory for search and previews |
| `MCP_MAIL_ENGINE_BODY_CACHE_MB` | 24 | Memory for recently read messages |

- **Tools:** `list_emails_metadata`, `get_emails_content` and `list_mailboxes` are replaced, `get_email_thread` is new, and the tag and allowlist tools are hidden. `account_name` is optional when there is one account. Refresh the plugin's tools in ChatGPT after turning it on.
- **Read-only:** folders are opened with `EXAMINE`, so reading can't change flags. The sender allowlist still applies.
- **Privacy:** message text is only ever in memory. Logs hold tool names, durations and counts.
- **Drafts:** `save_draft` and `draft_reply` appear only when `MCP_EMAIL_SERVER_ALLOWED_MUTATIONS` includes `draft`. Neither can send. Any draft with a recipient also needs `MCP_EMAIL_SERVER_ALLOWED_RECIPIENTS` (`*` for anyone), because an empty list blocks it. That list alone doesn't allow sending, which needs the `send` permission and SMTP settings too. Saving reuses an open connection and is never retried once it has started, so a dropped connection can't save a draft twice. With only `draft` granted, every other write tool stays hidden.
- **HTTP:** requests are stateless, because ChatGPT opens a new session for every call.
- **Connections:** two per account, both kept open.
- **Big mailboxes:** the newest emails work within seconds of connecting. The rest load in the background, newest first: the email list, then text for previews, then attachment names. Everything is saved as it goes, so a restart or dropped connection carries on. Until it's done, ChatGPT is told that older emails may be missing.
- **More than 10,000 emails in a folder:** Yahoo hides the older ones unless the client turns on `UIDONLY` (RFC 9586). The engine does that on every connection, and refuses to carry on without it, because the short view would make old mail look deleted.
- **Changes to old mail:** each check looks at the newest 300 emails of a folder. When the server's totals don't add up after that, the whole folder is checked again in the background, at most every 10 minutes.
- **Checking on it:** with `MCP_YAHOO_PAGES=1`, `/yahoo/status` shows progress per inbox (home and Tailscale only, no password, addresses partly hidden). The logs have a `Mail load:` line every 15 seconds while it works, and one for every failure with the reason and the next attempt.
- **Attachments:** `get_attachment` puts the file itself in the tool result (an MCP embedded resource), so ChatGPT can read it, convert it or offer it as a download. ChatGPT asks the user first. One call can hand over several small files, from up to 10 emails. Files over 700 KB go in pieces, up to 26 MB in total, and the last piece has a SHA-256 to check against. OpenAI receives every file it asks for.
- **What it never does with them:** open, unpack, scan or run them, write them to disk, or log their names. Files stay in memory for up to 3 minutes after they were last used, 12 files or about 64 MB at most. To save waiting, the server starts fetching up to 3 attached files when a search finds 5 emails or fewer or when up to 3 emails are read, and fetches the next pieces of a big file ahead of time. A file fetched this way only goes to OpenAI if ChatGPT asks for it. There is no virus scan, and the result says so.
- **Common words:** Yahoo returns at most the newest 1,000 matches for a text search. ChatGPT is told when that happens.
- **Timing:** look for `tool=` (time per tool call, and how much of it was IMAP) and `http POST /mcp` in the logs.

## Several inboxes

Off by default. With `MCP_YAHOO_MULTI_ACCOUNT=1` one server holds several Yahoo inboxes, and every ChatGPT login belongs to exactly one of them. Needs `MCP_YAHOO_ENABLED=1` and `MCP_MAIL_ENGINE_ENABLED=1`, otherwise the server refuses to start.

1. **Connect each inbox** at `/yahoo/connect` (needs `MCP_YAHOO_PAGES=1`): type the address, enter the owner password, approve it at Yahoo while signed in as that address. No restart needed. Up to 10.
2. **Link each ChatGPT account:** add the plugin there, add its redirect URL to `MCP_REMOTE_REDIRECT_URIS` (comma-separated, then restart), sign in with the owner password and pick the inbox.

- **How it's locked:** the inbox comes from the checked login token on every request, never from what ChatGPT sends. Naming another inbox is refused. A login without a connected inbox gets nothing.
- **What ChatGPT sees:** only the mail engine's tools, without an `account_name` option. Everything that could list accounts is removed.
- **Where inboxes are kept:** one token file each in `MCP_YAHOO_TOKEN_DIR`. The account from the environment is the first inbox, and the others copy its mail server and permissions. New ones get an opaque id, which is what shows up in logs.
- **Moving an inbox to another ChatGPT account:** reconnect the plugin and pick again.
- **Removing one:** delete its token file. Its logins stop working straight away. Restart to stop its background check too.
- **Owner password:** anyone who has it can pick any inbox, so this is for one owner's accounts, not for sharing with other people.

### Stay logged in across restarts

| Variable | Default | Meaning |
|---|---|---|
| `MCP_REMOTE_LOGINS_PATH` | empty | File (0600) that keeps ChatGPT's logins. Empty keeps them in memory, so a restart logs out |

It holds hashes, so it can't be used to log in. Changing the owner password or client secret, or deleting the file, logs everyone out at the next restart.
