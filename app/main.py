import asyncio
import hmac
import json
import logging
import math
import os
import re
import threading
import time
from datetime import datetime

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel

import requests

from . import security, auth, config, db, discover, engine, filters, imports

from .clients import TMDB, UA, APIError, Jellyfin, Plex, Radarr, Seerr, Sonarr, key_for, media_client, split_key
from . import sync as sync_mod
from .sync import Syncer


SERVER_NAMES = {"plex": "Plex", "jellyfin": "Jellyfin", "emby": "Emby", "navidrome": "Navidrome"}


def _media():
    """The media server picked in Settings. Plex is built here (not in clients) so tests can stand in for it."""
    if config.MEDIA_SERVER in ("jellyfin", "emby", "navidrome"):
        return media_client()
    return Plex(config.PLEX_URL, config.PLEX_TOKEN, user=config.PLEX_USER, pin=config.PLEX_USER_PIN)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
security.install_log_redaction()
log = logging.getLogger("filmhound")

STATIC = os.path.join(os.path.dirname(__file__), "static")
@asynccontextmanager
async def lifespan(_app):
    security.install_log_redaction()   # uvicorn's own log handlers exist by now
    startup()
    yield


app = FastAPI(title="Filmhound", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.middleware("http")(auth.middleware)
app.middleware("http")(security.middleware)   # outermost: runs before sign-in
app.add_middleware(GZipMiddleware, minimum_size=2048)   # pick lists are big, repetitive JSON


@app.exception_handler(HTTPException)
async def _http_error(_request, exc):
    """Error messages often quote what a service said, which can include the address we called: strip keys from them."""
    detail = security.redact(exc.detail) if isinstance(exc.detail, str) else exc.detail
    return JSONResponse({"detail": detail}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(APIError)
@app.exception_handler(requests.exceptions.RequestException)
async def _service_error(_request, exc):
    """A service (Plex, TMDB and the rest) failed somewhere a route didn't expect: say so plainly instead of a bare server error."""
    return JSONResponse({"detail": sync_mod.friendly_error(exc)}, status_code=502)


@app.middleware("http")
async def cache_headers(request, call_next):
    resp = await call_next(request)
    p = request.url.path
    if p.startswith("/static/") and request.url.query:      # versioned assets (?v=N)
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif p.startswith("/static/icon") or p.endswith((".png", ".webmanifest")):
        resp.headers["Cache-Control"] = "public, max-age=86400"
    elif p == "/" or p.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def _fast(data):
    """Send data that is already plain JSON as it is. Returning it normally makes FastAPI walk every item of a big list first."""
    return Response(json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False), media_type="application/json")


syncer = Syncer()

_rescore_timer = None
_rescore_lock = threading.Lock()


def schedule_rescore(delay=45):
    """Re-score picks shortly after the last rating/hide/restore, so there's no button to remember.
    Repeated changes push the timer back; a running sync is waited out."""
    global _rescore_timer

    def fire():
        if syncer.state["running"]:
            schedule_rescore(30)
        elif config.configured():
            syncer.start(full=False)
    with _rescore_lock:
        if _rescore_timer:
            _rescore_timer.cancel()
        _rescore_timer = threading.Timer(delay, fire)
        _rescore_timer.daemon = True
        _rescore_timer.start()


def _scheduler():
    last_day = None
    while True:
        now = datetime.now()
        if config.SYNC_HOUR >= 0 and now.hour == config.SYNC_HOUR and last_day != now.date() and config.configured():
            if syncer.start(full=True):   # busy (a re-score is running): try again next minute
                last_day = now.date()
        time.sleep(60)


def startup():
    db.init()
    if config.configured() and not db.get_meta("last_sync"):
        syncer.start(full=True)
    threading.Thread(target=_scheduler, daemon=True).start()


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


@app.get("/favicon.ico")
def favicon():
    return FileResponse(os.path.join(STATIC, "favicon-32.png"), media_type="image/png")


@app.get("/api/status")
def status():
    n_movies, n_tv = db.library_counts()
    return {
        **syncer.state,
        "last_sync": db.get_meta("last_sync"),
        "movie_count": n_movies,
        "show_count": n_tv,
        "seerr": bool(config.SEERR_URL and config.SEERR_API_KEY),
        "radarr": bool(config.RADARR_URL and config.RADARR_API_KEY),
        "sonarr": bool(config.SONARR_URL and config.SONARR_API_KEY),
        "configured": config.configured(),
        "media_server": config.MEDIA_SERVER,
        "version": __import__("app").__version__,
        "plex_machine": db.get_meta("plex_machine"),
        "plex_url": config.PLEX_URL,
        "radarr_url": config.RADARR_URL, "sonarr_url": config.SONARR_URL, "seerr_url": config.SEERR_URL,
        "letterboxd": config.LETTERBOXD_USERNAME, "letterboxd_export": imports.letterboxd_export_done(),
        "letterboxd_export_at": db.get_meta("lb_export_at"), "trakt": bool(config.TRAKT_CLIENT_ID and config.TRAKT_USERNAME),
        "my_provider_ids": config.MY_PROVIDERS, "region": config.WATCH_REGION, "user": config.AUTH_USERNAME,
        "my_providers": len(config.MY_PROVIDERS),
        "auth": auth.enabled(),
        "import": imports.state,
    }


@app.post("/api/sync")
def sync(full: bool = True):
    if not config.configured():
        raise HTTPException(400, "Finish setup first: Plex URL, Plex token and TMDB key are needed (Settings).")
    return {"started": syncer.start(full=full)}


@app.post("/api/recompute")
def recompute():
    """Re-score using your latest feedback without re-reading Plex."""
    return {"started": syncer.start(full=False)}


def _visible(media):
    def build():
        fb = db.feedback()
        return [r for r in db.recs(media) if r["key"] not in fb]
    return list(db.cached(("visible", media), build))


def _csv(v):
    return [x for x in (v or "").split(",") if x]


@app.get("/api/recs")
def recs(media: str = "movie", offset: int = 0, limit: int = 60, f: filters.Filters = Depends(filters.parse)):
    rows = filters.apply(_visible(media), f)
    return _fast({"total": len(rows), "items": rows[offset:offset + limit]})


@app.get("/api/facets")
def facets(media: str = "movie"):
    return db.cached(("facets", media), lambda: _facets(media))


def _facets(media):
    genres, langs, nets, years = {}, {}, {}, []
    for r in _visible(media):
        for g in r["genres"]:
            genres[g] = genres.get(g, 0) + 1
        if r["language"]:
            langs[r["language"]] = langs.get(r["language"], 0) + 1
        for n in r.get("networks") or []:
            nets[n] = nets.get(n, 0) + 1
        if r["year"]:
            years.append(r["year"])
    top = lambda d: [{"name": k, "count": d[k]} for k in sorted(d, key=lambda k: -d[k])]
    return {"genres": top(genres), "languages": top(langs), "networks": top(nets)[:60],
            "year_min": min(years) if years else 1920, "year_max": max(years) if years else 2026}


class Feedback(BaseModel):
    tmdb_id: int
    media: str = "movie"
    action: str
    title: str | None = None
    rating: float | None = None   # 0-10 (stars x2), for action "seen"


@app.post("/api/feedback")
def feedback(fb: Feedback):
    if fb.action not in ("dismissed", "liked", "disliked", "seen"):
        raise HTTPException(400, "action must be dismissed, seen, liked or disliked")
    k = key_for(fb.media, fb.tmdb_id)
    if fb.action == "seen":
        _rate(k, fb.rating, fb.title)
    else:
        db.set_feedback(k, fb.action, fb.title)
    schedule_rescore()
    return {"ok": True}


def _rate(key, rating, title=None):
    """A rating for a title in Plex goes back to Plex; anything else is remembered here."""
    if rating is not None and not (math.isfinite(rating) and 0 <= rating <= 10):
        raise HTTPException(400, "A rating is 0 to 10 (half stars count as one point)")
    lib = db.library_map().get(key)
    if lib and rating:
        try:
            _media().rate(lib["plex_key"], rating)
        except Exception as e:
            raise HTTPException(502, f"Couldn't save the rating to {SERVER_NAMES.get(config.MEDIA_SERVER, 'your media server')}: {e}")
        db.set_library_rating(key, rating)
        return "plex"
    db.set_feedback(key, "seen", title, rating=rating, source="filmhound")
    return "filmhound"


@app.get("/api/feedback")
def feedback_list():
    rows = sorted(db.feedback().values(), key=lambda r: -r["at"])
    cache = db.tmdb_brief([r["tmdb_id"] for r in rows])
    out = []
    for r in rows:
        k = r["tmdb_id"]
        d = cache.get(k, {})
        rd = d.get("release_date") or ""
        out.append({**r, "key": k, "media": "tv" if k < 0 else "movie", "tmdb_id": abs(k),
                    "rating": r.get("rating"), "source": r.get("source"),
                    "title": r.get("title") or d.get("title"), "poster_path": d.get("poster_path"),
                    "year": int(rd[:4]) if rd[:4].isdigit() else None})
    return _fast(out)


@app.delete("/api/feedback/{key}")
def feedback_undo(key: int):
    db.delete_feedback(key)
    schedule_rescore()
    return {"ok": True}


class RequestBody(BaseModel):
    tmdb_id: int
    media: str = "movie"
    title: str | None = None


@app.post("/api/request")
def request_title(body: RequestBody):
    try:
        Seerr(config.SEERR_URL, config.SEERR_API_KEY).request(body.media, body.tmdb_id)
    except APIError as e:
        raise HTTPException(502, str(e))
    except Exception as e:
        raise HTTPException(502, f"Could not reach Seerr: {e}")
    db.set_feedback(key_for(body.media, body.tmdb_id), "requested", body.title)
    return {"ok": True}


def _arr(app_name):
    if app_name == "radarr":
        return Radarr(config.RADARR_URL, config.RADARR_API_KEY)
    if app_name == "sonarr":
        return Sonarr(config.SONARR_URL, config.SONARR_API_KEY)
    raise HTTPException(404, "unknown app")


@app.get("/api/arr/{app_name}/options")
def arr_options(app_name: str):
    try:
        return _arr(app_name).options()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Could not reach {app_name.title()}: {e}")


class ArrAdd(BaseModel):
    tmdb_id: int
    title: str | None = None
    tvdb_id: int | None = None
    profile_id: int
    root: str
    search: bool = True
    monitor: str = "all"


@app.post("/api/arr/{app_name}/add")
def arr_add(app_name: str, body: ArrAdd):
    try:
        _arr(app_name).add(body.tmdb_id, body.profile_id, body.root, body.search,
                           monitor=body.monitor, tvdb_id=body.tvdb_id)
    except HTTPException:
        raise
    except APIError as e:
        raise HTTPException(502, str(e))
    except Exception as e:
        raise HTTPException(502, f"Could not reach {app_name.title()}: {e}")
    media = "tv" if app_name == "sonarr" else "movie"
    db.set_feedback(key_for(media, body.tmdb_id), "added", body.title)
    return {"ok": True}


# ======================= settings =======================

@app.get("/api/settings")
def get_settings():
    lib = db.library()
    n_tv = sum(1 for r in lib if r["tmdb_id"] < 0)
    c = db.conn()
    try:
        size = os.path.getsize(db.path())
    except OSError:
        size = 0
    return {
        "values": config.public(),
        "sources": config.sources(),
        "configured": config.configured(),
        "stats": {
            "movies": len(lib) - n_tv, "shows": n_tv,
            "cached": c.execute("SELECT COUNT(*) FROM tmdb").fetchone()[0],
            "imdb": db.imdb_count(),
            "feedback": c.execute("SELECT COUNT(*) FROM feedback").fetchone()[0],
            "db_bytes": size,
            "last_sync": db.get_meta("last_sync"),
            "imdb_at": db.get_meta("imdb_at"),
        },
    }


def _resolve(values):
    """Merge submitted values over current ones; masked secrets mean 'unchanged'."""
    out = {}
    for name in config.FIELDS:
        if name in values and not config.is_masked(values[name]):
            out[name] = config.coerce(name, values[name])
        else:
            out[name] = getattr(config, name)
    return out


@app.put("/api/settings")
def put_settings(values: dict):
    _guard_secrets(values)
    updates = {k: v for k, v in values.items()
               if k in config.FIELDS and not config.is_masked(v) and not k.startswith("AUTH_")}
    try:
        changed = config.save(updates)
    except ValueError as e:
        raise HTTPException(400, f"Invalid value: {e}")
    return {"changed": changed, "configured": config.configured(), **get_settings()}


@app.post("/api/settings/adopt-env")
def adopt_env():
    """Copy every value that currently comes from environment variables into settings.json."""
    src = config.sources()
    config.save({k: getattr(config, k) for k, v in src.items() if v == "env" and not k.startswith("AUTH_")})
    return get_settings()


def _ping(url, path, key=None, header="X-Api-Key"):
    r = requests.get(url + path, headers={**UA, "Accept": "application/json", **({header: key} if key else {})}, timeout=10)
    if r.status_code in (401, 403):
        raise APIError("The API key was rejected")
    r.raise_for_status()
    return r.json()


SECRET_PAIRS = (("PLEX_URL", "PLEX_TOKEN"), ("JELLYFIN_URL", "JELLYFIN_API_KEY"), ("SEERR_URL", "SEERR_API_KEY"), ("RADARR_URL", "RADARR_API_KEY"), ("SONARR_URL", "SONARR_API_KEY"),)


def _guard_secrets(values):
    bad = security.secret_host_guard(values, {k: getattr(config, k) for k in config.FIELDS}, SECRET_PAIRS)
    if bad:
        what = bad[1].replace("_", " ").title().replace("Api", "API")
        raise HTTPException(400, f"You changed the address, so enter the {what} again. Saved keys are only sent to the address they were saved with.")


@app.post("/api/settings/test/{service}")
def test_service(service: str, values: dict):
    _guard_secrets(values)
    v = _resolve(values)
    try:
        if service == "plex":
            if not v["PLEX_URL"] or not v["PLEX_TOKEN"]:
                raise APIError("Enter the Plex URL and token")
            plex = Plex(v["PLEX_URL"], v["PLEX_TOKEN"], user=v["PLEX_USER"], pin=v["PLEX_USER_PIN"])
            info = plex._get("/")
            libs = [{"title": d.get("title"), "type": d.get("type")}
                    for d in plex._get("/library/sections").get("Directory", []) if d.get("type") in ("movie", "show")]
            try:   # Plex Home users are an optional extra from plex.tv: never let them fail the connection test
                users = plex.home_users()
            except Exception as e:
                log.info("Plex Home users unavailable: %s", e)
                users = []
            found = f"{len(libs)} librar{'y' if len(libs) == 1 else 'ies'}" if libs else "no movie or TV libraries"
            return {"ok": True, "message": f"Connected to {info.get('friendlyName', 'Plex')} v{str(info.get('version', '?')).split('-')[0]} · {found}",
                    "libraries": libs, "users": users}
        if service == "jellyfin":
            if not v["JELLYFIN_URL"] or not v["JELLYFIN_API_KEY"]:
                raise APIError("Enter the Jellyfin/Emby URL and API key")
            jf = Jellyfin(v["JELLYFIN_URL"], v["JELLYFIN_API_KEY"], user=v["JELLYFIN_USER_ID"])
            info = jf._get("/System/Info")
            libs = [{"title": d["title"], "type": d["type"]} for d in jf.all_sections() if d.get("type") in ("movie", "show")]
            found = f"{len(libs)} librar{'y' if len(libs) == 1 else 'ies'}" if libs else "no movie or TV libraries"
            return {"ok": True, "message": f"Connected to {info.get('ServerName', 'Jellyfin')} v{info.get('Version', '?')} · {found}",
                    "libraries": libs}
        if service == "tmdb":
            if not v["TMDB_API_KEY"]:
                raise APIError("Enter a TMDB key")
            TMDB(v["TMDB_API_KEY"])._get("/configuration")
            return {"ok": True, "message": "Connected to TMDB"}
        if service == "seerr":
            if not v["SEERR_URL"] or not v["SEERR_API_KEY"]:
                raise APIError("Enter the Seerr URL and API key")
            st = _ping(v["SEERR_URL"], "/api/v1/status")
            me = _ping(v["SEERR_URL"], "/api/v1/auth/me", v["SEERR_API_KEY"])
            return {"ok": True, "message": f"Connected to Seerr v{st.get('version', '?')} · signed in as {me.get('displayName') or me.get('email') or 'API user'}"}
        if service in ("radarr", "sonarr"):
            url, key = v[f"{service.upper()}_URL"], v[f"{service.upper()}_API_KEY"]
            if not url or not key:
                raise APIError(f"Enter the {service.title()} URL and API key")
            st = _ping(url, "/api/v3/system/status", key)
            arr = (Radarr if service == "radarr" else Sonarr)(url, key)
            opts = arr.options()
            return {"ok": True, "message": f"Connected to {st.get('appName', service.title())} v{st.get('version', '?')} · "
                                           f"{len(opts['profiles'])} quality profiles, {len(opts['roots'])} root folders"}
        if service == "notify":
            from . import notify
            if not (v["NOTIFY_URL"] or (v["NOTIFY_PUSHOVER_TOKEN"] and v["NOTIFY_PUSHOVER_USER"])):
                raise APIError("Enter a Discord, ntfy or webhook URL, or Pushover keys")
            sent = notify.send("Test alert", ["Filmhound alerts are working."],
                               url=v["NOTIFY_URL"], pushover_token=v["NOTIFY_PUSHOVER_TOKEN"],
                               pushover_user=v["NOTIFY_PUSHOVER_USER"])
            return {"ok": True, "message": f"Sent a test alert to {', '.join(sent)}"}
        raise HTTPException(404, "unknown service")
    except HTTPException:
        raise
    except APIError as e:
        return {"ok": False, "message": security.redact(e)}
    except requests.exceptions.ConnectionError:
        return {"ok": False, "message": "Couldn't connect. Check the address and port, and that the app is running."}
    except requests.exceptions.Timeout:
        return {"ok": False, "message": "Timed out. Is the address right?"}
    except Exception as e:
        return {"ok": False, "message": security.redact(f"Failed: {e}")}


@app.post("/api/maintenance/{action}")
def maintenance(action: str):
    c = db.conn()
    if action == "clear-feedback":
        c.execute("DELETE FROM feedback")
        # the imported Letterboxd history is gone too, so Settings asks for the export again
        c.execute("DELETE FROM meta WHERE key IN ('lb_export_at', 'lb_match')")
        schedule_rescore(5)
    elif action == "clear-cache":
        if syncer.state["running"]:
            raise HTTPException(409, "Wait for the current sync to finish")
        c.execute("DELETE FROM tmdb")
        # people and collections fetched from TMDB (Up next, actor pages) are kept here too
        c.execute("DELETE FROM meta WHERE key LIKE 'person\\_%' ESCAPE '\\' OR key LIKE 'coll\\_%' ESCAPE '\\'")
    elif action == "refresh-imdb":
        db.set_meta("imdb_at", 0)
    else:
        raise HTTPException(404, "unknown action")
    c.commit()
    db.bump()   # after the commit, so nothing re-reads the old rows in between
    return {"ok": True}


# ======================= endless feed =======================

@app.get("/api/more")
def more(media: str = "movie", cursor: str = "", f: filters.Filters = Depends(filters.parse)):
    if not config.TMDB_API_KEY or f.seed or f.match:
        return {"items": [], "cursor": cursor, "done": True}
    if cursor and not discover.CURSOR.fullmatch(cursor):   # not one we handed out (edited, or from an older version)
        raise HTTPException(400, "That list can't be continued. Reload the page to start it again.")
    try:
        items, nxt, done = discover.more(media, f, cursor)
    except APIError as e:
        raise HTTPException(502, str(e))
    return {"items": items, "cursor": nxt, "done": done}


def _title_detail(key):
    have = db.tmdb_get_many([key])
    d = have[key][0] if key in have else None
    if not d or (not d.get("missing") and (d.get("v", 1) < 2 or not any("profile" in c for c in d.get("cast", [])[:1]))):
        try:
            fresh = TMDB(config.TMDB_API_KEY).details(key)
        except APIError as e:
            if not d:
                raise HTTPException(502, str(e))
            fresh = None
        if fresh and (not fresh.get("missing") or not d):
            d = fresh
            db.tmdb_put(key, d)
            db.commit()
    if d.get("missing"):
        raise HTTPException(404, "Not found on TMDB")
    return d


@app.get("/api/title")
def title(media: str, tmdb_id: int):
    """Full details for any title: cast with photos, crew, streaming, trailer, and a score if we have a model."""
    k = key_for(media, tmdb_id)
    d = _title_detail(k)
    imdb = db.imdb_get_many([d.get("imdb_id")])
    model = db.get_meta(f"model_{media}")
    if model:
        out = engine.score_item(model, k, d, 0.0, {}, imdb)
        rec = db.recs_map(media).get(k) or next((r for r in db.libpicks(media) if r["key"] == k), None)
        if rec:   # keep the real score + reasons from the full pipeline
            out.update({x: rec[x] for x in ("score", "components", "because", "seed_count", "matches") if x in rec})
    else:
        im = imdb.get(d.get("imdb_id") or "")
        rd = d.get("release_date") or ""
        out = {"key": k, "tmdb_id": tmdb_id, "media": media, "title": d.get("title"), "year": int(rd[:4]) if len(rd) >= 4 else None,
               "overview": d.get("overview"), "poster_path": d.get("poster_path"), "runtime": d.get("runtime"),
               "genres": [g["name"] for g in d.get("genres", [])], "imdb_id": d.get("imdb_id"),
               "imdb_rating": im[0] if im else None, "imdb_votes": im[1] if im else None,
               "tmdb_rating": d.get("vote_average"), "tmdb_votes": d.get("vote_count"), "because": [], "matches": [],
               "providers": d.get("providers"), "trailer": d.get("trailer"), "backdrop_path": d.get("backdrop_path")}
    out["cast"] = d.get("cast", [])
    out["crew"] = d.get("crew", [])
    lib = db.library_map().get(k)
    out["owned"] = bool(lib)
    if lib:
        out.update(plex_key=lib["plex_key"], user_rating=lib["user_rating"], view_count=lib["view_count"])
    fb = db.feedback().get(k)
    out["feedback"] = fb["action"] if fb else None
    out["my_rating"] = (lib or {}).get("user_rating") or (fb or {}).get("rating")
    out["watchlist"] = k in db.watchlist()
    out["noseed"] = k in db.noseed()
    return out


@app.get("/api/person/{person_id}")
def person(person_id: int):
    """An actor's or filmmaker's work, marked with what you own, have seen, or would like."""
    tmdb = TMDB(config.TMDB_API_KEY)
    cache_key = f"person_{person_id}"
    p = db.get_meta(cache_key)
    if not p or time.time() - p.get("_at", 0) > 7 * 86400:
        p = tmdb._get(f"/person/{person_id}", append_to_response="combined_credits")
        if not p:
            raise HTTPException(404, "Person not found")
        p["_at"] = time.time()
        db.set_meta(cache_key, p)
    owned = db.library_map()
    fb = db.feedback()

    def build_scored():
        out = {}
        for media in ("movie", "tv"):
            for r in db.recs(media) + db.libpicks(media):
                out.setdefault(r["key"], r)
        return out
    scored = db.cached("scored_all", build_scored)
    works = {}
    cc = p.get("combined_credits") or {}
    for role, items in (("cast", cc.get("cast", [])), ("crew", cc.get("crew", []))):
        for m in items:
            media = m.get("media_type")
            if media not in ("movie", "tv") or m.get("adult"):
                continue
            if media == "tv" and role == "cast" and (m.get("episode_count") or 99) < 3 and not m.get("character"):
                continue
            if media == "tv" and any(x in (m.get("character") or "").lower() for x in ("self", "himself", "herself", "host")):
                continue   # talk-show and documentary appearances
            k = key_for(media, m["id"])
            rd = m.get("release_date") or m.get("first_air_date") or ""
            w = works.setdefault(k, {
                "key": k, "tmdb_id": m["id"], "media": media, "title": m.get("title") or m.get("name"),
                "year": int(rd[:4]) if len(rd) >= 4 else None, "poster_path": m.get("poster_path"),
                "overview": m.get("overview"), "tmdb_rating": m.get("vote_average"), "tmdb_votes": m.get("vote_count"),
                "popularity": m.get("popularity"), "genres": [], "roles": [], "released": bool(rd) and rd <= time.strftime("%Y-%m-%d"),
            })
            role_txt = (m.get("character") or "") if role == "cast" else m.get("job", "")
            if role_txt and role_txt not in w["roles"]:
                w["roles"].append(role_txt)
    out = []
    for k, w in works.items():
        lib, f = owned.get(k), fb.get(k)
        s = scored.get(k)
        w.update(owned=bool(lib), watched=bool(lib and (lib["view_count"] or lib["user_rating"])) or bool(f and f["action"] == "seen"),
                 hidden=bool(f and f["action"] == "dismissed"), requested=bool(f and f["action"] in ("requested", "added")),
                 score=s["score"] if s else None, because=s.get("because", []) if s else [], matches=s.get("matches", []) if s else [])
        if s:
            w.update(genres=s.get("genres", []), imdb_rating=s.get("imdb_rating"), year=s.get("year") or w["year"])
        out.append(w)
    out.sort(key=lambda w: (-(w["popularity"] or 0)))
    known = p.get("known_for_department")
    return {"id": person_id, "name": p.get("name"), "profile": p.get("profile_path"), "known_for": known,
            "biography": p.get("biography"), "birthday": p.get("birthday"), "deathday": p.get("deathday"),
            "place_of_birth": p.get("place_of_birth"), "imdb_id": p.get("imdb_id"), "works": out}


# ======================= your library (owned, unwatched) =======================

def _visible_lib(media):
    fb = db.feedback()
    lib = db.library_map()
    out = []
    for r in db.libpicks(media):
        cur = lib.get(r["key"])
        if r["key"] in fb or not cur or cur["view_count"] or cur["user_rating"]:
            continue   # watched or rated since the last sync
        out.append(r)
    return out


@app.get("/api/library")
def library(media: str = "movie", offset: int = 0, limit: int = 60, f: filters.Filters = Depends(filters.parse)):
    everything = _visible_lib(media)
    rows = filters.apply(everything, f)
    # "all" is before filters: the Plex collection is made from the whole list
    return _fast({"total": len(rows), "all": len(everything), "items": rows[offset:offset + limit]})


class CollectionBody(BaseModel):
    media: str = "movie"
    limit: int = 50


@app.post("/api/plex/collection")
def plex_collection(body: CollectionBody):
    rows = _visible_lib(body.media)[:max(1, min(body.limit, 500))]
    by_section = {}
    for r in rows:
        if r.get("section") and r.get("plex_key"):
            by_section.setdefault(r["section"], []).append(r["plex_key"])
    if not by_section:
        raise HTTPException(400, "Nothing to add yet. Run a sync first.")
    plex = Plex(config.PLEX_URL, config.PLEX_TOKEN, user=config.PLEX_USER, pin=config.PLEX_USER_PIN)
    try:
        for section, keys in by_section.items():
            plex.push_collection(section, config.PLEX_COLLECTION, keys, 2 if body.media == "tv" else 1)
    except Exception as e:
        raise HTTPException(502, f"Plex refused: {e}")
    return {"ok": True, "count": sum(len(v) for v in by_section.values()), "name": config.PLEX_COLLECTION}


# ======================= quick rating session =======================

@app.get("/api/rate/queue")
def rate_queue(media: str = "movie", mode: str = "library", limit: int = 40, skip: str = ""):
    """library: things you watched in Plex but never rated (most watched first).
    picks: your top recommendations, in case you've already seen them elsewhere."""
    skip_keys = {int(x) for x in skip.split(",") if x.strip().lstrip("-").isdigit()}
    fb = db.feedback()
    tv = media == "tv"
    if mode == "picks":
        rows = [r for r in _visible(media) if r["key"] not in skip_keys][:limit]
        return {"items": [{k: r.get(k) for k in ("key", "tmdb_id", "media", "title", "year", "poster_path", "overview",
                                                 "genres", "directors", "creators", "score")} for r in rows]}
    lib = [r for r in db.library() if (r["tmdb_id"] < 0) == tv and r["view_count"] and not r["user_rating"]
           and r["tmdb_id"] not in skip_keys and r["tmdb_id"] not in fb]
    lib.sort(key=lambda r: (-(r["view_count"] or 0) if not tv else 0, -(r["last_viewed_at"] or 0)))
    lib = lib[:limit]
    det = db.tmdb_get_many([r["tmdb_id"] for r in lib])
    out = []
    for r in lib:
        d = det.get(r["tmdb_id"], ({}, 0))[0]
        rd = d.get("release_date") or ""
        out.append({"key": r["tmdb_id"], "tmdb_id": abs(r["tmdb_id"]), "media": media, "title": r["title"],
                    "year": r["year"] or (int(rd[:4]) if len(rd) >= 4 else None), "poster_path": d.get("poster_path"),
                    "overview": d.get("overview"), "genres": [g["name"] for g in d.get("genres", [])],
                    "directors": [x["name"] for x in d.get("crew", []) if x["job"] == "Director"],
                    "creators": [x["name"] for x in d.get("crew", []) if x["job"] == "Creator"],
                    "view_count": r["view_count"], "leaf_count": r["leaf_count"], "last_viewed_at": r["last_viewed_at"]})
    remaining = sum(1 for r in db.library() if (r["tmdb_id"] < 0) == tv and r["view_count"] and not r["user_rating"]
                    and r["tmdb_id"] not in fb)
    return {"items": out, "remaining": remaining}


class RateBody(BaseModel):
    key: int
    rating: float | None = None   # 1-10; None = "seen it, no rating"
    title: str | None = None


@app.post("/api/rate")
def rate(body: RateBody):
    where = _rate(body.key, body.rating, body.title)
    schedule_rescore(90)   # rating sessions come in bursts
    return {"ok": True, "saved_to": where}


# ======================= streaming services =======================

def _cached_meta(key, days, fn):
    v = db.get_meta(key)
    if v and time.time() - v.get("_at", 0) < days * 86400:
        return v["data"]
    data = fn()
    db.set_meta(key, {"_at": time.time(), "data": data})
    return data


@app.get("/api/providers")
def providers(region: str = ""):
    region = region or config.WATCH_REGION
    if not config.TMDB_API_KEY:
        return []

    def fetch():
        tmdb = TMDB(config.TMDB_API_KEY)
        seen = {}
        for media in ("movie", "tv"):
            for p in (tmdb._get(f"/watch/providers/{media}", watch_region=region) or {}).get("results", []):
                prio = (p.get("display_priorities") or {}).get(region, p.get("display_priority", 999))
                cur = seen.get(p["provider_id"])
                if not cur or prio < cur["priority"]:
                    seen[p["provider_id"]] = {"id": str(p["provider_id"]), "name": p["provider_name"], "logo": p.get("logo_path"), "priority": prio}
        return sorted(seen.values(), key=lambda p: p["priority"])
    return _cached_meta(f"providers_{region}", 7, fetch)


@app.get("/api/regions")
def regions():
    if not config.TMDB_API_KEY:
        return []
    return _cached_meta("regions", 30, lambda: sorted(
        [{"code": r["iso_3166_1"], "name": r["english_name"]} for r in
         (TMDB(config.TMDB_API_KEY)._get("/watch/providers/regions") or {}).get("results", [])], key=lambda r: r["name"]))


# ======================= home rows =======================

def _seed_index(media):
    """seed key -> [(pick, share)], strongest first. Built once per data change."""
    def build():
        idx = {}
        for r in _visible(media):
            for b in r.get("because") or []:
                if isinstance(b, dict) and b.get("tmdb_id") is not None:
                    idx.setdefault(b["tmdb_id"], []).append((r, b.get("share") or 0))
        for v in idx.values():
            v.sort(key=lambda rs: -rs[1] * rs[0]["score"])
        return idx
    return db.cached(("seedidx", media), build)


@app.get("/api/home")
def home(media: str = "movie"):
    rows_all = _visible(media)
    if not rows_all:
        return _fast({"rows": []})
    year_now = int(time.strftime("%Y"))
    used = {}

    def take(items, n=24):
        return [r for r in items][:n]

    rows = [{"id": "top", "title": "Top picks for you", "items": take(rows_all), "see_all": {}}]
    wl = [r for r in _watchlist(media, fetch=False)["items"] if not r["owned"]]
    if wl:
        rows.append({"id": "watchlist", "title": "Your watchlist", "items": wl[:24], "see_all": {"view": "watchlist"}})

    # Because you watched: your most recent strongly-liked titles that drive several picks
    library = db.library()
    lib = sorted([r for r in library if (r["tmdb_id"] < 0) == (media == "tv") and (r["view_count"] or r["user_rating"])
                  and (not r["user_rating"] or r["user_rating"] >= 6)], key=lambda r: -(r["last_viewed_at"] or 0))
    seen_fb = sorted([(k, v) for k, v in db.feedback().items() if v["action"] == "seen" and (k < 0) == (media == "tv")
                      and (v.get("rating") or 0) >= 7], key=lambda kv: -kv[1]["at"])
    owned_new = sorted([r for r in library if (r["tmdb_id"] < 0) == (media == "tv") and not r["view_count"] and not r["user_rating"]],
                       key=lambda r: -(r["added_at"] or 0))
    seeds = [(r["tmdb_id"], r["title"], "watched") for r in lib[:40]] + [(k, v["title"], "watched") for k, v in seen_fb[:20]]
    owned_seeds = [(r["tmdb_id"], r["title"], "have") for r in owned_new[:60]]
    import random
    rnd = random.Random(int(time.time() // 3600))   # rotate which titles get a row, hourly
    rnd.shuffle(owned_seeds)
    made = {"watched": 0, "have": 0}
    index = _seed_index(media)
    for sid, title, kind in seeds + owned_seeds:
        if made[kind] >= (3 if kind == "watched" else 2):
            continue
        items = [r for r, _ in index.get(sid, [])]
        if len(items) >= 6:
            label = f"Because you watched {title}" if kind == "watched" else f"Because you have {title}"
            rows.append({"id": f"seed{sid}", "title": label, "items": take(items), "see_all": {"seed": sid, "seed_title": title, "seed_label": label}})
            made[kind] += 1

    if config.MY_PROVIDERS:
        mine = [r for r in rows_all if filters.streams_on_mine(r)]
        if len(mine) >= 6:
            rows.append({"id": "mine", "title": "Streaming on your services", "items": take(mine), "see_all": {"streaming": "mine"}})

    lib_rows = _visible_lib(media)
    if len(lib_rows) >= 6:
        rows.append({"id": "lib", "title": "Already in your library, not watched yet", "items": take(lib_rows), "see_all": {"tab": "library"}})

    up = upcoming(media)["items"]
    if len(up) >= 2:
        rows.append({"id": "upcoming", "title": "Coming soon for you", "items": up[:24], "see_all": {"view": "upcoming"}})
    if media == "movie":
        groups = _gaps()["groups"]
        g_items, seen_g = [], set()
        for rnd_i in range(4):   # round-robin across collections/directors keeps the row varied
            for g in groups:
                avail = [i for i in g["items"] if not i.get("upcoming") and i["key"] not in seen_g]
                if len(avail) > 0 and len(g_items) < 24:
                    seen_g.add(avail[0]["key"])
                    g_items.append({**avail[0], "gap": f"{g['owned']} of {g['total']} · {g['name']}"})
        if len(g_items) >= 4:
            rows.append({"id": "gaps", "title": "Finish what you started", "subtitle": "Missing pieces of collections and directors you own",
                         "items": g_items[:24], "see_all": {"view": "gaps"}})

    taste = db.get_meta(f"taste_{media}", [])
    kw = 0
    for t in taste:
        if not t["f"].startswith(("k:", "d:")):
            continue
        items = [r for r in rows_all if t["label"] in (r.get("matches") or [])]
        if len(items) >= 8:
            label = t["label"]
            title = f"More {label}" if t["f"].startswith("k:") else label
            rows.append({"id": f"m{t['f']}", "title": title[0].upper() + title[1:], "items": take(items), "see_all": {"match": label}})
            kw += 1
        if kw >= 3:
            break

    gems = sorted([r for r in rows_all if (r.get("tmdb_votes") or 0) < 1500 and r["score"] >= rows_all[min(len(rows_all) - 1, 150)]["score"]],
                  key=lambda r: -r["score"])
    if len(gems) >= 6:
        rows.append({"id": "gems", "title": "Hidden gems", "subtitle": "Strong matches most people haven't seen", "items": take(gems), "see_all": {"sort": "obscure"}})
    new = [r for r in rows_all if (r["year"] or 0) >= year_now - 2]
    if len(new) >= 6:
        rows.append({"id": "new", "title": "Recent releases for you", "items": take(new), "see_all": {"year_min": year_now - 2}})
    classics = [r for r in rows_all if r["year"] and r["year"] < 1975]
    if len(classics) >= 6:
        rows.append({"id": "classics", "title": "Classics for you", "items": take(classics), "see_all": {"year_max": 1974}})
    return _fast({"rows": rows})


# ======================= imports =======================

@app.post("/api/import/letterboxd")
async def import_letterboxd(request: Request, filename: str = "export.zip"):
    data = await security.read_upload(request, 50 * 1024 * 1024, "That file is too big for a Letterboxd export")
    if not data:
        raise HTTPException(400, "Empty upload")
    try:
        # unzipping and reading the CSVs happens off the main loop, so a big export doesn't freeze every other page
        await run_in_threadpool(imports.import_letterboxd_file, data, filename)
    except APIError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, f"Couldn't read that file: {e}")
    return {"started": True}


@app.post("/api/import/{source}")
def import_source(source: str):
    try:
        if source == "trakt":
            imports.import_trakt()
        elif source == "letterboxd-rss":
            imports.import_letterboxd_rss()
        elif source in ("plex-fill", "plex-overwrite"):
            imports.push_to_plex_job(source.split("-")[1])
        else:
            raise HTTPException(404, "unknown source")
    except APIError as e:
        raise HTTPException(400, str(e))
    return {"started": True}


@app.get("/api/import")
def import_status():
    return imports.state


# ======================= watchlist, don't-learn, search, gaps, coming soon =======================

class KeyBody(BaseModel):
    key: int
    title: str = ""
    on: bool = True


def _decorate(items):
    """Owned / watchlist / feedback flags for list results that didn't come from the scored pipeline."""
    owned, wl, fb = db.library_map(), db.watchlist(), db.feedback()
    for it in items:
        it["owned"] = it["key"] in owned
        it["watchlist"] = it["key"] in wl
        f = fb.get(it["key"])
        it["feedback"] = f["action"] if f else None
    return items


@app.post("/api/watchlist")
def watchlist_set(body: KeyBody):
    db.set_watchlist(body.key, body.title, body.on)
    if config.PLEX_WATCHLIST_SYNC and config.PLEX_URL and config.PLEX_TOKEN:
        try:
            plex = Plex(config.PLEX_URL, config.PLEX_TOKEN, user=config.PLEX_USER, pin=config.PLEX_USER_PIN)
            wl_keys = db.get_meta("plex_wl_keys") or {}
            media, _ = split_key(body.key)
            rk = plex.cloud_watchlist_set(wl_keys.get(str(body.key)), on=body.on, title=body.title, media=media)
            if rk:
                if body.on:
                    wl_keys[str(body.key)] = rk
                else:
                    wl_keys.pop(str(body.key), None)
                db.set_meta("plex_wl_keys", wl_keys)
        except Exception as e:
            log.warning("Plex Watchlist sync failed: %s", e)
    schedule_rescore()
    return {"ok": True, "watchlist": body.on}


@app.get("/api/watchlist")
def watchlist_get(media: str = "all"):
    return _watchlist(media, fetch=True)


def _watchlist(media, fetch):
    """fetch=False uses only details already saved, for For You, which mustn't wait on TMDB."""
    from .discover import ensure_details
    wl = db.watchlist()
    keys = [k for k in wl if media == "all" or (k < 0) == (media == "tv")]
    if fetch and config.TMDB_API_KEY:
        det = ensure_details(TMDB(config.TMDB_API_KEY), keys)
    else:
        det = {k: v[0] for k, v in db.tmdb_get_many(keys).items()}
    recs = {**db.recs_map("movie"), **db.recs_map("tv")}
    out = []
    for k in keys:
        d = det.get(k) or {}
        rd = d.get("release_date") or ""
        r = recs.get(k) or {}
        out.append({"key": k, "tmdb_id": abs(k), "media": "tv" if k < 0 else "movie", "title": d.get("title") or wl[k]["title"],
                    "year": int(rd[:4]) if len(rd) >= 4 else None, "poster_path": d.get("poster_path"),
                    "genres": [g["name"] for g in d.get("genres", [])], "score": r.get("score"), "because": r.get("because", []),
                    "matches": r.get("matches", []), "tmdb_rating": d.get("vote_average"), "added": wl[k]["at"]})
    return {"items": _decorate(out)}


@app.post("/api/noseed")
def noseed_set(body: KeyBody):
    db.set_noseed(body.key, body.title, body.on)
    schedule_rescore()
    return {"ok": True, "noseed": body.on}


@app.get("/api/noseed")
def noseed_get():
    return {"items": [{"key": k, "title": v["title"], "media": "tv" if k < 0 else "movie", "at": v["at"]} for k, v in db.noseed().items()]}


@app.get("/api/noseed/genres")
def noseed_genres():
    """Every genre on the titles you own, with how many titles carry it. Read from stored TMDB details only."""
    return {"genres": db.owned_genres()}


@app.get("/api/plex/sections")
def plex_sections():
    return {"sections": [{"key": k, **v} for k, v in db.get_meta("plex_sections", {}).items() if v.get("type") in ("movie", "show")]}


@app.get("/api/search")
def search_all(q: str, media: str = "all"):
    from . import extras
    if not q.strip():
        return {"items": [], "people": []}
    try:
        items, people = extras.search(q.strip(), media)
    except Exception as e:
        raise HTTPException(502, sync_mod.friendly_error(e))
    return {"items": _decorate(items), "people": people}


@app.get("/api/like/{media}/{tmdb_id}")
def more_like(media: str, tmdb_id: int):
    from . import extras
    try:
        res = extras.more_like(media, tmdb_id)
    except Exception as e:
        raise HTTPException(502, sync_mod.friendly_error(e))
    _decorate(res["items"])
    return res


@app.get("/api/gaps")
def gaps(kind: str = "all"):
    return _fast(_gaps(kind))


def _gaps(kind="all"):
    g = db.get_meta("gaps") or {"groups": []}
    groups = [x for x in g["groups"] if kind == "all" or x["type"] == kind]
    wanted = discover.already_wanted()   # checked when shown, so adding one in Radarr hides it straight away
    out = []
    for x in groups:
        _decorate(x["items"])
        keep, got, requested, hidden = [], 0, 0, 0   # say where the titles that aren't shown went
        for i in x["items"]:
            if i["owned"]:
                got += 1
            elif i["feedback"] == "dismissed":
                hidden += 1
            elif i["key"] in wanted:
                requested += 1
            else:
                keep.append(i)
        if keep:
            out.append({**x, "items": keep, "owned": x["owned"] + got, "requested": requested, "hidden": hidden})
    return {"at": g.get("_at"), "groups": out, "actors": bool(g.get("actors"))}


@app.get("/api/upcoming")
def upcoming(media: str = "all"):
    u = db.get_meta("upcoming") or {"items": []}
    items = [i for i in u["items"] if media == "all" or i["media"] == media]
    wanted = discover.already_wanted()   # checked when shown, so adding one in Radarr hides it straight away
    items = [i for i in _decorate(items) if i["feedback"] != "dismissed" and i["key"] not in wanted]
    return {"at": u.get("_at"), "items": items}


# ======================= auth =======================

@app.get("/login")
def login_page():
    return auth.login_page()


class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/login")
async def login(body: LoginBody, request: Request, response: Response):
    if not auth.enabled():
        return {"ok": True}
    if security.queue_full():   # turned away before counting, so it never counts against you
        raise HTTPException(429, "Too many sign-in attempts right now. Try again in a minute.")
    ip = security.client_ip(request)
    if not security.login_attempt(ip):   # counted before checking, so many at once can't all get a try
        raise HTTPException(429, "Too many wrong passwords. Wait 15 minutes and try again.")
    # the password is always checked, even for a wrong username, so the time taken doesn't reveal the username
    right = await security.check_login(body.password)
    if not (right and hmac.compare_digest(body.username.encode(), config.AUTH_USERNAME.encode())):
        await asyncio.sleep(1)   # slows guessing without holding up the rest of the app
        raise HTTPException(401, "Wrong username or password")
    security.login_ok(ip)
    auth.set_cookie(response, request, body.username)
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    auth.sign_out(request.cookies.get(auth.COOKIE, ""))   # a copy of the cookie stops working too
    response.delete_cookie(auth.COOKIE)
    return {"ok": True}


class AuthBody(BaseModel):
    username: str = ""
    password: str = ""
    current_password: str = ""
    enabled: bool = True


@app.post("/api/auth")
async def set_auth(body: AuthBody, request: Request, response: Response):
    """Turn sign-in on (with a new username/password), change it, or turn it off. Once it's on, any change needs the
    current password, so someone using a signed-in browser (or a page acting through it) can't take the app over.
    The current password gets the same limits as signing in, plus one for the account whatever address is claimed."""
    if auth.enabled():
        if security.queue_full():   # turned away before counting, so it never counts against you
            raise HTTPException(429, "Too many sign-in attempts right now. Try again in a minute.")
        ip = security.client_ip(request)
        allowed, slow = security.change_attempt(ip)
        if not allowed:
            raise HTTPException(429, "Too many wrong passwords. Wait 15 minutes and try again.")
        if not await security.check_login(body.current_password, slow=slow):
            await asyncio.sleep(1)
            raise HTTPException(403, "Enter your current password to change sign-in")
        security.change_ok(ip)
    if not body.enabled:
        await run_in_threadpool(config.save, {"AUTH_USERNAME": "", "AUTH_PASSWORD_HASH": ""})
        return {"ok": True, "auth": False}
    if not body.username.strip() or len(body.password) < 8:
        raise HTTPException(400, "Pick a username and a password of at least 8 characters")
    hashed = await run_in_threadpool(auth.hash_password, body.password)
    await run_in_threadpool(config.save, {"AUTH_USERNAME": body.username.strip(), "AUTH_PASSWORD_HASH": hashed})
    auth.set_cookie(response, request, body.username.strip())
    return {"ok": True, "auth": True}


@app.get("/api/health")
def health():
    from . import __version__
    return {"ok": True, "version": __version__}


# ======================= Plex Home users, Your Taste, Tonight's Pick, Webhooks, Calendar =======================

@app.get("/api/plex/users")
def plex_home_users():
    if not (config.PLEX_URL and config.PLEX_TOKEN):
        return {"users": []}
    return {"users": Plex(config.PLEX_URL, config.PLEX_TOKEN).home_users()}


_TASTE_GROUPS = [
    ("directors", "Directors", ("d:",)),
    ("actors", "Actors", ("c:",)),
    ("crew", "Writers & crew", ("w:", "p:", "m:")),
    ("genres", "Genres", ("g:",)),
    ("keywords", "Themes & keywords", ("k:",)),
    ("networks", "Networks & franchises", ("n:", "o:")),
    ("decades", "Decades", ("y:",)),
    ("languages", "Languages", ("l:",)),
]


@app.get("/api/taste")
def taste_profile(media: str = "movie"):
    if media not in ("movie", "tv"):
        media = "movie"
    taste = db.get_meta(f"taste_{media}") or []
    model = db.get_meta(f"model_{media}") or {}
    groups = []
    for gid, title, prefixes in _TASTE_GROUPS:
        rows = [t for t in taste if t["f"].startswith(prefixes)][:16]
        if rows:
            groups.append({"id": gid, "title": title, "items": rows})
    seeds = sorted((model.get("seeds") or {}).values(),
                   key=lambda s: (-(s.get("rating") or 0), -(s.get("last_viewed_at") or 0)))[:18]
    labels = db.get_meta("taste_labels") or {}
    shown = {t["f"] for g in groups for t in g["items"]}
    muted_extra = [{"f": f, "label": labels.get(f, f)} for f in config.TASTE_MUTE if f not in shown]
    return _fast({"media": media, "groups": groups, "seeds": seeds,
                  "muted": list(config.TASTE_MUTE), "muted_extra": muted_extra, "boosted": list(config.TASTE_BOOST)})


class TasteAdjust(BaseModel):
    feature: str
    action: str   # mute | boost | reset
    label: str = ""


@app.post("/api/taste/adjust")
def taste_adjust(body: TasteAdjust):
    f = (body.feature or "").strip()
    if not f or body.action not in ("mute", "boost", "reset"):
        raise HTTPException(400, "Invalid taste adjustment")
    muted = [x for x in config.TASTE_MUTE if x != f]
    boosted = [x for x in config.TASTE_BOOST if x != f]
    if body.action == "mute":
        muted.append(f)
        if body.label:
            labels = dict(db.get_meta("taste_labels") or {})
            labels[f] = body.label.strip()[:120]   # shown on the page (escaped); keep it a name, not a novel
            db.set_meta("taste_labels", labels)
    elif body.action == "boost":
        boosted.append(f)
    config.save({"TASTE_MUTE": muted, "TASTE_BOOST": boosted})
    schedule_rescore()
    return {"ok": True, "muted": muted, "boosted": boosted}


@app.get("/api/tonight")
def tonights_pick(media: str = "movie", source: str = "all", max_runtime: int = 0, genre: str = "", count: int = 4):
    """Return a varied handful of top picks matching tonight's mood/runtime/source."""
    import random
    if media not in ("movie", "tv"):
        media = "movie"
    count = max(1, min(count, 8))
    if source == "library":
        pool = list(db.libpicks(media))
    else:
        pool = list(db.recs(media))
        fb = db.feedback()
        pool = [r for r in pool if r["key"] not in fb]
    if source == "streaming":
        mine = {str(x) for x in (config.MY_PROVIDERS or [])}
        pool = [r for r in pool if any(str(p.get("id")) in mine for p in ((r.get("providers") or {}).get("flatrate") or []))]
    if max_runtime > 0:
        pool = [r for r in pool if r.get("runtime") and r["runtime"] <= max_runtime]
    if genre:
        gl = genre.strip().lower()
        pool = [r for r in pool if any(g.lower() == gl for g in (r.get("genres") or []))]
    top = pool[:min(40, len(pool))]
    if len(top) <= count:
        return _fast({"items": top, "pool": len(pool)})
    # weighted sample favoring higher-ranked picks without always returning the exact same top 4
    chosen, avail = [], list(top)
    for _ in range(count):
        weights = [max(1, len(avail) - i) ** 1.5 for i in range(len(avail))]
        pick = random.choices(avail, weights=weights, k=1)[0]
        chosen.append(pick)
        avail.remove(pick)
    return _fast({"items": chosen, "pool": len(pool)})


@app.post("/api/settings/webhook-token")
def rotate_webhook_token():
    import secrets as _sec
    tok = _sec.token_urlsafe(24)
    config.save({"WEBHOOK_TOKEN": tok})
    return {"ok": True, "token": tok}


def _webhook_is_mine(payload):
    """Plex sends webhooks for everyone who plays from your server. Only your own plays and ratings (or those of the
    Plex Home user chosen in Settings) should shape your picks. Plex marks events from the account that set up the
    webhook with "user": true. Payloads without Plex's fields (Tautulli's are whatever you configure) are trusted."""
    acct = payload.get("Account") or {}
    if not acct and "user" not in payload:
        return True
    if config.PLEX_USER:
        want = config.PLEX_USER.strip().lower()
        return want in (str(acct.get("id", "")).strip().lower(), str(acct.get("title", "")).strip().lower())
    return payload.get("user") is True


def _webhook_rating(payload):
    """Plex's 0-10 rating, or None if it isn't a real number in range."""
    try:
        r = float(payload.get("rating"))
    except (TypeError, ValueError):
        return None
    return r if math.isfinite(r) and 0 <= r <= 10 else None


@app.post("/api/webhook/{token}")
async def incoming_webhook(token: str, request: Request):
    """Receive Plex, Tautulli, Radarr or Sonarr webhooks to update watch/library state between nightly syncs."""
    if not config.WEBHOOK_TOKEN or not hmac.compare_digest(token.encode(), config.WEBHOOK_TOKEN.encode()):
        raise HTTPException(403, "Invalid webhook token")
    ctype = (request.headers.get("content-type") or "").lower()
    raw = await security.read_upload(request, 2 * 1024 * 1024, "Webhook payload too large")
    payload = {}
    if "multipart/form-data" in ctype:
        # Plex sends multipart/form-data with a JSON "payload" part (often with a Content-Type header line)
        m = re.search(rb'name="payload"[^\r\n]*(?:\r?\n[^\r\n]+)*\r?\n\r?\n(.*?)\r?\n--', raw, re.S)
        if m:
            try:
                payload = json.loads(m.group(1).decode("utf-8", "replace"))
            except ValueError:
                payload = {}
    else:
        try:
            payload = json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except ValueError:
            payload = {}
    event = (payload.get("event") or payload.get("eventType") or "").lower()
    changed = False
    # Plex webhook: media.scrobble / media.rate / library.new
    meta = payload.get("Metadata") or {}
    if meta and event in ("media.scrobble", "media.rate", "library.new") and (event == "library.new" or _webhook_is_mine(payload)):
        rk = str(meta.get("ratingKey") or "")
        lib = db.library()
        hit = next((r for r in lib if rk and str(r.get("plex_key") or "") == rk), None)
        if hit:
            if event == "media.scrobble":
                db.conn().execute("UPDATE library SET view_count = COALESCE(view_count, 0) + 1, last_viewed_at = ? WHERE tmdb_id = ?",
                                  (int(time.time()), hit["tmdb_id"]))
                db.commit(); db.bump(); changed = True
            elif event == "media.rate" and _webhook_rating(payload) is not None:
                db.set_library_rating(hit["tmdb_id"], _webhook_rating(payload)); changed = True
        else:
            from .clients import parse_plex_guids
            guids = parse_plex_guids(meta)
            if guids.get("tmdb_id"):
                media = "tv" if meta.get("type") in ("show", "episode", "season") else "movie"
                k = key_for(media, guids["tmdb_id"])
                if event == "media.scrobble":
                    db.set_feedback(k, "seen", meta.get("title") or "", source="plex"); changed = True
    # Radarr / Sonarr webhooks
    if event in ("download", "movieadded", "grab") and isinstance(payload.get("movie"), dict):
        tid = payload["movie"].get("tmdbId")
        if tid:
            ids = set(db.get_meta("radarr_ids", []))
            ids.add(int(tid))
            db.set_meta("radarr_ids", sorted(ids)); changed = True
    if event in ("download", "seriesadd", "grab") and isinstance(payload.get("series"), dict):
        tid = payload["series"].get("tmdbId")
        if tid:
            keys = set(db.get_meta("sonarr_keys", []))
            keys.add(key_for("tv", int(tid)))
            db.set_meta("sonarr_keys", sorted(keys)); changed = True
    if changed:
        schedule_rescore()
    return {"ok": True, "event": event, "updated": changed}


@app.get("/api/blend")
def blend_titles(a: int, b: int, media: str = "movie", count: int = 12):
    """Find titles that sit halfway between two movies or shows (e.g. for watching with someone)."""
    if media not in ("movie", "tv"):
        media = "movie"
    count = max(1, min(count, 24))
    ka = key_for(media, abs(a))
    kb = key_for(media, abs(b))
    from .discover import ensure_details
    det_ab = ensure_details(TMDB(config.TMDB_API_KEY), [ka, kb]) if config.TMDB_API_KEY else {k: v[0] for k, v in db.tmdb_get_many([ka, kb]).items()}
    da, db_item = det_ab.get(ka), det_ab.get(kb)
    if not da or not db_item or da.get("missing") or db_item.get("missing"):
        raise HTTPException(404, "Couldn't load details for both titles")
    model = db.get_meta(f"model_{media}") or {"idf": {}, "idf_default": 1.0}
    fa, la = engine.features(da)
    fb_f, lb = engine.features(db_item)
    va = engine.item_vec(model, fa)
    vb = engine.item_vec(model, fb_f)
    mid = engine._normalize({k: va.get(k, 0.0) + vb.get(k, 0.0) for k in set(va) | set(vb)})
    # Candidates: TMDB recs/similar of A and B + our scored recs & unwatched library picks
    rec_ids = set()
    for d in (da, db_item):
        for lst in ("recommendations", "similar"):
            for it in d.get(lst, [])[:20]:
                if it.get("id"):
                    rec_ids.add(key_for(media, it["id"]))
    pool_map = {r["key"]: r for r in db.recs(media)}
    for r in db.libpicks(media):
        pool_map.setdefault(r["key"], r)
    cand_keys = (set(pool_map) | rec_ids) - {ka, kb}
    det_cands = {k: v[0] for k, v in db.tmdb_get_many(list(cand_keys)[:1500]).items()}
    if rec_ids and config.TMDB_API_KEY:
        missing_rec = [k for k in rec_ids - {ka, kb} if k not in det_cands][:20]
        if missing_rec:
            det_cands.update(ensure_details(TMDB(config.TMDB_API_KEY), missing_rec))
    dismissed = {k for k, v in db.feedback().items() if v.get("action") == "dismissed"}
    scored = []
    for k, d in det_cands.items():
        if k in dismissed or not d or d.get("missing"):
            continue
        fc, lc = engine.features(d)
        vc = engine.item_vec(model, fc)
        sim_a, sim_b = engine._cos(va, vc), engine._cos(vb, vc)
        # Geometric-style balance rewards titles close to BOTH A and B, not just one of them
        sim = engine._cos(mid, vc) + 0.5 * min(sim_a, sim_b) + (0.08 if k in rec_ids else 0.0)
        if sim <= 0:
            continue
        base = pool_map.get(k)
        rd = d.get("release_date") or ""
        item = dict(base) if base else {
            "key": k, "tmdb_id": abs(k), "media": media, "title": d.get("title"),
            "year": int(rd[:4]) if len(rd) >= 4 else None, "poster_path": d.get("poster_path"),
            "runtime": d.get("runtime"), "genres": [g["name"] for g in d.get("genres", [])],
            "tmdb_rating": d.get("vote_average"), "tmdb_votes": d.get("vote_count"),
        }
        shared = [lc[fk] for fk in sorted(fc, key=lambda x: -(mid.get(x, 0) * vc.get(x, 0)))
                  if mid.get(fk, 0) > 0 and not fk.startswith(("y:", "l:"))][:3]
        item["score"] = round(min(0.99, sim), 4)
        item["matches"] = shared
        scored.append((sim, item))
    scored.sort(key=lambda x: -x[0])
    return _fast({"a": {"key": ka, "title": da.get("title")}, "b": {"key": kb, "title": db_item.get("title")},
                  "items": [it for _, it in scored[:count]]})


@app.get("/api/backup")
def export_backup():
    """Export human-curated data (non-secret settings, feedback, watchlist, don't-learn) as a small JSON file."""
    from . import __version__
    saved = config._saved()
    safe_settings = {k: v for k, v in saved.items() if k in config.FIELDS and not config.FIELDS[k][2]}
    payload = {
        "app": config.APP_NAME, "version": __version__, "exported_at": int(time.time()),
        "settings": safe_settings,
        "feedback": list(db.feedback().values()),
        "watchlist": list(db.watchlist().values()),
        "noseed": list(db.noseed().values()),
        "taste_labels": db.get_meta("taste_labels") or {},
    }
    return Response(json.dumps(payload, indent=2), media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="filmhound-backup.json"'})


NOT_RESTORED = ("AUTH_", "ALLOWED_HOSTS", "SPOTIFY_", "TRAKT_", "WEBHOOK_")


@app.post("/api/backup/restore")
async def restore_backup(request: Request):
    raw = await security.read_upload(request, 10 * 1024 * 1024, "Backup file is too large")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except Exception:
        raise HTTPException(400, "That doesn't look like a valid backup file")
    if not isinstance(data, dict) or data.get("app") != config.APP_NAME:
        raise HTTPException(400, "That backup wasn't created by Filmhound")
    # Sign-in, the addresses the app answers on, and account connections are never taken from a file
    sets = {k: v for k, v in (data.get("settings") or {}).items()
            if k in config.FIELDS and not config.FIELDS[k][2] and not k.startswith(NOT_RESTORED)}
    # A backup can't move a saved key to another server: an address whose key isn't in the file is left as it is
    current = {k: getattr(config, k) for k in config.FIELDS}
    for pair in SECRET_PAIRS:
        if pair[0] in sets and security.secret_host_guard({pair[0]: sets[pair[0]]}, current, (pair,)):
            sets.pop(pair[0])
    if sets:
        try:
            config.save(sets)
        except ValueError as e:
            raise HTTPException(400, f"Invalid value in the backup: {e}")
    restored = {"settings": len(sets), "feedback": 0, "watchlist": 0, "noseed": 0}
    for row in data.get("feedback") or []:
        if isinstance(row, dict) and row.get("tmdb_id") and row.get("action"):
            db.set_feedback(int(row["tmdb_id"]), str(row["action"]), row.get("title"), row.get("rating"), row.get("source"), commit=False)
            restored["feedback"] += 1
    db.commit(); db.bump_user()
    for row in data.get("watchlist") or []:
        if isinstance(row, dict) and row.get("tmdb_id"):
            db.set_watchlist(int(row["tmdb_id"]), row.get("title") or "", on=True)
            restored["watchlist"] += 1
    for row in data.get("noseed") or []:
        if isinstance(row, dict) and row.get("tmdb_id"):
            db.set_noseed(int(row["tmdb_id"]), row.get("title") or "", on=True)
            restored["noseed"] += 1
    labels = data.get("taste_labels")
    if isinstance(labels, dict):
        db.set_meta("taste_labels", {str(k)[:200]: str(v).strip()[:120] for k, v in labels.items()
                                     if isinstance(v, str) and v.strip()})
    schedule_rescore()
    return {"ok": True, "restored": restored}
