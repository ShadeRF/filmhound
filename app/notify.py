"""Release alerts (Discord, ntfy, Pushover, or a generic JSON webhook)."""
import base64
import logging
from urllib.parse import urlparse

import requests

from . import config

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
        if host in ("discord.com", "discordapp.com") and p.path.startswith("/api/webhooks/"):
            r = requests.post(target_url, json={"username": config.APP_NAME, "content": f"**{title}**\n{body}"[:2000]}, timeout=15)
            r.raise_for_status()
            sent.append("Discord")
        elif "ntfy" in host:
            r = requests.post(target_url, data=body.encode("utf-8"), headers={"Title": _header(title)}, timeout=15)
            r.raise_for_status()
            sent.append("ntfy")
        else:
            r = requests.post(target_url, json={"app": config.APP_NAME, "title": title, "message": body,
                                                "items": items or []}, timeout=15)
            r.raise_for_status()
            sent.append("webhook")
    if po_tok and po_usr:
        r = requests.post("https://api.pushover.net/1/messages.json", data={
            "token": po_tok,
            "user": po_usr,
            "title": f"{config.APP_NAME}: {title}",
            "message": body[:1024],
        }, timeout=15)
        r.raise_for_status()
        sent.append("Pushover")
    return sent
