"""Fixes from the December 2026 code sweep: ratings, Letterboxd files, imports, starting a sync, uploads, keys on
redirects, the "More picks" cursor, database file permissions, the IMDb reload and cached lists."""
import io
import os
import stat
import sys
import threading
import time
import zipfile

sys.path.insert(0, os.path.dirname(__file__))
import test_end_to_end as t  # noqa: E402  (sets DATA_DIR and the fake services first)

from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, discover, imports, security  # noqa: E402
import app.main as m  # noqa: E402

db.init()
c = TestClient(m.app)


def test_ratings_must_be_a_real_number_from_0_to_10():
    for bad in ("NaN", "Infinity", "-Infinity", -1, 11):
        body = f'{{"tmdb_id": 777001, "media": "movie", "action": "seen", "rating": {bad}}}'
        r = c.post("/api/feedback", content=body, headers={"content-type": "application/json"})
        assert r.status_code in (400, 422), (bad, r.status_code)
        r = c.post("/api/rate", content=f'{{"key": 777001, "rating": {bad}}}', headers={"content-type": "application/json"})
        assert r.status_code in (400, 422), (bad, r.status_code)
    assert 777001 not in db.feedback(), "a bad rating was saved"
    assert c.get("/api/feedback").status_code == 200   # History still loads
    assert c.post("/api/rate", json={"key": 777001, "rating": 7}).status_code == 200
    db.delete_feedback(777001)


def test_letterboxd_skips_bad_ratings_instead_of_failing():
    csv = "Date,Name,Year,Letterboxd URI,Rating\n2024-01-01,Good,2001,x,4.5\n2024-01-02,Odd,2002,x,nan\n" \
          "2024-01-03,Typo,2003,x,four\n2024-01-04,Huge,2004,x,inf\n2024-01-05,Unrated,2005,x,\n"
    films = imports._read_letterboxd(csv.encode(), "ratings.csv")
    assert films == {("Good", "2001"): 9.0, ("Odd", "2002"): None, ("Typo", "2003"): None,
                     ("Huge", "2004"): None, ("Unrated", "2005"): None}


def test_a_renamed_letterboxd_csv_is_read_by_its_columns():
    watched = "Date,Name,Year,Letterboxd URI\n2024-01-01,Heat,1995,x\n"
    ratings = "Date,Name,Year,Letterboxd URI,Rating\n2024-01-01,Heat,1995,x,5\n"
    assert imports._read_letterboxd(watched.encode(), "watched (1).csv") == {("Heat", "1995"): None}
    assert imports._read_letterboxd(ratings.encode(), "ratings-2.csv") == {("Heat", "1995"): 10.0}
    assert imports._read_letterboxd(("\ufeff" + ratings).encode(), "my films.CSV") == {("Heat", "1995"): 10.0}
    try:
        imports._read_letterboxd(b"Title,When\nHeat,1995\n", "something.csv")
        raise AssertionError("a file without a Name column was accepted")
    except imports.APIError as e:
        assert "Name column" in str(e)
    # the export zip still works as before
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("watched.csv", watched)
        z.writestr("ratings.csv", ratings)
    assert imports._read_letterboxd(buf.getvalue(), "letterboxd-export.zip") == {("Heat", "1995"): 10.0}


def test_a_failed_import_shows_no_keys_and_doesnt_re_score(monkeypatch):
    config.save({"TMDB_API_KEY": "tmdbsecret123456"})
    started = []
    monkeypatch.setattr(m.syncer, "start", lambda full=True: started.append(full) or True)

    def boom():
        raise OSError("GET https://api.themoviedb.org/3/search?api_key=tmdbsecret123456 refused")
    imports._run("letterboxd", boom)
    for _ in range(100):
        if not imports.state["running"] and imports.state["error"]:
            break
        time.sleep(0.02)
    assert imports.state["error"] and "tmdbsecret123456" not in imports.state["error"]
    assert started == [], "a failed import re-scored anyway"
    imports._run("letterboxd", lambda: "Imported 0 films")
    for _ in range(100):
        if started:
            break
        time.sleep(0.02)
    assert started == [False], "a finished import should re-score"


def test_the_nightly_rating_copy_waits_for_a_running_import(monkeypatch):
    calls = []
    monkeypatch.setattr(imports, "push_ratings_to_plex", lambda **kw: calls.append(kw) or (0, 0))
    assert imports._lock.acquire(blocking=False)
    try:
        assert imports.push_ratings_during_sync() == (0, 0) and calls == [], "copied ratings in the middle of an import"
    finally:
        imports._lock.release()
    imports.push_ratings_during_sync()
    assert calls == [{"track": False}] and imports._lock.acquire(blocking=False)
    imports._lock.release()


def test_a_sync_that_says_it_started_really_runs():
    """A re-score starting at the same moment used to make start() say yes while its thread quietly did nothing."""
    ran, gate = [], threading.Event()

    class Slow(m.Syncer):
        def _run_locked(self, full):
            try:
                ran.append(full)
                gate.wait(5)
            finally:
                self.state["running"] = False
                self.lock.release()
    s = Slow(t.FakePlex, t.FakeTMDB, t.FakeSeerr, lambda: iter([]))
    assert s.start(full=False) is True
    assert s.start(full=True) is False, "a second sync was promised while one was running"
    gate.set()
    for _ in range(100):
        if not s.lock.locked():
            break
        time.sleep(0.02)
    assert ran == [False]
    assert s.start(full=True) is True
    for _ in range(100):
        if ran == [False, True]:
            break
        time.sleep(0.02)
    assert ran == [False, True]


