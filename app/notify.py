"""Release alerts (Discord, ntfy, Pushover, or a generic JSON webhook)."""
import base64
import logging
from urllib.parse import urlparse

import requests

from . import config
from .clients import APIError

log = logging.getLogger(config.APP_NAME.lower())


def _header(text):
    """HTTP headers only carry Latin-1; anything else (curly quotes, Japanese titles) goes in the encoded form
    ntfy understands, rather than failing the whole alert."""
    try:
        text.encode("latin-1")
        return text
    except UnicodeEncodeError:
        return "=?UTF-8?B?" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "?="


def configured():
    return bool(config.NOTIFY_URL or (config.NOTIFY_PUSHOVER_TOKEN and config.NOTIFY_PUSHOVER_USER))


def _post(service, url, **kw):
    """POST to an alert service. Its address often holds the secret (a Discord webhook, an ntfy topic), so a
    failure names only the service and its answer, never the address."""
    try:
        r = requests.post(url, timeout=15, **kw)
    except requests.RequestException:
        raise APIError(f"Couldn't reach {service}") from None
    if not r.ok:
        raise APIError(f"{service} answered {r.status_code}")
    return r


def send(title, lines, items=None, url=None, pushover_token=None, pushover_user=None):
    """Deliver a notification to every configured target. Raises on error (used by Test)."""
    body = "\n".join(lines) if isinstance(lines, (list, tuple)) else str(lines)
    sent = []
    target_url = (config.NOTIFY_URL if url is None else url or "").strip()
    po_tok = (config.NOTIFY_PUSHOVER_TOKEN if pushover_token is None else pushover_token or "").strip()
    po_usr = (config.NOTIFY_PUSHOVER_USER if pushover_user is None else pushover_user or "").strip()
    if target_url:
        if target_url.lower().startswith("ntfy://"):
            target_url = "https://" + target_url[7:]
        elif "://" not in target_url:   # typed without https://, e.g. ntfy.sh/your-topic
            target_url = "https://" + target_url
        p = urlparse(target_url)
        host = (p.hostname or "").lower()
        if p.scheme not in ("http", "https") or not host:
            raise APIError("Enter an http:// or https:// address")
        if host in ("discord.com", "discordapp.com") and p.path.startswith("/api/webhooks/"):
            _post("Discord", target_url, json={"username": config.APP_NAME, "content": f"**{title}**\n{body}"[:2000]})
            sent.append("Discord")
        elif "ntfy" in host:
            _post("ntfy", target_url, data=body.encode("utf-8"), headers={"Title": _header(title)})
            sent.append("ntfy")
        else:
            _post("The webhook", target_url, json={"app": config.APP_NAME, "title": title, "message": body, "items": items or []})
            sent.append("webhook")
    if po_tok and po_usr:
        _post("Pushover", "https://api.pushover.net/1/messages.json", data={
            "token": po_tok,
            "user": po_usr,
            "title": f"{config.APP_NAME}: {title}",
            "message": body[:1024],
        })
        sent.append("Pushover")
    return sent
