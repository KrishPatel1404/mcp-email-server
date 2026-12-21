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
| Run HTTP server | `uv run mcp-email-server streamable-http --host 127.0.0.1 --port 9557` (endpoint `/mcp`) |

**Hooks:** this clone uses `git config core.hooksPath .githooks` for the fork's secret-blocking hook. `pre-commit install` (part of `make install`) refuses to install while that is set, so run `uv run pre-commit run -a` yourself (or `make check`) before committing.

The AnyCap section in AGENTS.md is for the upstream maintainer. It isn't used here.

## Where the HTTP transport lives

- `mcp_email_server/app.py`: `mcp = EmailMCP(...)` (a subclass of the MCP SDK's `FastMCP`), with tools and lifespan.
- `mcp_email_server/cli.py`: the `streamable_http` command calls `_configure_http_transport()` (host, port, Host/Origin `TransportSecuritySettings`) and then `mcp.run(transport="streamable-http")`. Upstream has **no auth** on HTTP. Its docs say to add auth at the proxy.
- The MCP SDK's built-in OAuth server (`mcp.server.auth`: `OAuthAuthorizationServerProvider`, `AuthSettings`, `FastMCP(auth_server_provider=..., auth=...)`) is what the fork builds on. Reference: the SDK's `examples/servers/simple-auth` on the `v1.x` branch.

## Fork goal

Use one Yahoo Mail inbox from ChatGPT (web + phone) as a **ChatGPT custom MCP server**:

ChatGPT servers -> public HTTPS domain -> home reverse proxy (Nginx Proxy Manager) -> this server in a Docker container -> Yahoo IMAP (XOAUTH2 refresh token, since there is no app password).

ChatGPT custom MCP only supports OAuth (authorization code + PKCE S256) or no auth. It can't send API keys or custom headers.

## Fork plan (approved)

1. Add **OAuth** using the SDK's built-in OAuth server, with a login page that checks one owner password.
2. Add an **IP gate** so only OpenAI's connector IPs can reach the MCP.
3. **GitHub Actions** builds the image and pushes it to `ghcr.io/krishpatel1404/mcp-email-server`.
4. Deploy as a Docker container on Krish's home server, behind NPM, then connect it in ChatGPT web.

All 4 steps are done and live. Progress tracking lives in Krish's private notes (see "Private notes" below).

## Fork: Yahoo IMAP via OAuth2

Yahoo login uses XOAUTH2 with a refresh token (`mcp_email_server/xoauth2.py`, `MCP_XOAUTH2_*`), not an app password. See `REMOTE_AUTH.md`. Tokens and the client secret are secrets: never in logs, errors, tests or git.

## Fork security rules (the build must meet all of these)

- **Dynamic client registration off.** There is one static client ID + secret from env, entered in ChatGPT's Advanced OAuth settings. `/register` must not exist.
- **Redirect URI allowlist:** only the ChatGPT redirect URL shown on the plugin form (`https://chatgpt.com/connector_platform_oauth_redirect` or a `https://chatgpt.com/connector/oauth/<id>` one).
- **Login page (`/authorize`, `/login`) only from private ranges** (LAN + Tailscale `100.64.0.0/10`), set by env.
- **Lockout:** about 5 wrong passwords -> 15 min lockout. Compare passwords in constant time.
- **IP gate on `/mcp` and `/token`:** only OpenAI ranges from `https://openai.com/chatgpt-connectors.json`. Refresh hourly (`MCP_REMOTE_OPENAI_REFRESH_SECONDS`, default 3600). If a refresh fails, keep the last good list and never fail open.
- **Client IP:** trust `X-Real-IP` / `X-Forwarded-For` only when the direct peer is the configured proxy IP. Otherwise use the socket peer.
- **Tokens:** short access tokens (about 1 h) plus refresh tokens, opaque and random, kept in memory (a restart logs out, which is fine). PKCE S256 required. Check the `resource` / audience.
- `/.well-known/oauth-protected-resource` and `/.well-known/oauth-authorization-server` stay public. ChatGPT needs them, and they hold no secrets.
- The new behaviour is **opt-in via env/flags**, so stdio and default upstream behaviour stay unchanged.
- Yahoo runs read-only in deployment (`MCP_EMAIL_SERVER_ALLOWED_MUTATIONS=''`). Sending stays off.

## Fork working rules

- **Never commit secrets:** no env files, keys, db files, real passwords, tokens or app passwords. This includes test fixtures: use obvious fakes. `.gitignore` and `.githooks/pre-commit` enforce it, and GitHub push protection is on. If the hook blocks a commit, remove the secret. Never bypass the hook with `--no-verify`.
- **No personal details in the repo:** no home IPs, domains, hostnames or account names. The repo is public. Deployment values belong in the server's env file only.
- **Keep fork code isolated** in new modules (`remote_auth/`, `xoauth2.py`), with the smallest possible hooks (`cli.py` `streamable_http`, `emails/classic.py` `_imap_login`), so `git fetch upstream && git merge upstream/main` stays easy.
- Upstream's own workflows are disabled on the fork. Only the fork's image-build workflow should run.
- Ask Krish before pushing, changing repo settings or deploying anything.

## Private notes (`docs/private/`, gitignored)

Krish's deployment notes live in `docs/private/`. It is listed in `.gitignore` and must never be committed or quoted in tracked files, because it holds personal details (IPs, domains, hostnames). The rest of `docs/` is upstream's mkdocs site and stays tracked.

- `RECAP.md`: short summary of everything built
- `PROGRESS.md`: decisions, steps, change log with undo, all findings
- `README.md`: deployment doc (files, env names, commands, re-login, updates, troubleshooting)
- `REVIEW-2026-12-21.md`: 21 open review findings, with checkboxes
- `UNDO.md`: full teardown (Yahoo access, ChatGPT, NPM, Cloudflare, CT, repo, GHCR, local files)
- `research/`: ChatGPT custom MCP and Yahoo OAuth research
- `homelab-*.md`, `plan.html`: memory notes and the early (outdated) plan

The original copies live in Krish's thinking notes repo (`projects/homelab/yahoo-mcp/`). If you change one, update both.
