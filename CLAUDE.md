# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

This is Krish's **fork** of `Wh1isper/mcp-email-server` (`origin` = `KrishPatel1404/mcp-email-server`, `upstream` = Wh1isper). Upstream's own guidance is imported below and still applies, except where the fork sections override it.

@AGENTS.md

## Commands

| Task | Command |
|---|---|
| Set up env | `uv sync` (see the hooks note below before `make install`) |
| Lint, format, types, deps | `make check` |
| All tests | `make test` |
| One test | `uv run pytest tests/test_cli.py::test_name -vv` |
| E2E (GreenMail container) | `make test-e2e` |
| Docs build | `make docs-test` |
| Local container | `make container-check` |
| Fork tests only (about 1 s) | `uv run pytest tests/test_remote_auth.py tests/test_xoauth2.py tests/test_yahoo_oauth.py tests/test_yahoo_connect.py tests/test_read_only_catalog.py tests/test_mail_engine.py tests/test_mail_loading.py tests/test_attachments.py tests/test_multi_account.py -q --no-cov` |
| Run HTTP server | `uv run mcp-email-server streamable-http --host 127.0.0.1 --port 9557` (endpoint `/mcp`) |

**Hooks:** this clone uses `git config core.hooksPath .githooks` for the fork's secret-blocking hook. `pre-commit install` (part of `make install`) refuses to install while that is set, so run `uv run pre-commit run -a` yourself (or `make check`) before committing.

**Known local test failures (not ours, checked 2026-12-22):** 5 upstream tests fail on macOS with or without the fork code: 1 in `test_managed_cli.py`, 1 in `test_mutation_class_policy.py`, 3 in `test_web_ui_management.py`. `test_docs.py` (1 test) also fails here because mkdocs picks up the gitignored `docs/private/`. Anything else failing is a real regression.

**Never run `mkdocs gh-deploy` or publish a local `site/` from this clone.** A local docs build includes `docs/private/`.

The AnyCap section in AGENTS.md is for the upstream maintainer. It isn't used here.

## Where the HTTP transport lives

