"""Security helpers shared by the web app: headers, cross-site request blocking, checking the address the app
was reached by, login throttling, secret redaction for logs and error messages, keeping saved keys on their own
server, and size-limited uploads."""
import asyncio
import html
import ipaddress
import logging
import re
import threading
import time
from urllib.parse import urlparse

import requests
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool
from urllib3.util import parse_url

from . import config

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
APP_HEADER = "x-hound"   # the app's own pages send this; another website can't without the server's permission
HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",                     # nobody can embed the app to trick clicks
    "Referrer-Policy": "no-referrer",              # don't leak your server's address to sites you click through to
    "Cross-Origin-Opener-Policy": "same-origin",
    # Only the app's own script runs. Images, previews and trailers come from many services, so those stay open.
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "img-src * data: blob:; media-src * data: blob:; font-src 'self' data:; "
                               "frame-src https://www.youtube-nocookie.com https://www.youtube.com https://open.spotify.com; "
                               "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
                               "frame-ancestors 'none'",
}


# ------------------------------------------------------------------ cross-site requests & headers

def _cross_site(request: Request):
    """True when a browser sent this from another website (a page you visited trying to drive the app)."""
    site = request.headers.get("sec-fetch-site")
    if site:
        return site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if origin == "null":   # a sandboxed frame or a page opened from a file: never the app itself
        return True
    if origin:
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
        return urlparse(origin).netloc.lower() != host.lower()
    return False   # not a browser (curl, scripts): nothing to protect against here


def _from_browser(request: Request):
    """Browsers always label their requests with one of these; curl and scripts don't."""
    h = request.headers
    return bool(h.get("origin") or h.get("sec-fetch-site") or h.get("cookie"))


# Names that can only ever lead to your own network: an IP address, localhost, a bare server name ("tower"),
# or a name under a suffix nobody can register on the internet. A website you visit can't point any of these at
# your server, which is the trick ("DNS rebinding") that would let its script use the app as if it were you.
_LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain", ".localhost", ".ts.net")


def _host_name(request: Request):
    host = (request.headers.get("host") or "").strip().lower()
    if host.startswith("["):   # [::1]:8788
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def host_allowed(request: Request, auth_on: bool):
    """With sign-in on, any address is fine: your session cookie never goes to another website's name.
    With it off, only local names and the ones listed in ALLOWED_HOSTS."""
    if auth_on:
        return True
    name = _host_name(request)
    if not name or name == "localhost" or "." not in name or name.endswith(_LOCAL_SUFFIXES):
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    allowed = {h.strip().lower().rstrip(".") for h in (config.ALLOWED_HOSTS or "").split(",") if h.strip()}
    return name.rstrip(".") in allowed


