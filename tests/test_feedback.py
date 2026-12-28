"""Feedback page: bug reports and ideas, emailed to the admin and listed in the admin tab."""

import io

import pytest

from gardenpal import emailer
from tests.conftest import signup
from tests.test_account import activity, outbox, set_email  # noqa: F401 (fixture)


def png_bytes():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (120, 160, 90)).save(buf, "PNG")
    buf.seek(0)
    return buf


def reports(db):
    return db.all("SELECT * FROM feedback_reports ORDER BY id")


def make_admin(app, db, name="boss"):
    c = app.test_client()
    signup(c, name)
    db.run("UPDATE users SET is_admin = 1 WHERE username = ?", (name,))
    return c


class TestFeedbackPage:
    def test_needs_login(self, client):
        resp = client.get("/feedback")
        assert resp.status_code == 302 and "/auth/login" in resp.headers["Location"]

    def test_form_prefills_kind_page_and_email(self, user_client, db):
        set_email(db, "gardener", "gardener@example.com")
        page = user_client.get("/feedback?kind=idea&from=/garden").data.decode()
        assert 'id="fb-kind-idea" checked' in page
        assert 'name="from" value="/garden"' in page
        assert 'value="gardener@example.com"' in page

    def test_from_must_be_a_local_path(self, user_client):
        for bad in ("https://evil.example.com/", "//evil.example.com/x", "javascript:alert(1)"):
            page = user_client.get("/feedback", query_string={"from": bad}).data.decode()
            assert 'name="from" value=""' in page, bad

    def test_bug_report_is_saved_emailed_and_logged(self, user_client, db, outbox):
        set_email(db, "gardener", "gardener@example.com")
        resp = user_client.post("/feedback", data={
            "kind": "bug", "message": "The Save button does nothing on the yard page.",
            "from": "/yard", "display_mode": "home-screen app", "viewport": "390x844",
            "contact_email": "", "screenshot": (png_bytes(), "shot.png"),
        }, headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)"},
            content_type="multipart/form-data")
        assert resp.status_code == 200
        assert 'id="feedback-sent"' in resp.data.decode()
        [r] = reports(db)
        assert r["kind"] == "bug" and r["username"] == "gardener" and r["user_id"] == user_client.user["id"]
        assert r["contact_email"] == "gardener@example.com"
        assert r["page"] == "/yard"
        assert r["device"].startswith("home-screen app · screen 390x844 · Mozilla/5.0 (iPhone")
        assert r["screenshot_path"] and r["emailed"] == 1
        [mail] = outbox
        assert mail["to"] == "owner@example.com"
        assert mail["subject"] == "GardenPal bug report from gardener"
        assert mail["reply_to"] == "gardener@example.com"
        for part in ("From: gardener <gardener@example.com>", "Page: /yard", "390x844",
                     "Screenshot: ", "The Save button does nothing"):
            assert part in mail["text"], part
        assert [a["item_name"] for a in activity(db, "feedback_sent")] == ["Something's broken"]

    def test_idea_without_email_or_screenshot(self, user_client, db, outbox):
        user_client.post("/feedback", data={"kind": "idea", "message": "Dark mode please"})
        [r] = reports(db)
        assert r["kind"] == "idea" and r["contact_email"] is None and r["screenshot_path"] is None
        assert outbox[0]["subject"] == "GardenPal idea from gardener"
        assert outbox[0]["reply_to"] is None
        assert "no email, so no reply possible" in outbox[0]["text"]

    def test_saved_even_when_email_is_off(self, user_client, db):
        resp = user_client.post("/feedback", data={"kind": "idea", "message": "More tips"})
        assert resp.status_code == 200
        [r] = reports(db)
        assert r["emailed"] == 0

    @pytest.mark.parametrize("data,problem", [
        ({"kind": "", "message": "x"}, "Choose whether"),
        ({"kind": "rant", "message": "x"}, "Choose whether"),
        ({"kind": "bug", "message": "   "}, "Tell us what happened"),
        ({"kind": "bug", "message": "x" * 4001}, "under 4,000 characters"),
        ({"kind": "bug", "message": "x", "contact_email": "not-an-email"}, "look like an email"),
    ])
    def test_validation(self, user_client, db, outbox, data, problem):
        resp = user_client.post("/feedback", data=data)
        assert resp.status_code == 400
        assert problem in resp.data.decode().replace("&#39;", "'")
        assert reports(db) == [] and outbox == []

    def test_keeps_what_was_typed_after_an_error(self, user_client):
        page = user_client.post("/feedback", data={"kind": "bug", "message": "Photos vanish",
                                                   "contact_email": "bad"}).data.decode()
        assert "Photos vanish</textarea>" in page

    def test_screenshot_must_be_an_image(self, user_client, db):
        resp = user_client.post("/feedback", data={
            "kind": "bug", "message": "x", "screenshot": (io.BytesIO(b"MZ..."), "virus.exe"),
        }, content_type="multipart/form-data")
        assert resp.status_code == 400 and reports(db) == []

    def test_rate_limited(self, user_client, db):
        for _ in range(10):
            assert user_client.post("/feedback", data={"kind": "idea", "message": "hi"}).status_code == 200
        resp = user_client.post("/feedback", data={"kind": "idea", "message": "hi"})
        assert resp.status_code == 429
        assert len(reports(db)) == 10


