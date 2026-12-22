"""``/yahoo/status``: how far each inbox has got with loading. Home and Tailscale only (see ``LOGIN_PATHS``).

There is no password, so it shows counts and partly hidden addresses, and nothing from any email.
"""

from __future__ import annotations

import html

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from mcp_email_server.mail_engine.progress import Progress, duration
from mcp_email_server.mail_engine.tools import MailTools

STATUS_PATH = "/yahoo/status"
REFRESH_SECONDS = 5


def masked(address: str) -> str:
    name, _, domain = address.partition("@")
    return f"{name[:2]}***@{domain}"


def _inbox(address: str, progress: Progress, emails: int) -> str:
    if progress.finished:
        state = f"Up to date, {emails:,} emails"
    else:
        left = progress.seconds_left
        state = f"{progress.step.capitalize()}: {progress.done:,} of {progress.total:,} ({progress.percent}%)"
        state += f", about {duration(left)} left" if left is not None else ""
    lines = [f"<h2>{html.escape(masked(address))}</h2>", f"<progress max='100' value='{progress.percent}'></progress>"]
    lines.append(f"<p>{html.escape(state)}</p>")
    if progress.error:
        retry = f" Trying again in {duration(progress.retry_in)}." if progress.retry_in else " Trying again now."
        lines.append(f"<p class='bad'>Problem: {html.escape(progress.error)}.{retry}</p>")
    if progress.skipped:
        lines.append(f"<p>{progress.skipped:,} emails could not be read and were skipped.</p>")
    return "".join(lines)


class StatusPage:
    def __init__(self, tools: MailTools) -> None:
        self._tools = tools

    async def page(self, _request: Request) -> Response:
        inboxes = "".join(_inbox(*item) for item in self._tools.status()) or "<p>No inbox is connected.</p>"
        return HTMLResponse(
            "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
            f"<meta http-equiv='refresh' content='{REFRESH_SECONDS}'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'><title>Inbox status</title>"
            "<style>body{font:16px system-ui,sans-serif;max-width:560px;margin:8vh auto;padding:0 16px}"
            "h2{font-size:18px;margin:32px 0 8px}progress{width:100%;height:14px}p{margin:6px 0}.bad{color:#b00020}"
            "@media(prefers-color-scheme:dark){body{background:#111;color:#eee}.bad{color:#ff8a80}}</style></head>"
            f"<body><h1>Inbox status</h1>{inboxes}</body></html>",
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )
