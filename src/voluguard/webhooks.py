"""Webhook notification delivery via stdlib urllib.request."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

from voluguard.engine import format_alerts
from voluguard.models import Alert


def detect_webhook_type(url: str) -> str:
    """Infer webhook payload format from destination URL."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    if "slack.com" in host:
        return "slack"
    if "discord.com" in host or "discordapp.com" in host:
        return "discord"
    return "json"


def build_webhook_payload(alerts: Sequence[Alert], webhook_type: str = "json") -> dict[str, Any]:
    """Build a Slack, Discord, or generic JSON webhook payload."""
    lines = format_alerts(alerts)
    summary = f"VoluGuard: {len(alerts)} alert(s) triggered\n" + "\n".join(
        f"- `{line}`" for line in lines
    )
    if webhook_type == "slack":
        return {"text": summary}
    if webhook_type == "discord":
        return {"content": summary}
    if webhook_type == "json":
        return {
            "count": len(alerts),
            "alerts": [a.to_dict() for a in alerts],
        }
    raise ValueError(f"Unsupported webhook type: {webhook_type!r}")


def send_webhook(
    url: str,
    alerts: Sequence[Alert],
    webhook_type: str = "auto",
    timeout_seconds: float = 10.0,
    opener: Callable[..., Any] | None = None,
) -> int:
    """POST alert notifications to an HTTP/HTTPS webhook. Returns HTTP status code."""
    if not alerts:
        return 0

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid webhook URL (must be http/https): {url!r}")

    resolved_type = detect_webhook_type(url) if webhook_type == "auto" else webhook_type
    payload = build_webhook_payload(alerts, webhook_type=resolved_type)
    body = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "voluguard/0.2.0"},
        method="POST",
    )
    open_fn = opener if opener is not None else urllib.request.urlopen
    with open_fn(req, timeout=timeout_seconds) as resp:
        return int(getattr(resp, "status", 200))