class TestEntryPoints:
    def test_header_has_feedback_link_with_current_page(self, user_client):
        page = user_client.get("/garden").data.decode()
        assert 'id="header-feedback"' in page and "/feedback?from=/garden" in page

    def test_settings_card(self, user_client):
        page = user_client.get("/tools").data.decode()
        assert 'id="feedback-bug-btn"' in page and 'id="feedback-idea-btn"' in page

    def test_error_page_links_to_a_report_with_the_error_attached(self, app, user_client, db, monkeypatch):
        def boom():
            raise RuntimeError("kaboom")
        monkeypatch.setitem(app.view_functions, "dashboard", boom)
        monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)
        resp = user_client.get("/")
        assert resp.status_code == 500
        page = resp.data.decode()
        error_id = db.one("SELECT id FROM app_error_log ORDER BY id DESC LIMIT 1")["id"]
        assert 'id="error-report-link"' in page
        assert f"error={error_id}" in page and "kind=bug" in page
        form = user_client.get(f"/feedback?kind=bug&error={error_id}&from=/").data.decode()
        assert 'id="fb-error-note"' in form
        user_client.post("/feedback", data={"kind": "bug", "message": "Home crashed", "error": str(error_id), "from": "/"})
        assert reports(db)[0]["error_id"] == error_id

    def test_not_found_page_has_report_link(self, user_client):
        page = user_client.get("/no-such-page").data.decode()
        assert 'id="error-report-link"' in page and "from=/no-such-page" in page


class TestAdminView:
    def test_admin_sees_reports(self, app, user_client, db):
        user_client.post("/feedback", data={"kind": "bug", "message": "Tips never load", "from": "/"})
        admin = make_admin(app, db)
        page = admin.get("/tools").data.decode()
        assert 'id="admin-feedback"' in page
        assert "Tips never load" in page and "gardener" in page and "Page: /" in page

    def test_other_users_cannot_see_reports(self, app, user_client, db):
        user_client.post("/feedback", data={"kind": "bug", "message": "Secret bug text"})
        other = app.test_client()
        signup(other, "neighbour")
        page = other.get("/tools").data.decode()
        assert "Secret bug text" not in page and 'id="admin-feedback"' not in page
        assert "Secret bug text" not in other.get("/feedback").data.decode()


class TestWhatsNew:
    def test_feedback_entry_shows_once_to_existing_users(self, user_client, db):
        assert "Tell us what&#39;s broken" not in user_client.get("/").data.decode()
        db.run("UPDATE users SET whats_new_seen = '2026-11-a' WHERE id = ?", (user_client.user["id"],))
        page = user_client.get("/").data.decode()
        assert "Tell us what&#39;s broken" in page and "Tap Feedback at the top of any page" in page
        assert "Tell us what&#39;s broken" not in user_client.get("/").data.decode()
