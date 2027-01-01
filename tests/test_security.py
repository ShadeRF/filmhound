"""Security behaviour: cross-site requests, headers, secret handling, sign-in, uploads."""
import io
import os
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, config, db, security  # noqa: E402
import app.main as m  # noqa: E402

db.init()
c = TestClient(m.app, base_url="http://tower:9999")


def test_headers():
    r = c.get("/api/health")
    assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"


APP = {"x-hound": "1"}   # what the app's own pages send


def test_cross_site_blocked():
    # a page on another site trying to wipe your hidden list
    for h in ({"sec-fetch-site": "cross-site"}, {"origin": "http://evil.example"}, {"sec-fetch-site": "same-site"},
              {"origin": "null"},                     # a sandboxed frame on any website
              {"origin": "null", **APP}, {"origin": "http://evil.example", **APP}):
        assert c.post("/api/maintenance/clear-feedback", headers=h).status_code == 403, h
    # a browser request without the app's header: a plain form or link on another page
    assert c.post("/api/maintenance/clear-feedback", headers={"sec-fetch-site": "same-origin"}).status_code == 403
    assert c.post("/api/maintenance/clear-feedback", headers={"cookie": "x=1"}).status_code == 403
    # the app itself, and scripts without browser headers, still work
    assert c.post("/api/maintenance/clear-feedback", headers={"sec-fetch-site": "same-origin", **APP}).status_code == 200
    assert c.post("/api/maintenance/clear-feedback", headers={"origin": "http://tower:9999", **APP}).status_code == 200
    assert c.post("/api/maintenance/clear-feedback").status_code == 200
    # reads from another website are refused too (when the browser says where they came from)
    assert c.get("/api/status", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert c.get("/api/status", headers={"sec-fetch-site": "same-origin"}).status_code == 200


def test_only_local_names_while_sign_in_is_off():
    """A website can point its own name at your server ("DNS rebinding") and then act as the app itself.
    With sign-in off, only names that can't come from the internet are answered."""
    for host in ("tower:9999", "192.168.1.5:9999", "[::1]:9999", "localhost:9999", "nas.local", "unraid.lan",
                 "box.home.arpa", "tower.tail1234.ts.net"):
        assert c.get("/api/status", headers={"host": host}).status_code == 200, host
    r = c.post("/api/auth", json={"enabled": True, "username": "evil", "password": "evilpassword"},
               headers={"host": "evil.example:9999", "origin": "http://evil.example:9999", **APP})
    assert r.status_code == 403 and not auth.enabled(), "a rebound website could set a password and lock you out"
    page = c.get("/", headers={"host": "films.example.com"})
    assert page.status_code == 403 and "Turn on sign-in" in page.text and "films.example.com" in page.text
    assert c.get("/api/health", headers={"host": "films.example.com"}).status_code == 200   # health checks still work
    config.save({"ALLOWED_HOSTS": "films.example.com, other.example"})
    try:
        assert c.get("/api/status", headers={"host": "films.example.com"}).status_code == 200
        assert c.get("/api/status", headers={"host": "evil.example"}).status_code == 403
    finally:
        config.save({"ALLOWED_HOSTS": ""})
    # with sign-in on, any name works: the session cookie never goes to another website's name
    config.save({"AUTH_USERNAME": "matt", "AUTH_PASSWORD_HASH": auth.hash_password("correct horse")})
    try:
        assert c.get("/login", headers={"host": "films.example.com"}).status_code == 200
    finally:
        config.save({"AUTH_USERNAME": "", "AUTH_PASSWORD_HASH": ""})


def test_content_security_policy():
    r = c.get("/")
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
    assert "frame-ancestors 'none'" in csp and "object-src 'none'" in csp
    assert "<script>" not in r.text and "<script>" not in auth.LOGIN_PAGE, "an inline script would be blocked"
    assert c.get("/static/login.js").status_code == 200


def test_saved_secret_never_sent_to_new_address():
    config.save({"PLEX_URL": "http://192.168.1.20:32400", "PLEX_TOKEN": "realtoken123456"})
    masked = config.public()["PLEX_TOKEN"]
    # attacker points Plex at their own server but leaves the token masked
    r = c.post("/api/settings/test/plex", json={"PLEX_URL": "http://evil.example:32400", "PLEX_TOKEN": masked})
    assert r.status_code == 400 and "enter the" in r.json()["detail"].lower()
    r = c.put("/api/settings", json={"PLEX_URL": "http://evil.example:32400"})
    assert r.status_code == 400 and config.PLEX_URL == "http://192.168.1.20:32400"
    # changing the address *with* a new token is fine
    r = c.put("/api/settings", json={"PLEX_URL": "http://192.168.1.50:32400", "PLEX_TOKEN": "newtoken654321"})
    assert r.status_code == 200 and config.PLEX_URL == "http://192.168.1.50:32400"
    # same host, different path: still allowed without re-entering
    r = c.put("/api/settings", json={"PLEX_URL": "http://192.168.1.50:32400/"})
    assert r.status_code == 200
    # addresses written so they look like the saved host but lead somewhere else
    for trick in (r"http://evil.example\@192.168.1.50:32400", "http://192.168.1.50:32400@evil.example",
                  "http://evil.example#@192.168.1.50:32400", "http://evil.example\t@192.168.1.50:32400"):
        r = c.post("/api/settings/test/plex", json={"PLEX_URL": trick, "PLEX_TOKEN": masked})
        assert r.status_code == 400, trick
        assert c.put("/api/settings", json={"PLEX_URL": trick}).status_code == 400, trick
    assert config.PLEX_URL.rstrip("/") == "http://192.168.1.50:32400"
    assert security._host("http://[::1]:32400/web") == ("::1", 32400) and security._host("tower:32400") == ("tower", 32400)
    # the same server over plain HTTP instead of HTTPS: the key would cross the network unencrypted
    config.save({"PLEX_URL": "https://192.168.1.50:32400", "PLEX_TOKEN": "realtoken123456"})
    assert c.put("/api/settings", json={"PLEX_URL": "http://192.168.1.50:32400"}).status_code == 400
    assert c.put("/api/settings", json={"PLEX_URL": "https://192.168.1.50:32400/"}).status_code == 200
    assert security._changed("http://a:1", "https://a:1") is False   # moving to HTTPS is always fine


def test_a_key_set_without_an_address_isnt_sent_to_a_new_one():
    # a key from an environment variable, with no address saved yet
    assert security.secret_host_guard({"PLEX_URL": "http://evil.example:32400"}, {"PLEX_URL": "", "PLEX_TOKEN": "fromenv123456"},
                                      [("PLEX_URL", "PLEX_TOKEN")]) == ("PLEX_URL", "PLEX_TOKEN")
    assert security.secret_host_guard({"PLEX_URL": "http://tower:32400", "PLEX_TOKEN": "typedagain1234"},
                                      {"PLEX_URL": "", "PLEX_TOKEN": "fromenv123456"}, [("PLEX_URL", "PLEX_TOKEN")]) is None
    assert security.secret_host_guard({"PLEX_URL": "http://tower:32400"}, {"PLEX_URL": "", "PLEX_TOKEN": ""},
                                      [("PLEX_URL", "PLEX_TOKEN")]) is None   # first setup: nothing to protect yet


def test_keys_are_dropped_when_a_server_redirects_elsewhere():
    import requests
    s = security.KeySession()
    s.headers.update({"X-Plex-Token": "secret", "X-Api-Key": "secret2"})

    def follow(src, dst):
        prep = requests.Request("GET", dst, headers=dict(s.headers)).prepare()
        resp = requests.Response()
        resp.request = requests.Request("GET", src).prepare()
        s.rebuild_auth(prep, resp)
        return prep.headers
    away = follow("http://tower:32400/library", "http://evil.example/steal")
    assert "X-Plex-Token" not in away and "X-Api-Key" not in away
    assert follow("http://tower:32400/a", "http://tower:32400/b")["X-Plex-Token"] == "secret"   # same server: kept


def test_error_messages_hide_keys():
    config.save({"PLEX_TOKEN": "supersecrettoken99"})

    @m.app.get("/api/_boom")
    def boom():
        raise m.HTTPException(502, "GET http://x/3/movie?api_key=abc123 failed for supersecrettoken99")
    detail = c.get("/api/_boom").json()["detail"]
    assert "abc123" not in detail and "supersecrettoken99" not in detail and "failed" in detail

    # a service failing where a route didn't expect it is a readable 502, not a bare server error
    import requests

    @m.app.get("/api/_down")
    def down(kind: str):
        if kind == "api":
            raise m.APIError("The service rejected the API key")
        raise requests.exceptions.ConnectionError("GET http://x/?api_key=abc123 refused for supersecrettoken99")
    r = c.get("/api/_down?kind=api")
    assert r.status_code == 502 and "rejected the API key" in r.json()["detail"]
    r = c.get("/api/_down?kind=net")
    assert r.status_code == 502 and "abc123" not in r.text and "supersecrettoken99" not in r.text


def test_broken_session_cookie_is_a_sign_in_not_a_crash():
    import base64
    config.save({"AUTH_USERNAME": "matt", "AUTH_PASSWORD_HASH": auth.hash_password("correct horse")})
    try:
        for raw in ("a|1|é", "a|notanumber|" + "0" * 64, "nonsense"):
            token = base64.urlsafe_b64encode(raw.encode()).decode()
            assert auth.valid(token) is False
            assert c.get("/api/status", headers={"cookie": f"{auth.COOKIE}={token}"}).status_code == 401
    finally:
        config.save({"AUTH_USERNAME": "", "AUTH_PASSWORD_HASH": ""})
        c.cookies.clear()


def test_redaction():
    config.save({"PLEX_TOKEN": "supersecrettoken99"})
    s = security.redact("GET http://x/library?X-Plex-Token=supersecrettoken99&api_key=abc123 failed: supersecrettoken99")
    assert "supersecrettoken99" not in s and "abc123" not in s
    s = security.redact('"GET /callback?code=AQBsecretcode&state=xyz HTTP/1.1" 302')   # a sign-in code in the access log
    assert "AQBsecretcode" not in s and "country_code=US" in security.redact("country_code=US")


def test_changing_or_turning_off_sign_in_needs_the_current_password():
    config.save({"AUTH_USERNAME": "matt", "AUTH_PASSWORD_HASH": auth.hash_password("correct horse")})
    try:
        token = auth.make_token("matt")
        signed_in = {"cookie": f"{auth.COOKIE}={token}", **APP}
        for body in ({"enabled": False}, {"enabled": True, "username": "evil", "password": "evilpassword"},
                     {"enabled": False, "current_password": "wrong one"}):
            assert c.post("/api/auth", json=body, headers=signed_in).status_code == 403, body
        assert auth.enabled() and config.AUTH_USERNAME == "matt"
        assert c.post("/api/auth", json={"enabled": False, "current_password": "correct horse"}, headers=signed_in).status_code == 200
        assert not auth.enabled()
        # turning it on for the first time needs no current password
        assert c.post("/api/auth", json={"enabled": True, "username": "matt", "password": "correct horse"}).status_code == 200
    finally:
        config.save({"AUTH_USERNAME": "", "AUTH_PASSWORD_HASH": ""})
        c.cookies.clear()


def test_signing_out_ends_that_session_only():
    config.save({"AUTH_USERNAME": "matt", "AUTH_PASSWORD_HASH": auth.hash_password("correct horse")})
    try:
        phone, laptop = auth.make_token("matt"), auth.make_token("matt")
        assert c.post("/api/logout", headers={"cookie": f"{auth.COOKIE}={phone}", **APP}).status_code == 200
        assert not auth.valid(phone), "a copy of a signed-out cookie still works"
        assert auth.valid(laptop), "signing out on one device signed out the others"
        auth._out = None   # as after a restart: read back from the database
        assert not auth.valid(phone) and auth.valid(laptop)
    finally:
        config.save({"AUTH_USERNAME": "", "AUTH_PASSWORD_HASH": ""})
        c.cookies.clear()


def test_many_wrong_passwords_slow_everyone_down_without_locking_you_out(monkeypatch):
    """From the LAN or behind a proxy, a visitor can claim a new address for every guess. Past the overall limit,
    password checks take turns after a pause, but the right password still gets in."""
    import asyncio
    security._fails.clear()
    config.save({"AUTH_USERNAME": "matt", "AUTH_PASSWORD_HASH": auth.hash_password("correct horse")})
    try:
        for i in range(security.MAX_FAILS_TOTAL):
            assert security.login_attempt(f"10.9.{i // 250}.{i % 250}")
        assert security.over_total() and security.login_attempt("10.200.0.1"), "a new address was locked out"
        slept = []
        real_sleep = asyncio.sleep

        async def fake_sleep(sec):
            slept.append(sec)
            await real_sleep(0)
        monkeypatch.setattr(security.asyncio, "sleep", fake_sleep)
        assert asyncio.run(security.check_login("correct horse")) is True
        assert security.SLOW_DELAY in slept, "checks weren't slowed down"
        security._fails.clear()
        slept.clear()
        assert asyncio.run(security.check_login("nope")) is False and not slept   # normally: no pause
    finally:
        security._fails.clear()
        config.save({"AUTH_USERNAME": "", "AUTH_PASSWORD_HASH": ""})


def test_current_password_cant_be_guessed_from_a_signed_in_browser():
    security._fails.clear()
    config.save({"AUTH_USERNAME": "matt", "AUTH_PASSWORD_HASH": auth.hash_password("correct horse")})
    try:
        signed_in = {"cookie": f"{auth.COOKIE}={auth.make_token('matt')}", **APP}
        for _ in range(security.MAX_FAILS):
            assert c.post("/api/auth", json={"enabled": False, "current_password": "guess"}, headers=signed_in).status_code == 403
        r = c.post("/api/auth", json={"enabled": False, "current_password": "correct horse"}, headers=signed_in)
        assert r.status_code == 429 and auth.enabled()
        # claiming a new address for every guess doesn't help: past the account's own limit, checks are slowed,
        # but never refused, so whoever is guessing can't stop you changing the password
        security._fails.clear()
        for i in range(security.MAX_FAILS):
            assert security.change_attempt(f"10.7.0.{i}") == (True, False)
        assert security.change_attempt("10.7.1.1") == (True, True)
        security.change_ok("10.7.1.1")
        assert security.change_attempt("10.7.1.2") == (True, False), "a right password should clear the account's limit"
        # no claimed address can land in the shared counters
        security._fails.clear()
        for fake in ("*change*", "*all*", "('changing sign-in',)", "changing sign-in", "everyone"):
            for _ in range(security.MAX_FAILS):
                security.login_failed(fake)
        assert security.change_attempt("10.7.2.1") == (True, False)
    finally:
        security._fails.clear()
        config.save({"AUTH_USERNAME": "", "AUTH_PASSWORD_HASH": ""})
        c.cookies.clear()


def test_slow_lane_has_a_limit_and_memory_is_bounded():
    import asyncio
    security._fails.clear()
    config.save({"AUTH_USERNAME": "matt", "AUTH_PASSWORD_HASH": auth.hash_password("correct horse")})
    try:
        for i in range(security.MAX_FAILS_TOTAL):
            security.login_attempt(f"10.8.0.{i}")
        security._waiting = security.MAX_WAITING   # the queue is full
        try:
            asyncio.run(security.check_login("correct horse"))
            raise AssertionError("joined a full queue")
        except m.HTTPException as e:
            assert e.status_code == 429 and "minute" in e.detail
            # turned away at the door: that doesn't count as a wrong password
            before = len(security._fails.get("testclient", []))
            r = c.post("/api/login", json={"username": "matt", "password": "correct horse"})
            assert r.status_code == 429 and "minute" in r.json()["detail"]
            assert len(security._fails.get("testclient", [])) == before
        finally:
            security._waiting = 0
        for _ in range(security.KEEP * 3):
            security.login_failed("10.8.9.9")
        assert len(security._fails["10.8.9.9"]) <= security.KEEP and len(security._fails[security._ALL]) <= security.KEEP
    finally:
        security._fails.clear()
        config.save({"AUTH_USERNAME": "", "AUTH_PASSWORD_HASH": ""})


def test_login_throttle_and_password_change_signs_out():
    security._fails.clear()
    config.save({"AUTH_USERNAME": "matt", "AUTH_PASSWORD_HASH": auth.hash_password("correct horse")})
    try:
        for _ in range(security.MAX_FAILS):
            assert c.post("/api/login", json={"username": "matt", "password": "nope"}).status_code == 401
        r = c.post("/api/login", json={"username": "matt", "password": "correct horse"})
        assert r.status_code == 429 and "15 minutes" in r.json()["detail"]
        security.login_ok("testclient")
        r = c.post("/api/login", json={"username": "matt", "password": "correct horse"})
        assert r.status_code == 200
        token = r.cookies.get(auth.COOKIE)
        assert auth.valid(token)
        config.save({"AUTH_PASSWORD_HASH": auth.hash_password("new password!")})
        assert not auth.valid(token), "old sessions survive a password change"
        assert c.get("/api/status", cookies={auth.COOKIE: token}).status_code == 401
    finally:
        config.save({"AUTH_USERNAME": "", "AUTH_PASSWORD_HASH": ""})
        c.cookies.clear()


def test_zip_bomb_refused():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("big.csv", b"0" * (5 * 1024 * 1024))
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as z:
        try:
            security.zip_read(z, "big.csv", [1024 * 1024])
            raise AssertionError("read past the budget")
        except ValueError:
            pass
        assert len(security.zip_read(z, "big.csv", [10 * 1024 * 1024])) == 5 * 1024 * 1024


def test_upload_size_limit_without_a_declared_length():
    import asyncio

    class Body:
        def __init__(self, chunks, headers=None):
            self.chunks, self.headers, self.read = chunks, headers or {}, 0

        async def stream(self):
            for ch in self.chunks:
                self.read += len(ch)
                yield ch
    assert asyncio.run(security.read_upload(Body([b"ab", b"cd"]), 10)) == b"abcd"
    for body in (Body([b"x" * 6] * 50), Body([], {"content-length": "999"})):
        try:
            asyncio.run(security.read_upload(body, 10))
            raise AssertionError("an oversized upload was accepted")
        except m.HTTPException as e:
            assert e.status_code == 413
        assert body.read <= 12, "kept reading after the limit was passed"


def test_login_failures_are_forgotten():
    security._fails.clear()
    old = security.time.time() - security.WINDOW - 5
    security._fails.update({f"10.0.{i // 250}.{i % 250}": [old] for i in range(1500)})
    security.login_failed("192.0.2.1")
    assert set(security._fails) == {"192.0.2.1", security._ALL} and not security.login_blocked("192.0.2.1")
    security._fails.clear()


def test_tls_settings(monkeypatch, tmp_path):
    from app import serve
    monkeypatch.delenv("TLS_CERT", raising=False)
    monkeypatch.delenv("TLS_KEY", raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt")   # the standard CA-bundle variable must not switch HTTPS on
    assert serve.tls() == {}
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    cert.write_text("x"), key.write_text("y")
    monkeypatch.setenv("TLS_CERT", str(cert))
    monkeypatch.setenv("TLS_KEY", str(key))
    assert serve.tls() == {"ssl_certfile": str(cert), "ssl_keyfile": str(key)}
    monkeypatch.setenv("TLS_KEY", str(tmp_path / "missing.pem"))
    try:
        serve.tls()
        raise AssertionError("started HTTPS with a missing key")
    except SystemExit as e:
        assert "missing" in str(e)


def test_unwritable_data_folder_gives_a_clear_message(monkeypatch, tmp_path):
    from app import serve
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    serve.check_data_dir()
    assert (tmp_path / "data").is_dir() and not list((tmp_path / "data").iterdir())
    (tmp_path / "afile").write_text("x")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "afile" / "data"))   # can't be created on any system
    try:
        serve.check_data_dir()
        raise AssertionError("started with a data folder it can't write to")
    except SystemExit as e:
        assert "Can't write to the data folder" in str(e) and "PUID" in str(e)