def test_letterboxd_upload_is_read_off_the_main_loop(monkeypatch):
    seen = {}

    def fake_import(data, filename):
        seen["thread"] = threading.current_thread().name
    monkeypatch.setattr(imports, "import_letterboxd_file", fake_import)
    r = c.post("/api/import/letterboxd?filename=watched.csv", content=b"Name,Year\nHeat,1995\n")
    assert r.status_code == 200 and seen["thread"] != threading.main_thread().name


def test_sessions_with_keys_drop_them_on_a_redirect_elsewhere():
    from app import clients
    plex = clients.Plex("http://tower:32400", "plextoken12345")
    radarr = clients.Radarr("http://tower:7878", "radarrkey12345")
    tmdb = clients.TMDB("v3key1234567890")
    for client in (plex, radarr, tmdb):
        assert isinstance(client.s, security.KeySession), type(client).__name__
    assert tmdb.s.get_adapter("https://api.themoviedb.org")._pool_maxsize >= config.TMDB_WORKERS


def test_a_broken_more_cursor_is_a_clear_error_not_a_crash():
    config.save({"TMDB_API_KEY": "tmdbsecret123456"})
    for bad in ("garbage", "d:abc:1", "s:1", "s:x.y", "d:inf:0;x"):
        r = c.get(f"/api/more?media=movie&cursor={bad}")
        assert r.status_code == 400 and "Reload" in r.json()["detail"], bad
    for good in ("d:inf:0", "d:3.5:-12", "d:1e-05:7", "s:0.0", "s:3.12"):
        assert discover.CURSOR.fullmatch(good), good


def test_the_database_is_readable_by_the_app_only():
    if os.name == "nt":
        return   # Windows has no such permissions
    db.init()
    for p in (db.path(), db.path() + "-wal"):
        if os.path.exists(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600, p


def test_imdb_reload_doesnt_hold_up_other_writes():
    """The ratings stream in for a while; hides and ratings mustn't wait for all of it."""
    db.init()
    db.imdb_replace(iter([("tt1", 8.0, 1000)]))
    wrote = []

    def streaming():
        for i in range(120_000):
            if i == 60_000:   # halfway through the download, someone hides a title from another thread
                def hide():
                    db.set_feedback(888001, "dismissed", "x")
                    wrote.append(time.time())
                    db.close()
                th = threading.Thread(target=hide)
                th.start()
                th.join(10)
                # still the old ratings while the new ones are loading
                assert db.imdb_get_many(["tt1"]) == {"tt1": (8.0, 1000)}
            yield f"tt{i + 100}", 5.0, 10
    db.imdb_replace(streaming())
    assert wrote, "a hide waited for the whole IMDb reload"
    assert db.imdb_count() == 120_000 and db.imdb_get_many(["tt1", "tt100"]) == {"tt100": (5.0, 10)}
    assert not db.conn().execute("SELECT name FROM sqlite_master WHERE name='imdb_ratings_new'").fetchone()
    db.delete_feedback(888001)


def test_tmdb_lookups_are_saved_in_groups(monkeypatch):
    commits = []
    real = db.commit
    monkeypatch.setattr(db, "commit", lambda: (commits.append(1), real())[1])

    class Lots:
        def details(self, k):
            return {**t.make_movie(k, "noir"), "id": k}
    s = m.Syncer(t.FakePlex, t.FakeTMDB, t.FakeSeerr, lambda: iter([]))
    got = s._ensure_details(Lots(), list(range(950001, 950101)), "test")
    assert len(got) >= 100 and len(db.tmdb_get_many(list(range(950001, 950101)))) == 100
    assert len(commits) <= 6, f"{len(commits)} commits for 100 lookups"


def test_lists_kept_out_of_more_picks_are_read_again_when_they_change():
    db.set_meta("radarr_ids", [])
    before = discover.excluded_keys("movie")
    assert 424299 not in before
    db.set_meta("radarr_ids", [424299])
    assert 424299 in discover.excluded_keys("movie"), "a title just sent to Radarr could still show up in More picks"
    db.set_meta("radarr_ids", [])


def test_clear_tmdb_cache_also_clears_people_and_collections():
    db.set_meta("person_123", {"name": "Someone", "_at": time.time()})
    db.set_meta("coll_456", {"name": "A Collection", "_at": time.time()})
    db.set_meta("personal_note", "kept")   # only TMDB copies go
    assert c.post("/api/maintenance/clear-cache").status_code == 200
    assert db.get_meta("person_123") is None and db.get_meta("coll_456") is None
    assert db.get_meta("personal_note") == "kept"
    db.set_meta("personal_note", None)


def test_for_you_never_waits_on_tmdb_for_the_watchlist(monkeypatch):
    config.save({"TMDB_API_KEY": "tmdbsecret123456"})
    db.set_watchlist(987650, "Waiting Film", True)

    def no_network(*a, **k):
        raise AssertionError("For You asked TMDB for watchlist details")
    monkeypatch.setattr(discover, "ensure_details", no_network)
    try:
        assert c.get("/api/home?media=movie").status_code == 200
    finally:
        db.set_watchlist(987650, "Waiting Film", False)
