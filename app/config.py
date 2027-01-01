"""Settings: built-in defaults, overridden by environment variables, overridden by
whatever was saved from the Settings page (DATA_DIR/settings.json).

Other modules read values as module attributes (config.PLEX_URL), so saving new
settings takes effect immediately without a restart.
"""
import json
import os
import sys
import threading

APP_NAME = "Filmhound"
DATA_DIR = os.environ.get("DATA_DIR", "/data")

# name: (type, default, secret)
FIELDS = {
    "MEDIA_SERVER": (str, "plex", False),    # plex | jellyfin | emby
    "PLEX_URL": (str, "", False),
    "PLEX_TOKEN": (str, "", True),
    "PLEX_USER": (str, "", False),           # empty = server owner; or a Plex Home user's id or name
    "PLEX_USER_PIN": (str, "", True),        # optional PIN for a protected Plex Home user
    "JELLYFIN_URL": (str, "", False),        # Jellyfin or Emby server URL
    "JELLYFIN_API_KEY": (str, "", True),     # Jellyfin or Emby API key
    "JELLYFIN_USER_ID": (str, "", False),    # optional user name or id (empty = first admin)
    "PLEX_LIBRARIES": (list, [], False),     # empty = every movie and TV library
    "TMDB_API_KEY": (str, "", True),         # v3 key or v4 read token (eyJ...)
    "SEERR_URL": (str, "", False),
    "SEERR_API_KEY": (str, "", True),
    "RADARR_URL": (str, "", False),
    "RADARR_API_KEY": (str, "", True),
    "SONARR_URL": (str, "", False),
    "SONARR_API_KEY": (str, "", True),
    "IMDB_ENABLED": (bool, True, False),
    "SYNC_HOUR": (int, 4, False),            # -1 disables the nightly sync
    "MIN_VOTES": (int, 150, False),          # for recent films; older decades need far fewer (see engine.votes_needed)
    "MIN_VOTES_TV": (int, 60, False),
    "CANDIDATE_POOL": (int, 4000, False),
    "CANDIDATE_POOL_TV": (int, 2000, False),
    "MAX_RECS": (int, 0, False),             # 0 = keep every scored candidate
    "MAX_RECS_TV": (int, 0, False),
    "OWNED_WEIGHT": (float, 0.8, False),
    "NOSEED_LIBRARIES": (list, [], False),   # Plex libraries that count as owned but don't shape your taste
    "NOSEED_GENRES": (list, [], False),      # genres whose titles don't shape your taste (e.g. Family, Animation)
    "TASTE_MUTE": (list, [], False),         # taste features muted on the Your Taste page
    "TASTE_BOOST": (list, [], False),        # taste features boosted on the Your Taste page
    "WATCH_REGION": (str, "US", False),
    "MY_PROVIDERS": (list, [], False),        # TMDB provider ids you subscribe to
    "LETTERBOXD_USERNAME": (str, "", False),
    "RATINGS_TO_PLEX": (str, "off", False),  # off | fill (only unrated in Plex) | overwrite
    "TRAKT_CLIENT_ID": (str, "", True),
    "TRAKT_USERNAME": (str, "", False),
    "AUTH_USERNAME": (str, "", False),
    "AUTH_PASSWORD_HASH": (str, "", True),    # set through the Settings page, never stored in plain text
    "AUTH_SECRET": (str, "", True),
    "ALLOWED_HOSTS": (str, "", False),       # other names the app may be reached by while sign-in is off (comma-separated)
    "PLEX_COLLECTION": (str, "Filmhound: Watch Next", False),
    "PLEX_WATCHLIST_SYNC": (bool, False, False),  # two-way sync with your Plex cloud Watchlist
    "WEBHOOK_TOKEN": (str, "", True),             # secret token for incoming Plex/Tautulli/Radarr/Sonarr webhooks
    "NOTIFY_URL": (str, "", True),                # Discord, ntfy, or generic JSON webhook URL for release alerts
    "NOTIFY_PUSHOVER_TOKEN": (str, "", True),
    "NOTIFY_PUSHOVER_USER": (str, "", True),
    "TMDB_WORKERS": (int, 8, False),
    "TMDB_CACHE_DAYS": (int, 30, False),
}
URL_FIELDS = {"PLEX_URL", "JELLYFIN_URL", "SEERR_URL", "RADARR_URL", "SONARR_URL"}

_lock = threading.Lock()
_mod = sys.modules[__name__]


def _settings_path():
    return os.path.join(DATA_DIR, "settings.json")


def coerce(name, value):
    typ = FIELDS[name][0]
    if typ is bool:
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if typ is list:
        if isinstance(value, list):
            return [str(v).strip() for v in value if str(v).strip()]
        return [v.strip() for v in str(value).split(",") if v.strip()]
    if typ is int:
        return int(float(value))
    if typ is float:
        return float(value)
    v = str(value).strip()
    return v.rstrip("/") if name in URL_FIELDS else v


def _saved():
    try:
        with open(_settings_path()) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def sources():
    """Where each value currently comes from: default / env / saved."""
    saved = _saved()
    return {n: "saved" if n in saved else "env" if n in os.environ else "default" for n in FIELDS}


def load():
    saved = _saved()
    for name, (typ, default, _) in FIELDS.items():
        value = default
        if name in os.environ:
            try:
                value = coerce(name, os.environ[name])
            except ValueError:
                pass
        if name in saved:
            try:
                value = coerce(name, saved[name])
            except ValueError:
                pass
        setattr(_mod, name, value)


def save(updates):
    """Persist changed values. Returns the list of fields that changed."""
    with _lock:
        saved = _saved()
        changed = []
        for name, value in updates.items():
            if name not in FIELDS:
                continue
            v = coerce(name, value)
            if v != getattr(_mod, name):
                changed.append(name)
            saved[name] = v
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = _settings_path() + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # holds API keys and tokens
        with os.fdopen(fd, "w") as f:
            json.dump(saved, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, _settings_path())
        load()
        return changed


def mask(value):
    if not value:
        return ""
    return "•" * 8 + value[-4:] if len(value) > 6 else "•" * 8


def public():
    """Settings for the UI, with secrets masked."""
    out = {}
    for name, (_, _, secret) in FIELDS.items():
        v = getattr(_mod, name)
        out[name] = mask(v) if secret else v
    return out


def is_masked(value):
    return isinstance(value, str) and value.startswith("•" * 8)


def configured():
    if getattr(_mod, "MEDIA_SERVER", "plex") in ("jellyfin", "emby"):
        return bool(getattr(_mod, "JELLYFIN_URL") and getattr(_mod, "JELLYFIN_API_KEY") and getattr(_mod, "TMDB_API_KEY"))
    return bool(getattr(_mod, "PLEX_URL") and getattr(_mod, "PLEX_TOKEN") and getattr(_mod, "TMDB_API_KEY"))


load()