- `mcp_email_server/app.py`: `mcp = EmailMCP(...)` (a subclass of the MCP SDK's `FastMCP`), with tools and lifespan.
- `mcp_email_server/cli.py`: the `streamable_http` command calls `_configure_http_transport()` (host, port, Host/Origin `TransportSecuritySettings`) and then `mcp.run(transport="streamable-http")`. Upstream has **no auth** on HTTP. Its docs say to add auth at the proxy.
- The MCP SDK's built-in OAuth server (`mcp.server.auth`: `OAuthAuthorizationServerProvider`, `AuthSettings`, `FastMCP(auth_server_provider=..., auth=...)`) is what the fork builds on. Reference: the SDK's `examples/servers/simple-auth` on the `v1.x` branch.

## Fork code map

| File | What it does |
|---|---|
| `remote_auth/settings.py` | `MCP_REMOTE_*` env settings and validation |
| `remote_auth/ipgate.py` | IP gate. A new route must be added to `OPENAI_PATHS` or `LOGIN_PATHS`, or it returns 404 |
| `remote_auth/provider.py` | OAuth provider, `/login` page, shared password check and lockout, in-memory tokens. Token subject is `owner`, or the inbox id with several inboxes |
| `remote_auth/server.py` | Wires it all together (`serve`), and hides 13 write tools when no mutations are granted (`READ_ONLY_HIDDEN_TOOLS`) |
| `remote_auth/logins.py` | Optional file that keeps ChatGPT's logins across restarts, as hashes (`MCP_REMOTE_LOGINS_PATH`) |
| `yahoo_accounts.py` | Several inboxes (`MCP_YAHOO_MULTI_ACCOUNT`, opt-in): the list of inboxes, and adding them to the runtime settings. `lock_to_inbox` in `remote_auth/server.py` ties each login to one |
| `remote_auth/yahoo_connect.py` | `/yahoo/connect` page: password, Yahoo link, paste the redirect URL, IMAP check, save |
| `remote_auth/status_page.py` | `/yahoo/status`: how far each inbox has loaded |
| `yahoo_oauth.py` | `MCP_YAHOO_*` settings, PKCE, redirect parsing, code exchange, mail-only scope check |
| `yahoo_tokens.py` | One token file per account (`<token dir>/<account>.json`, 0600) |
| `mail_engine/` | Warm index and the tools ChatGPT sees (`MCP_MAIL_ENGINE_*`, opt-in). `attachments.py` handing files to ChatGPT, `connection.py` reused connections, `drafts.py` saving drafts, `engine.py` sync, background loading and reading, `progress.py` how far loading is, `search.py` filters, `structure.py` MIME parts, `store.py` disk cache, `tools.py` tools |
| `xoauth2.py` | `MCP_XOAUTH2_*` settings, access token cache and refresh. One manager per inbox |

Hooks into upstream files: `cli.py` (`--remote-auth`), `emails/classic.py` (`_imap_login`) and `config.py` (`_inject_env_account`).

If upstream adds a write tool, add it to `READ_ONLY_HIDDEN_TOOLS`. The current test only checks that listed names exist, not that new write tools are listed.

**Yahoo IMAP facts (measured 2026-12-22):** one round trip is about 0.4 s. `LIST-STATUS` reports every folder's change counter in one. `BODYSTRUCTURE` is slow (about 85 ms per message), so attachment names are cached on disk. `SEARCH HEADER` is refused, which is why the classic `has_attachment` filter fails. `SEARCH TEXT` looks inside PDFs, matches whole words, and silently ignores a word it has no match for.

**Yahoo and big folders (measured 2026-12-22):** without `ENABLE UIDONLY` a folder looks like it has 10,000 emails at most. With it, rows come back as `UIDFETCH`, which aioimaplib drops (`read_uidfetch` in `connection.py` fixes that), and sequence numbers are refused. `(PARTIAL -1:-500)` pages newest first. A plain `SEARCH` silently stops at 1,000. A refused command costs about 4 s. Never fetch more than 500 rows at once: aioimaplib parses recursively and breaks for good near 1,000.

**Why the classic path is slow** (still used when the mail engine is off): every operation in `emails/classic.py` opens its own IMAP connection, and `adapters/reads.py` `get_content` does that once per email. Listing also fetches every date in the mailbox before picking a page. Speed plan: `docs/private/planning/speed.md`.

## Fork goal

Use one Yahoo Mail inbox from ChatGPT (web + phone) as a **ChatGPT custom MCP server**:

ChatGPT servers -> public HTTPS domain -> home reverse proxy (Nginx Proxy Manager) -> this server in a Docker container -> Yahoo IMAP (XOAUTH2 refresh token, since there is no app password).

ChatGPT custom MCP only supports OAuth (authorization code + PKCE S256) or no auth. It can't send API keys or custom headers.

## Fork status (2026-12-22)

Live with reads and drafts only, running code from `45d361e` with whole-mailbox loading, the mail engine, several inboxes and saved logins on. Yahoo is connected through `/yahoo/connect`. `TODO.md` is the task list: what's done, what's left, in order. Update it when something changes.

The original 4-step plan is done:

1. Add **OAuth** using the SDK's built-in OAuth server, with a login page that checks one owner password.
2. Add an **IP gate** so only OpenAI's connector IPs can reach the MCP.
3. **GitHub Actions** builds the image and pushes it to `ghcr.io/krishpatel1404/mcp-email-server`.
4. Deploy as a Docker container on Krish's home server, behind NPM, then connect it in ChatGPT web.

Added since: the Yahoo connect page, per-account token files and write tool hiding. Next: speed, then multi-account.

- **A push to `main` that touches `mcp_email_server/**` builds and pushes `latest`.** Deploying is a separate manual step on the server.
- **Every container restart logs ChatGPT out** (its tokens are in memory). The Yahoo token and the mail index (`db.sqlite3`) are on disk in `/data` and survive.

## Fork: Yahoo IMAP via OAuth2

Yahoo login uses XOAUTH2 with a refresh token, not an app password. See `REMOTE_AUTH.md`.

- Connect or reconnect at `/yahoo/connect`. It and `/yahoo/status` are off (404) unless `MCP_YAHOO_PAGES=1`. Turn it on, restart, connect, then turn it off again.
- With `MCP_YAHOO_ENABLED=1`, the token file wins. `MCP_XOAUTH2_REFRESH_TOKEN` only seeds a first start.
- `MCP_XOAUTH2_ENABLED` and `MCP_XOAUTH2_USER` still decide which login uses XOAUTH2.
- Only mail scopes are allowed. Yahoo has no read-only mail scope we can get, so read-only is enforced by this server alone.

Tokens and the client secret are secrets: never in logs, errors, tests or git.

## Fork security rules (the build must meet all of these)

- **Dynamic client registration off.** There is one static client ID + secret from env, entered in ChatGPT's Advanced OAuth settings. `/register` must not exist.
- **Redirect URI allowlist:** only the ChatGPT redirect URL shown on the plugin form (`https://chatgpt.com/connector_platform_oauth_redirect` or a `https://chatgpt.com/connector/oauth/<id>` one).
- **Login, connect and status pages (`/authorize`, `/login`, `/yahoo/connect`, `/yahoo/connect/callback`, `/yahoo/status`) only from private ranges** (LAN + Tailscale `100.64.0.0/10`), plus the home public IP as a /32 for hairpin traffic. Set by env.
- **Several inboxes:** the inbox comes from the login token only, never from tool arguments. No valid inbox means refused, not a fallback. A new tool must be added to `ENGINE_TOOLS` or it is removed.
- **Lockout:** about 5 wrong passwords -> 15 min lockout. Compare passwords in constant time. The login and connect pages share one lockout.
- **IP gate on `/mcp` and `/token`:** only OpenAI ranges from `https://openai.com/chatgpt-connectors.json`. Refresh hourly (`MCP_REMOTE_OPENAI_REFRESH_SECONDS`, default 3600). If a refresh fails, keep the last good list and never fail open.
- **Client IP:** trust `X-Real-IP` / `X-Forwarded-For` only when the direct peer is the configured proxy IP. Otherwise use the socket peer.
- **Tokens:** short access tokens (about 1 h) plus refresh tokens, opaque and random, kept in memory, or on disk as hashes only when `MCP_REMOTE_LOGINS_PATH` is set (Krish's decision 2026-12-22). PKCE S256 required. Check the `resource` / audience.
- `/.well-known/oauth-protected-resource` and `/.well-known/oauth-authorization-server` stay public. ChatGPT needs them, and they hold no secrets.
- The new behaviour is **opt-in via env/flags**, so stdio and default upstream behaviour stay unchanged.
- Yahoo runs with drafts only in deployment (`MCP_EMAIL_SERVER_ALLOWED_MUTATIONS=draft`, Krish's decision 2026-12-22). Sending, deleting, moving and flag changes stay off.

## Fork working rules

- **Never commit secrets:** no env files, keys, db files, real passwords, tokens or app passwords. This includes test fixtures: use obvious fakes. `.gitignore` and `.githooks/pre-commit` enforce it, and GitHub push protection is on. If the hook blocks a commit, remove the secret. Never bypass the hook with `--no-verify`.
- **No personal details in the repo:** no home IPs, domains, hostnames or account names. The repo is public. Deployment values belong in the server's env file only.
- **Keep fork code isolated** in its own modules (see the code map), with the smallest possible hooks (`cli.py` `streamable_http`, `emails/classic.py` `_imap_login`), so `git fetch upstream && git merge upstream/main` stays easy.
- Upstream's own workflows are disabled on the fork. Only the fork's image-build workflow should run.
- Ask Krish before pushing, changing repo settings or deploying anything.

## Private notes (`docs/private/`, gitignored)

Krish's deployment notes live in `docs/private/`. It is listed in `.gitignore` and must never be committed or quoted in tracked files, because it holds personal details (IPs, domains, hostnames). The rest of `docs/` is upstream's mkdocs site and stays tracked.

- `FINAL-CHECKS.md`: every final check and security item, run once at the very end when Krish says so. Add new ones here, don't start them early
- `RECAP.md`: short summary of everything built
- `PROGRESS.md`: decisions, steps, change log with undo, all findings
- `README.md`: deployment doc (files, env names, commands, re-login, updates, troubleshooting)
- `REVIEW-2026-12-21.md`: 21 review findings with checkboxes (some fixed, see the status at the top)
- `planning/`: speed and multi-account plans, measurements, open questions, deploy steps, 2026-12-22 security review and session summary
- `timing.py`, `tool_timing.py`, `probe.py`: read-only Yahoo benchmarks
- `UNDO.md`: full teardown (Yahoo access, ChatGPT, NPM, Cloudflare, CT, repo, GHCR, local files)
- `research/`: ChatGPT custom MCP and Yahoo OAuth research
- `homelab-*.md`, `plan.html`: memory notes and the early (outdated) plan

The original copies live in Krish's thinking notes repo (`projects/homelab/yahoo-mcp/`). If you change one, update both. `RECAP.md`, `planning/` and the scripts only exist here.
