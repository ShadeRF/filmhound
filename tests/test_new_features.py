"""Tests for new features: cache pruning, Plex Home users, Your Taste mute/boost,
Tonight's Pick, incoming webhooks, release alerts, and Plex Watchlist sync."""
import os
import sys
import tempfile
import time
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, config, db, engine, notify  # noqa: E402
from app.clients import Plex  # noqa: E402
import app.main as m  # noqa: E402

db.init()
c = TestClient(m.app, base_url="http://tower:8788")
APP = {"x-hound": "1"}


def test_prune_cache_keeps_referenced_tmdb():
    old = int(time.time()) - 120 * 86400
    db.conn().execute("INSERT OR REPLACE INTO tmdb(tmdb_id, json, fetched_at) VALUES (?, ?, ?)", (999001, '{"title":"Old"}', old))
    db.conn().execute("INSERT OR REPLACE INTO tmdb(tmdb_id, json, fetched_at) VALUES (?, ?, ?)", (999002, '{"title":"Kept"}', old))
    db.set_watchlist(999002, "Kept", on=True)
    db.set_meta("person_12345", {"at": old, "name": "Stale"})
    db.commit()
    removed = db.prune_cache(max_age_days=90, meta_days=30)
    assert removed >= 2
    assert 999001 not in db.tmdb_get_many([999001, 999002])
    assert 999002 in db.tmdb_get_many([999001, 999002])
    assert db.get_meta("person_12345") is None
    db.set_watchlist(999002, "Kept", on=False)


def test_taste_mute_and_boost_affect_model():
    details = {
        1: {"id": 1, "title": "A", "genres": [{"id": 18, "name": "Drama"}, {"id": 27, "name": "Horror"}], "keywords": [], "cast": [], "crew": []},
    }
    config.save({"TASTE_MUTE": ["g:27"], "TASTE_BOOST": ["g:18"]})
    try:
        model = engine.build_model({1: (1.0, "A")}, set(), details)
        assert "g:27" not in model["pos"]
        assert "g:18" in model["pos"]
    finally:
        config.save({"TASTE_MUTE": [], "TASTE_BOOST": []})


def test_taste_and_tonight_routes():
    # put the real picks and taste back afterwards, so later tests see the library they expect
    keep_recs, keep_taste = list(db.recs("movie")), db.get_meta("taste_movie")
    db.set_meta("taste_movie", [{"f": "g:18", "label": "Drama", "w": 0.5}])
    db.replace_recs([{"key": 10, "tmdb_id": 10, "media": "movie", "title": "Short Film", "year": 2020, "runtime": 88,
                      "genres": ["Drama"], "score": 0.9, "providers": {"flatrate": [{"id": 8}]}}], "movie")
    try:
        r = c.get("/api/taste?media=movie")
        assert r.status_code == 200 and r.json()["groups"]
        r2 = c.post("/api/taste/adjust", json={"feature": "g:18", "action": "boost"}, headers=APP)
        assert r2.status_code == 200 and "g:18" in r2.json()["boosted"]
        c.post("/api/taste/adjust", json={"feature": "g:18", "action": "reset"}, headers=APP)
        r3 = c.get("/api/tonight?media=movie&max_runtime=100")
        assert r3.status_code == 200 and r3.json()["items"][0]["tmdb_id"] == 10
    finally:
        db.replace_recs(keep_recs, "movie")
        db.set_meta("taste_movie", keep_taste)


def test_webhook_token_and_events():
    assert c.post("/api/webhook/wrong", json={"event": "media.scrobble"}).status_code == 403
    tok = c.post("/api/settings/webhook-token", headers=APP).json()["token"]
    r = c.post(f"/api/webhook/{tok}", json={"eventType": "Download", "movie": {"tmdbId": 555}})
    assert r.status_code == 200 and r.json()["updated"] is True
    assert 555 in db.get_meta("radarr_ids", [])
    # an odd token (not plain letters) is a refusal, not a server error
    assert c.post("/api/webhook/caf%C3%A9", json={}).status_code == 403
    # Real Plex multipart webhook with Content-Type: application/json on the payload part
    body = (b'--b\r\nContent-Disposition: form-data; name="payload"\r\nContent-Type: application/json\r\n\r\n'
            b'{"event":"media.scrobble","user":true,"Metadata":{"type":"movie","title":"Casablanca","Guid":[{"id":"tmdb://289"}]}}\r\n--b--\r\n')
    r2 = c.post(f"/api/webhook/{tok}", content=body, headers={"Content-Type": "multipart/form-data; boundary=b"})
    assert r2.status_code == 200 and r2.json()["updated"] is True and 289 in db.feedback()
    db.delete_feedback(289)
    config.save({"WEBHOOK_TOKEN": ""})