def blocked_host_page(request: Request):
    name = html.escape(_host_name(request))
    app = html.escape(config.APP_NAME)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": f"{app} isn't answering at {name} while sign-in is off. Open it by its IP address, "
                                       "then turn on sign-in or add this address in Settings → Sign-in."}, status_code=403)
    return HTMLResponse(f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{app}</title>
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#0e0d0c;color:#ece6dc;
font:15px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}}main{{width:min(520px,90vw)}}h1{{font-size:20px}}
code{{background:#1d1a17;padding:1px 5px;border-radius:4px}}</style></head><body><main>
<h1>Turn on sign-in to use {app} at {name}</h1>
<p>You opened {app} by the name <code>{name}</code> while sign-in is off. Without sign-in, a website you visit could
use that kind of address to control {app} as if it were you, so it only answers there once sign-in is on.</p>
<p>Open {app} by its IP address instead, for example <code>http://192.168.1.10:{request.url.port or 80}</code>. Then either:</p>
<ul><li>turn on sign-in in <b>Settings → Sign-in</b> (the safest choice if this address can be reached from the internet), or</li>
<li>add <code>{name}</code> under <b>Settings → Sign-in → Other addresses</b>, if only you can reach it.</li></ul>
</main></body></html>""", status_code=403)


async def middleware(request: Request, call_next):
    from . import auth   # imported here: auth uses config, which imports nothing from here
    path = request.url.path
    if not host_allowed(request, auth.enabled()) and path != "/api/health":
        return blocked_host_page(request)
    if path.startswith("/api/"):
        if request.method in UNSAFE and (_cross_site(request) or (_from_browser(request) and not request.headers.get(APP_HEADER))):
            return JSONResponse({"detail": "Blocked a request from another website"}, status_code=403)
        if request.headers.get("sec-fetch-site") in ("cross-site", "same-site"):   # reads too: nothing outside uses the API
            return JSONResponse({"detail": "Blocked a request from another website"}, status_code=403)
    resp = await call_next(request)
    for k, v in HEADERS.items():
        resp.headers.setdefault(k, v)
    return resp


# ------------------------------------------------------------------ login throttling

_fails = {}
_fails_lock = threading.Lock()
MAX_FAILS, WINDOW = 8, 15 * 60
# Wrong passwords from everyone together. Behind a trusted proxy (or from the LAN, which is trusted by default)
# a visitor can claim any address, so the per-address limit alone could be dodged by changing it every guess.
# Past this many, password checks take turns, one at a time after a pause, instead of being refused: guessing
# stays slow, and nobody can lock you out just by getting the password wrong on purpose.
MAX_FAILS_TOTAL = 40
SLOW_DELAY = 5
MAX_WAITING = 20     # checks queued for their turn; past this, "try again in a minute" rather than an endless queue
KEEP = 200           # remembered attempts per address (only the count within the window matters)
# Counters that aren't addresses are tuples, so no address a request claims (proxies pass on whatever text they're
# given) can ever land in them.
_ALL = ("everyone",)
CHANGE = ("changing sign-in",)  # one account, so one counter, whatever address a request claims
_slow_lane = asyncio.Lock()
_waiting = 0


def client_ip(request: Request):
    return request.client.host if request.client else "?"


def _recent(key, now):
    recent = [t for t in _fails.get(key, []) if now - t < WINDOW]
    _fails[key] = recent
    return recent


def _remember(ip, now):
    """Note a failed or pending attempt for this address and for everyone, keeping only the newest few."""
    for key in (ip, _ALL):
        lst = _fails.setdefault(key, [])
        lst.append(now)
        if len(lst) > KEEP:
            del lst[:-KEEP]


def change_attempt(ip):
    """Changing sign-in needs the current password: the same limit as signing in for this address. Returns
    (allowed, slow): past the account's own limit the check is slowed, never refused, so someone guessing can't
    stop you from changing the password (which is how you sign everyone else out)."""
    if not login_attempt(ip):
        return False, False
    with _fails_lock:
        now = time.time()
        slow = len(_recent(CHANGE, now)) >= MAX_FAILS
        lst = _fails.setdefault(CHANGE, [])
        lst.append(now)
        del lst[:-KEEP]
        return True, slow


def change_ok(ip):
    login_ok(ip)
    with _fails_lock:
        _fails.pop(CHANGE, None)


def login_blocked(ip):
    with _fails_lock:
        return len(_recent(ip, time.time())) >= MAX_FAILS


def queue_full():
    """True when checks are being slowed and the line of waiting ones is full. Asked before counting an attempt,
    so being turned away here never counts against you."""
    return _waiting >= MAX_WAITING and over_total()


def over_total():
    with _fails_lock:
        return len(_recent(_ALL, time.time())) >= MAX_FAILS_TOTAL


async def check_login(password, slow=False):
    """Check a password off the event loop; one at a time, after a pause, while there are many wrong ones about."""
    global _waiting
    from . import auth
    if slow or over_total():
        if _waiting >= MAX_WAITING:
            raise HTTPException(429, "Too many sign-in attempts right now. Try again in a minute.")
        _waiting += 1   # only ever changed on the event loop, so no lock is needed
        try:
            async with _slow_lane:
                await asyncio.sleep(SLOW_DELAY)
                return await run_in_threadpool(auth.check_password, password, config.AUTH_PASSWORD_HASH)
        finally:
            _waiting -= 1
    return await run_in_threadpool(auth.check_password, password, config.AUTH_PASSWORD_HASH)


def login_attempt(ip):
    """Count an attempt before checking the password, so many at once can't all slip past the limit.
    Returns False when this address has reached its limit. login_ok() takes the attempt back after a right password."""
    with _fails_lock:
        now = time.time()
        if len(_recent(ip, now)) >= MAX_FAILS:
            return False
        if len(_fails) > 1000:   # forget addresses whose failures are all old, so the list can't grow without end
            for old in [k for k, v in _fails.items() if k not in (_ALL, CHANGE) and (not v or now - v[-1] >= WINDOW)]:
                del _fails[old]
        _remember(ip, now)
        return True


def login_failed(ip):
    """A wrong password that wasn't counted by login_attempt (kept for callers that count afterwards)."""
    with _fails_lock:
        now = time.time()
        if len(_fails) > 1000:
            for old in [k for k, v in _fails.items() if k not in (_ALL, CHANGE) and (not v or now - v[-1] >= WINDOW)]:
                del _fails[old]
        _remember(ip, now)


def login_ok(ip):
    with _fails_lock:
        _fails.pop(ip, None)
        if _fails.get(_ALL):
            _fails[_ALL].pop()   # the attempt that just succeeded


# ------------------------------------------------------------------ secrets in logs and errors

_QUERY_SECRET = re.compile(r"((?:api_key|apikey|token|X-Plex-Token|access_token|refresh_token|password|\bcode|\bpin)=)[^&\s'\"]+", re.I)


def redact(text):
    """Remove configured secrets (and anything that looks like ?api_key=…) from a string."""
    s = str(text)
    for name, (_, _, secret) in config.FIELDS.items():
        v = getattr(config, name, "")
        if secret and isinstance(v, str) and len(v) >= 6:
            s = s.replace(v, "•••")
    return _QUERY_SECRET.sub(r"\1•••", s)


class _RedactFilter(logging.Filter):
    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            return True
        clean = redact(msg)
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if clean != msg:
            record.msg, record.args = clean, ()
        return True


def install_log_redaction():
    f = _RedactFilter()
    for h in logging.getLogger().handlers:
        h.addFilter(f)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        for h in logging.getLogger(name).handlers:
            h.addFilter(f)


# ------------------------------------------------------------------ settings: don't send a saved secret to a new address

def secret_host_guard(values, current, pairs):
    """If an address changed but its secret wasn't re-entered, refuse to reuse the saved secret.

    Without this, anyone who can reach the page could point Plex/Radarr/etc. at their own server,
    press Test, and receive your stored token. Returns the message for the first offending pair."""
    for url_field, secret_field in pairs:
        new, old = values.get(url_field), current.get(url_field)
        if new is None:
            continue
        reentered = secret_field in values and not config.is_masked(values[secret_field])
        if not old:
            # no address saved yet: fine, unless a key is already saved (from an environment variable) and this
            # would decide, without re-entering it, where that key gets sent
            if current.get(secret_field) and str(new).strip() and not reentered:
                return url_field, secret_field
            continue
        if _changed(old, new) and not reentered:
            return url_field, secret_field
    return None


def _changed(old, new):
    """A different server, or the same one over plain HTTP instead of HTTPS (the key would cross the network unencrypted)."""
    return _host(new) != _host(old) or (_scheme(old) == "https" and _scheme(new) != "https")


def _scheme(url):
    s = str(url).strip().lower()
    return s.split("://", 1)[0] if "://" in s else "http"


def _host(url):
    """(host, port) an address really leads to. An address that could be read two ways never
    matches a normal one, so it always counts as changed and the secret has to be entered again."""
    s = str(url).strip()
    full = s if "://" in s else "http://" + s
    try:
        p = urlparse(full)
        host, port = (p.hostname or "").lower(), p.port
        sent = parse_url(full)   # the parser the HTTP library uses when it actually sends the request
        sent_host, sent_port = (sent.host or "").lower().strip("[]"), sent.port
    except Exception:
        return "?", s
    odd = "\\" in s or "@" in p.netloc or any(ch.isspace() or ord(ch) < 32 for ch in s)
    if odd or sent_host != host or sent_port != port:
        return "?", s
    return host, port


# Headers that carry a saved key. requests drops Authorization when a server redirects to another host, but not
# these, so a redirect could hand the key to whoever the configured server (or something in front of it) points at.
SECRET_HEADERS = ("X-Plex-Token", "X-Api-Key", "X-Emby-Token")


class KeySession(requests.Session):
    """A Session that also drops the key headers when a redirect leads to a different server."""

    def rebuild_auth(self, prepared_request, response):
        super().rebuild_auth(prepared_request, response)
        if self.should_strip_auth(response.request.url, prepared_request.url):
            for h in SECRET_HEADERS:
                prepared_request.headers.pop(h, None)


# ------------------------------------------------------------------ uploads

MAX_UNZIPPED = 400 * 1024 * 1024


async def read_upload(request: Request, limit, too_big="That file is too big"):
    """The request body, refused as soon as it passes limit bytes, whether or not the sender said how big it is."""
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > limit:
        raise HTTPException(413, too_big)
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, too_big)
        chunks.append(chunk)
    return b"".join(chunks)


def zip_read(z, name, budget):
    """Read one member of a zip with a running size budget (stops zip bombs). budget is a one-item list."""
    info = z.getinfo(name)
    if info.file_size > budget[0]:
        raise ValueError("That zip expands to more data than an export should")
    with z.open(info) as f:
        data = f.read(budget[0] + 1)
    if len(data) > budget[0]:
        raise ValueError("That zip expands to more data than an export should")
    budget[0] -= len(data)
    return data
