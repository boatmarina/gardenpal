import pytest

from tests.conftest import signup


class TestAuth:
    def test_signup_logs_in_and_redirects_home(self, client, db):
        resp = signup(client, "newuser")
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/")
        assert db.one("SELECT username FROM users WHERE username = 'newuser'")
        assert client.get("/").status_code == 200

    def test_signup_rejects_short_password(self, client, db):
        resp = client.post("/auth/signup", data={"username": "abc", "password": "short", "confirm_password": "short"})
        assert resp.status_code == 200
        assert b"at least 8 characters" in resp.data
        assert db.one("SELECT 1 AS x FROM users") is None

    def test_signup_rejects_duplicate_username_case_insensitive(self, client):
        signup(client, "Rosie")
        client.post("/auth/logout")
        resp = signup(client, "rosie")
        assert b"already taken" in resp.data

    def test_login_and_logout(self, client):
        signup(client, "pat")
        client.post("/auth/logout")
        assert client.get("/").status_code == 302

        bad = client.post("/auth/login", data={"username": "pat", "password": "wrongpass1"})
        assert b"Invalid username or password" in bad.data

        ok = client.post("/auth/login", data={"username": "PAT", "password": "password123"})
        assert ok.status_code == 302
        assert client.get("/").status_code == 200

    def test_session_is_persistent(self, client):
        resp = signup(client, "stay")
        cookie = resp.headers.get("Set-Cookie", "")
        assert "Expires=" in cookie, "session cookie should persist across app restarts"

    def test_protected_pages_redirect_when_logged_out(self, client):
        for path in ("/", "/garden", "/ideas", "/yard", "/tools", "/garden/new"):
            resp = client.get(path)
            assert resp.status_code == 302, path
            assert "/auth/login" in resp.headers["Location"], path


def test_startup_creates_no_accounts(app, db):
    """Schema setup must never seed users — a hardcoded admin in a public repo is a backdoor."""
    from gardenpal.web import init_db

    with app.app_context():
        init_db()
    assert db.all("SELECT username FROM users") == []


MAIN_PAGES = [
    "/", "/garden", "/garden/new", "/ideas", "/ideas/new", "/yard", "/yard/zones/new",
    "/yard/plants/new", "/tools", "/export/diary",
    "/export/library.csv", "/export/yard.csv", "/export/garden.csv",
]


@pytest.mark.parametrize("path", MAIN_PAGES)
def test_main_pages_render_for_new_user(user_client, path):
    resp = user_client.get(path)
    assert resp.status_code == 200, f"{path} -> {resp.status_code}\n{resp.data[:800]!r}"


def test_unknown_page_shows_404(user_client):
    resp = user_client.get("/does-not-exist")
    assert resp.status_code == 404


@pytest.mark.parametrize("path", ["/sw.js", "/static/styles.css"])
def test_first_request_after_deploy_can_be_a_static_file(app, user_client, db, path):
    """Regression: right after a deploy adds a users column, a signed-in phone's first request is often
    /sw.js or a static file. Those skip the schema setup, but loading the signed-in user still read the
    new column, so the request failed with 'column does not exist'."""
    db.run("ALTER TABLE users DROP COLUMN location_confirmed")
    app.config["_DB_READY"] = False
    try:
        assert user_client.get(path).status_code == 200
        assert user_client.get("/").status_code == 200  # the first page load adds the column
        assert db.one("SELECT location_confirmed FROM users WHERE id = ?", (user_client.user["id"],)) is not None
    finally:
        db.run("ALTER TABLE users ADD COLUMN IF NOT EXISTS location_confirmed INTEGER NOT NULL DEFAULT 0")
        app.config["_DB_READY"] = True


def test_urllib_is_blocked_in_tests_too():
    """The weather code uses urllib, not requests; in CI it reached the real internet and
    kept browser-test requests open for seconds after each test."""
    import urllib.error
    import urllib.request
    with pytest.raises(urllib.error.URLError, match="network disabled in tests"):
        urllib.request.urlopen("https://geocoding-api.open-meteo.com/v1/search?name=Leeds", timeout=8)