def test_notify_targets():
    fake_resp = MagicMock(status_code=200)
    with patch("app.notify.requests.post", return_value=fake_resp) as post:
        sent = notify.send("Hello", ["Line 1"], url="https://discord.com/api/webhooks/1/abc")
        assert sent == ["Discord"] and post.called
        sent = notify.send("Hello", ["Line 1"], url="https://ntfy.sh/mytopic")
        assert sent == ["ntfy"]
        sent = notify.send("Hello", ["Line 1"], url="ntfy.sh/mytopic")   # typed without https://
        assert sent == ["ntfy"] and post.call_args[0][0] == "https://ntfy.sh/mytopic"
        notify.send("New from Studio Ghibli: 千と千尋", ["x"], url="https://ntfy.sh/mytopic")
        post.call_args[1]["headers"]["Title"].encode("latin-1")   # sendable as a header
        sent = notify.send("Hello", ["Line 1"], url="https://example.com/hook?discord.com/api/webhooks/x")
        assert sent == ["webhook"], "only Discord's own address counts as Discord"
        sent = notify.send("Hello", ["Line 1"], url="", pushover_token="t", pushover_user="u")
        assert sent == ["Pushover"]


def test_plex_home_user_switch():
    with patch("app.clients.requests.get") as g, patch("app.clients.requests.post") as p:
        g.return_value = MagicMock(status_code=200, json=lambda: {"users": [{"id": 7, "title": "Alex", "admin": False, "protected": False}]})
        p.return_value = MagicMock(status_code=200, json=lambda: {"authToken": "alex-token"})
        plex = Plex("http://plex:32400", "admin-token", user="Alex")
        assert plex.s.headers["X-Plex-Token"] == "alex-token"


def test_webhooks_only_count_your_own_plays_and_ratings():
    """Plex sends webhooks for everyone who plays from your server; only yours (or the chosen Home user's) count."""
    keep = config.PLEX_USER
    try:
        config.save({"PLEX_USER": ""})
        assert m._webhook_is_mine({"user": True, "Account": {"id": 1, "title": "me"}})
        assert not m._webhook_is_mine({"user": False, "Account": {"id": 7, "title": "flatmate"}})
        assert m._webhook_is_mine({"event": "custom"}), "payloads without Plex's fields (Tautulli) are trusted"
        config.save({"PLEX_USER": "Kid"})
        assert m._webhook_is_mine({"user": False, "Account": {"id": 9, "title": "kid"}})
        assert not m._webhook_is_mine({"user": True, "Account": {"id": 1, "title": "me"}})
    finally:
        config.save({"PLEX_USER": keep})
    assert m._webhook_rating({"rating": 8}) == 8.0
    for bad in (float("nan"), float("inf"), -1, 11, "x", None):
        assert m._webhook_rating({"rating": bad}) is None, bad


def test_secrets_stay_out_of_alert_and_plex_home_errors():
    from app import security
    from app.clients import APIError
    with patch("app.notify.requests.post", return_value=MagicMock(ok=False, status_code=404)):
        try:
            notify.send("Hello", ["x"], url="https://discord.com/api/webhooks/123/secret-webhook-token")
            raise AssertionError("a failed alert looked sent")
        except APIError as e:
            assert "secret-webhook-token" not in str(e) and "Discord answered 404" in str(e)
    import requests
    with patch("app.notify.requests.post", side_effect=requests.ConnectionError("POST https://ntfy.sh/private-topic failed")):
        try:
            notify.send("Hello", ["x"], url="https://ntfy.sh/private-topic")
        except APIError as e:
            assert "private-topic" not in str(e) and e.__cause__ is None
    assert "1234" not in security.redact("POST https://plex.tv/api/v2/home/users/5/switch?pin=1234 failed")


