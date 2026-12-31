"""Optional single-user login. Off until a password is set on the Settings page."""
import base64
import hashlib
import hmac
import secrets
import threading
import time

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import config

COOKIE = "filmhound_session"
DAYS = 30
OPEN_PATHS = ("/login", "/api/login", "/static/", "/favicon.ico", "/api/health", "/api/webhook/")


def enabled():
    return bool(config.AUTH_USERNAME and config.AUTH_PASSWORD_HASH)


def hash_password(pw):
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 240_000).hex()
    return f"pbkdf2${salt}${h}"


def check_password(pw, stored):
    try:
        _, salt, h = stored.split("$")
    except ValueError:
        return False
    return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 240_000).hex(), h)


def _secret():
    if not config.AUTH_SECRET:
        config.save({"AUTH_SECRET": secrets.token_hex(32)})
    return config.AUTH_SECRET.encode()


def _key():
    # The password hash is part of the signing key, so changing the password signs everyone out.
    return _secret() + config.AUTH_PASSWORD_HASH.encode()


def make_token(user):
    exp = int(time.time()) + DAYS * 86400
    body = f"{user}|{exp}|{secrets.token_hex(8)}"   # the random part tells sessions apart, so one can be signed out
    sig = hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{body}|{sig}".encode()).decode()


def _parts(token):
    """(signed text, user, expiry, signature). Sessions made before 0.12 have no random part; they still work."""
    body, sig = base64.urlsafe_b64decode(token.encode()).decode().rsplit("|", 1)
    user, exp = body.split("|")[:2]
    return body, user, int(exp), sig


def valid(token):
    try:
        body, user, exp, sig = _parts(token)
        good = hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()
        return (hmac.compare_digest(sig.encode(), good.encode()) and exp > time.time() and user == config.AUTH_USERNAME
                and sig not in _signed_out())
    except Exception:   # a cookie that isn't ours, however it's malformed
        return False


# Sessions signed out before they expired, kept until they would have expired anyway.
_out = None
_out_lock = threading.Lock()


def _signed_out():
    global _out
    if _out is None:
        from . import db
        _out = {s: e for s, e in (db.get_meta("signed_out") or {}).items() if e > time.time()}
    return _out


def sign_out(token):
    """Make this session unusable from now on, even if a copy of its cookie was taken."""
    try:
        _, _, exp, sig = _parts(token)
    except Exception:
        return
    from . import db
    with _out_lock:
        out = _signed_out()
        out[sig] = exp
        for s in [s for s, e in out.items() if e <= time.time()]:
            del out[s]
        db.set_meta("signed_out", dict(out))


def set_cookie(response, request, user):
    response.set_cookie(COOKIE, make_token(user), max_age=DAYS * 86400, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https")


async def middleware(request: Request, call_next):
    path = request.url.path
    if not enabled() or path.startswith(OPEN_PATHS) or valid(request.cookies.get(COOKIE, "")):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"detail": "Please sign in"}, status_code=401)
    return RedirectResponse("/login")


LOGIN_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Sign in · Filmhound</title>
<link rel="icon" href="/static/icon.svg" type="image/svg+xml"><meta name="theme-color" content="#0e0d0c">
<style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0e0d0c;color:#ece6dc;font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
form{width:min(340px,88vw);background:#171513;border:1px solid #2a2622;border-radius:14px;padding:30px 28px;text-align:center}
img{width:72px;height:72px;border-radius:16px}
h1{font:700 24px Georgia,serif;letter-spacing:.14em;color:#e8b04b;text-transform:uppercase;margin:14px 0 22px}
input{display:block;width:100%;box-sizing:border-box;background:#0e0d0c;color:#ece6dc;border:1px solid #2a2622;border-radius:8px;padding:10px 12px;font:inherit;margin-bottom:10px}
input:focus{outline:none;border-color:#e8b04b}
button{width:100%;background:#e8b04b;color:#1a1408;border:0;border-radius:8px;padding:11px;font:inherit;font-weight:700;cursor:pointer;margin-top:6px}
.err{color:#d9675b;font-size:13px;min-height:18px;margin-bottom:6px}
</style></head><body>
<form id="f"><img src="/static/icon.svg" alt=""><h1><img src="/static/wordmark.svg" alt="Filmhound" style="height:40px;width:auto;border-radius:0"></h1>
<input name="username" placeholder="Username" autocomplete="username" autofocus required>
<input name="password" type="password" placeholder="Password" autocomplete="current-password" required>
<div class="err" id="e"></div><button>Sign in</button></form>
<script src="/static/login.js"></script></body></html>"""


def login_page():
    if not enabled():
        return RedirectResponse("/")
    return HTMLResponse(LOGIN_PAGE)