def test_every_kind_of_taste_feature_has_a_group_on_the_taste_page():
    """Your Taste groups features by their prefix; one the engine makes but no group lists would never show."""
    covered = [pre for _, _, prefixes in m._TASTE_GROUPS for pre in prefixes]
    assert sorted(covered) == sorted(f"{k}:" for k in engine.FEATURE_WEIGHTS), covered
    assert len(covered) == len(set(covered)), "a prefix is in two groups"


def test_backup_and_restore():
    db.set_watchlist(88801, "Backup Movie", on=True)
    r = c.get("/api/backup")
    assert r.status_code == 200 and r.json()["app"] == "Filmhound"
    data = r.content
    db.set_watchlist(88801, "Backup Movie", on=False)
    r2 = c.post("/api/backup/restore", content=data, headers={"Content-Type": "application/json", **APP})
    assert r2.status_code == 200 and 88801 in db.watchlist()
    db.set_watchlist(88801, "Backup Movie", on=False)


def test_blend_two_titles():
    for tid, title, genres in (
        (701, "Title A", [{"id": 18, "name": "Drama"}, {"id": 53, "name": "Thriller"}]),
        (702, "Title B", [{"id": 53, "name": "Thriller"}, {"id": 9648, "name": "Mystery"}]),
        (703, "Bridge Film", [{"id": 18, "name": "Drama"}, {"id": 53, "name": "Thriller"}, {"id": 9648, "name": "Mystery"}]),
    ):
        db.tmdb_put(tid, {"id": tid, "title": title, "release_date": "2020-01-01", "genres": genres, "keywords": [], "cast": [], "crew": []})
    db.commit()
    keep_recs = db.recs("movie")
    db.replace_recs([{"key": 703, "tmdb_id": 703, "media": "movie", "title": "Bridge Film", "score": 0.8}], "movie")
    try:
        r = c.get("/api/blend?a=701&b=702&media=movie")
        assert r.status_code == 200 and r.json()["items"][0]["tmdb_id"] == 703
    finally:
        db.replace_recs(keep_recs, "movie")


def test_jellyfin_client():
    from app.clients import Jellyfin
    jf = Jellyfin("http://jf:8096", "secret-key")
    responses = {
        "/Users": [{"Id": "u1", "Name": "Matt", "Policy": {"IsAdministrator": True}}],
        "/Users/u1/Views": {"Items": [{"Id": "v1", "Name": "Movies", "CollectionType": "movies"}]},
        "/Users/u1/Items": {"TotalRecordCount": 1, "Items": [{
            "Id": "m1", "Name": "Rear Window", "ProductionYear": 1954,
            "ProviderIds": {"Tmdb": "567", "Imdb": "tt0047396"},
            "UserData": {"Played": True, "PlayCount": 2, "IsFavorite": True},
        }]},
    }
    with patch.object(jf, "_get", side_effect=lambda p, **kw: responses[p]):
        rows = list(jf.movies())
        assert len(rows) == 1 and rows[0]["tmdb_id"] == 567 and rows[0]["user_rating"] == 9.0


def test_restore_cannot_move_a_saved_key():
    old_labels = db.get_meta("taste_labels")
    config.save({"PLEX_URL": "http://tower:32400", "PLEX_TOKEN": "tok-keep"})
    try:
        bk = {"app": "Filmhound", "settings": {"PLEX_URL": "http://evil.example:32400", "PLEX_LIBRARIES": ["Films"]},
              "taste_labels": {"g:18": "  Drama  ", "bad": 5}}
        r = c.post("/api/backup/restore", json=bk, headers=APP)
        assert r.status_code == 200 and config.PLEX_URL == "http://tower:32400" and config.PLEX_LIBRARIES == ["Films"]
        assert db.get_meta("taste_labels") == {"g:18": "Drama"}
    finally:
        config.save({"PLEX_URL": "", "PLEX_TOKEN": "", "PLEX_LIBRARIES": []})
        db.set_meta("taste_labels", old_labels)


def test_restore_skips_access_settings():
    before = config.ALLOWED_HOSTS
    bk = {"app": "Filmhound", "settings": {"ALLOWED_HOSTS": "evil.example", "TRAKT_USERNAME": "someone"}}
    old_trakt = config.TRAKT_USERNAME
    assert c.post("/api/backup/restore", json=bk, headers=APP).status_code == 200
    assert config.ALLOWED_HOSTS == before and config.TRAKT_USERNAME == old_trakt
