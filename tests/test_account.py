"""Password reset by email, the email setting, the privacy page and the home-screen location check."""

import hashlib
import re
from datetime import datetime, timedelta

import pytest

from gardenpal import emailer
from tests.conftest import signup
from tests.test_ai_actions import fake_ai  # noqa: F401 (fixture)
from tests.test_garden import AJAX, make_entry


@pytest.fixture
def outbox(monkeypatch):
    """Turn email on and capture what would be sent instead of contacting a mail server."""
    sent = []

    def fake_send(sender, to, subject, text, reply_to=None):
        sent.append({"from": sender, "to": to, "subject": subject, "text": text, "reply_to": reply_to})
        return True

    monkeypatch.setenv("SMTP_USER", "gardenpal.app@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "app-password")
    monkeypatch.setenv("ADMIN_EMAIL", "owner@example.com")
    monkeypatch.setattr(emailer, "_send", fake_send)
    return sent


def set_email(db, username, email):
    db.run("UPDATE users SET email = ? WHERE username = ?", (email, username))


def reset_link(message):
    return re.search(r"https?://\S+/auth/reset/(\S+)", message["text"]).group(0)


def path_of(link):
    return link[link.index("/auth/reset/"):]


def can_log_in(app, username, password):
    c = app.test_client()
    resp = c.post("/auth/login", data={"username": username, "password": password})
    return resp.status_code == 302 and resp.headers["Location"].endswith("/")


def activity(db, action):
    return db.all("SELECT * FROM activity_log WHERE action = ? ORDER BY id", (action,))


class TestForgotPassword:
    def test_login_page_links_to_it(self, client):
        assert b'href="/auth/forgot"' in client.get("/auth/login").data

    def test_email_link_resets_the_password(self, app, client, db, outbox):
        signup(app.test_client(), "gardener")
        set_email(db, "gardener", "gardener@example.com")
        resp = client.post("/auth/forgot", data={"who": "gardener"})
        assert resp.status_code == 200 and b'id="forgot-sent"' in resp.data
        assert len(outbox) == 1
        msg = outbox[0]
        assert msg["to"] == "gardener@example.com" and msg["subject"] == "Reset your GardenPal password"
        link = reset_link(msg)
        token = link.rsplit("/", 1)[1]
        stored = db.one("SELECT token_hash FROM password_resets")
        assert stored["token_hash"] == hashlib.sha256(token.encode()).hexdigest()  # never the token itself

        page = client.get(path_of(link))
        assert page.status_code == 200 and b"gardener" in page.data
        done = client.post(path_of(link), data={"password": "new-password-9", "confirm_password": "new-password-9"})
        assert done.status_code == 302 and done.headers["Location"].endswith("/auth/login")
        assert can_log_in(app, "gardener", "new-password-9")
        assert not can_log_in(app, "gardener", "password123")
        assert [a["item_name"] for a in activity(db, "password_reset_done")] == ["gardener"]

    def test_a_link_works_only_once(self, app, client, db, outbox):
        signup(app.test_client(), "gardener")
        set_email(db, "gardener", "gardener@example.com")
        client.post("/auth/forgot", data={"who": "gardener"})
        link = path_of(reset_link(outbox[0]))
        client.post(link, data={"password": "new-password-9", "confirm_password": "new-password-9"})
        again = client.post(link, data={"password": "another-pass-1", "confirm_password": "another-pass-1"})
        assert again.status_code == 400 and b'id="reset-invalid"' in again.data
        assert can_log_in(app, "gardener", "new-password-9")

    def test_an_expired_link_is_refused(self, app, client, db, outbox):
        signup(app.test_client(), "gardener")
        set_email(db, "gardener", "gardener@example.com")
        client.post("/auth/forgot", data={"who": "gardener"})
        past = (datetime.utcnow() - timedelta(minutes=1)).isoformat(timespec="seconds")
        db.run("UPDATE password_resets SET expires_at = ?", (past,))
        resp = client.get(path_of(reset_link(outbox[0])))
        assert resp.status_code == 400 and b'id="reset-invalid"' in resp.data

    def test_a_made_up_link_is_refused(self, client):
        assert client.get("/auth/reset/not-a-real-token").status_code == 400

    def test_can_be_found_by_email_address(self, app, client, db, outbox):
        signup(app.test_client(), "gardener")
        set_email(db, "gardener", "gardener@example.com")
        client.post("/auth/forgot", data={"who": "Gardener@Example.com"})
        assert [m["to"] for m in outbox] == ["gardener@example.com"]

    @pytest.mark.parametrize("password,confirm,error", [
        ("short", "short", b"at least 8 characters"),
        ("new-password-9", "different-pass-9", b"do not match"),
    ])
    def test_new_password_is_validated(self, app, client, db, outbox, password, confirm, error):
        signup(app.test_client(), "gardener")
        set_email(db, "gardener", "gardener@example.com")
        client.post("/auth/forgot", data={"who": "gardener"})
        link = path_of(reset_link(outbox[0]))
        resp = client.post(link, data={"password": password, "confirm_password": confirm})
        assert resp.status_code == 200 and error in resp.data
        assert can_log_in(app, "gardener", "password123")
        assert client.get(link).status_code == 200  # still usable

    def test_unknown_account_gets_the_same_answer_and_nothing_happens(self, client, db, outbox):
        resp = client.post("/auth/forgot", data={"who": "nobody"})
        assert resp.status_code == 200 and b'id="forgot-sent"' in resp.data
        assert outbox == [] and db.all("SELECT * FROM password_resets") == []

    def test_account_without_email_goes_to_the_admin(self, app, client, db, outbox):
        signup(app.test_client(), "gardener")
        resp = client.post("/auth/forgot", data={"who": "gardener"})
        assert b'id="forgot-sent"' in resp.data
        assert outbox == []
        assert [a["item_name"] for a in activity(db, "password_reset_request")] == ["no email on account"]

    def test_without_email_settings_the_request_goes_to_the_admin(self, app, client, db):
        signup(app.test_client(), "gardener")
        set_email(db, "gardener", "gardener@example.com")
        client.post("/auth/forgot", data={"who": "gardener"})
        assert db.all("SELECT * FROM password_resets") == []
        assert [a["item_name"] for a in activity(db, "password_reset_request")] == \
            ["email not set up (SMTP_USER and SMTP_PASSWORD aren't set on this deployment)"]

    def test_a_failed_send_records_why_for_the_admin(self, app, client, db, monkeypatch):
        monkeypatch.setenv("SMTP_USER", "gardenpal.app@example.com")
        monkeypatch.setenv("SMTP_PASSWORD", "wrong")

        class RefusingSMTP:
            def __init__(self, *a, **kw): pass
            def __enter__(self): return self
            def __exit__(self, *exc): return False
            def starttls(self, context=None): pass
            def login(self, user, password):
                raise emailer.smtplib.SMTPAuthenticationError(535, b"Username and Password not accepted")

        monkeypatch.setattr(emailer.smtplib, "SMTP", RefusingSMTP)
        signup(app.test_client(), "gardener")
        set_email(db, "gardener", "gardener@example.com")
        client.post("/auth/forgot", data={"who": "gardener"})
        reason = activity(db, "password_reset_request")[0]["item_name"]
        assert reason.startswith("send failed: the mail server refused the login") and "not accepted" in reason
        db.run("UPDATE users SET is_admin = 1 WHERE username = 'gardener'")
        admin = app.test_client()
        admin.post("/auth/login", data={"username": "gardener", "password": "password123"})
        assert "Why: send failed: the mail server refused the login" in admin.get("/tools").data.decode()

    def test_at_most_three_links_an_hour(self, app, client, db, outbox):
        signup(app.test_client(), "gardener")
        set_email(db, "gardener", "gardener@example.com")
        for _ in range(5):
            client.post("/auth/forgot", data={"who": "gardener"})
        assert len(outbox) == 3
        assert len(db.all("SELECT * FROM activity_log WHERE action LIKE 'password_reset_%'")) == 3

    def test_empty_form(self, client):
        assert b"Enter your username or email" in client.post("/auth/forgot", data={"who": " "}).data

    def test_a_link_only_changes_its_own_account(self, app, client, db, outbox):
        signup(app.test_client(), "gardener")
        signup(app.test_client(), "neighbour")
        set_email(db, "gardener", "gardener@example.com")
        client.post("/auth/forgot", data={"who": "gardener"})
        link = path_of(reset_link(outbox[0]))
        client.post(link, data={"password": "new-password-9", "confirm_password": "new-password-9",
                                "username": "neighbour"})
        assert can_log_in(app, "neighbour", "password123")
        assert can_log_in(app, "gardener", "new-password-9")


class TestEmailSetting:
    def test_signup_can_include_an_email(self, client, db):
        client.post("/auth/signup", data={"username": "newbie", "password": "password123",
                                          "confirm_password": "password123", "email": "New@Example.com"})
        assert db.one("SELECT email FROM users WHERE username = 'newbie'")["email"] == "new@example.com"

    def test_signup_without_email_still_works(self, client, db):
        client.post("/auth/signup", data={"username": "newbie", "password": "password123",
                                          "confirm_password": "password123"})
        assert db.one("SELECT email FROM users WHERE username = 'newbie'")["email"] is None

    def test_signup_rejects_a_bad_email(self, client, db):
        resp = client.post("/auth/signup", data={"username": "newbie", "password": "password123",
                                                 "confirm_password": "password123", "email": "not-an-email"})
        assert b"look like an email" in resp.data
        assert db.all("SELECT * FROM users WHERE username = 'newbie'") == []

    def test_save_change_and_clear(self, user_client, db):
        me = user_client.user["id"]
        user_client.post("/settings/email", data={"email": "me@example.com"})
        assert db.one("SELECT email FROM users WHERE id = ?", (me,))["email"] == "me@example.com"
        assert b'value="me@example.com"' in user_client.get("/tools").data
        user_client.post("/settings/email", data={"email": ""})
        assert db.one("SELECT email FROM users WHERE id = ?", (me,))["email"] is None

    def test_rejects_a_bad_email(self, user_client, db):
        resp = user_client.post("/settings/email", data={"email": "me@nowhere"}, follow_redirects=True)
        assert b"look like an email" in resp.data
        assert db.one("SELECT email FROM users WHERE id = ?", (user_client.user["id"],))["email"] is None

    def test_cannot_take_another_accounts_email(self, app, user_client, db):
        signup(app.test_client(), "neighbour")
        set_email(db, "neighbour", "shared@example.com")
        resp = user_client.post("/settings/email", data={"email": "Shared@example.com"}, follow_redirects=True)
        assert b"already used by another account" in resp.data
        assert db.one("SELECT email FROM users WHERE id = ?", (user_client.user["id"],))["email"] is None

    def test_only_changes_your_own_account(self, app, user_client, db):
        signup(app.test_client(), "neighbour")
        user_client.post("/settings/email", data={"email": "me@example.com"})
        assert db.one("SELECT email FROM users WHERE username = 'neighbour'")["email"] is None

    def test_needs_login(self, client):
        assert client.post("/settings/email", data={"email": "x@example.com"}).status_code == 302


class TestPrivacyPage:
    def test_open_to_everyone(self, client, user_client):
        for c in (client, user_client):
            page = c.get("/privacy")
            assert page.status_code == 200 and b"Services that receive your data" in page.data

    def test_linked_from_settings_signup_and_login(self, client, user_client):
        assert b'href="/privacy"' in user_client.get("/tools").data
        page = client.get("/auth/signup").data.decode()
        assert 'href="/privacy?from=signup"' in page and 'id="signup-footer"' in page
        assert "By creating an account" not in page
        assert b'href="/privacy"' in client.get("/auth/login").data

    @pytest.mark.parametrize("path,href,label", [
        ("/privacy", "/auth/login", "Log in"),
        ("/privacy?from=signup", "/auth/signup", "Sign up"),
    ])
    def test_back_arrow_signed_out(self, client, path, href, label):
        page = client.get(path).data.decode()
        assert re.search(rf'<a href="{href}" class="back-btn" id="privacy-back">\s*<svg.*?</svg>\s*{label}', page, re.S)

    def test_back_arrow_signed_in_goes_to_settings(self, user_client):
        page = user_client.get("/privacy").data.decode()
        assert re.search(r'<a href="/tools" class="back-btn" id="privacy-back">\s*<svg.*?</svg>\s*Settings', page, re.S)

    def test_signed_in_delete_request_is_saved_and_emailed(self, user_client, db, outbox):
        resp = user_client.post("/privacy", data={"kind": "delete", "message": "", "contact_email": "me@example.com"})
        assert resp.status_code == 200 and b'id="privacy-sent"' in resp.data
        row = db.one("SELECT * FROM privacy_requests")
        assert (row["user_id"], row["username"], row["kind"], row["emailed"]) == \
            (user_client.user["id"], "gardener", "delete", 1)
        assert len(outbox) == 1
        assert outbox[0]["to"] == "owner@example.com" and outbox[0]["reply_to"] == "me@example.com"
        assert "Delete my account and data" in outbox[0]["subject"] and "gardener" in outbox[0]["text"]
        assert [a["item_name"] for a in activity(db, "privacy_request")] == ["Delete my account and data"]

    def test_signed_in_uses_the_account_email_by_default(self, user_client, db, outbox):
        set_email(db, "gardener", "gardener@example.com")
        user_client.post("/privacy", data={"kind": "export", "message": ""})
        assert db.one("SELECT contact_email FROM privacy_requests")["contact_email"] == "gardener@example.com"

    def test_anonymous_question_needs_an_email(self, client, db, outbox):
        resp = client.post("/privacy", data={"kind": "question", "message": "Do you sell data?"})
        assert resp.status_code == 400 and b"Add an email address" in resp.data
        resp = client.post("/privacy", data={"kind": "question", "message": "Do you sell data?",
                                             "contact_email": "curious@example.com"})
        assert resp.status_code == 200
        row = db.one("SELECT * FROM privacy_requests")
        assert row["user_id"] is None and row["contact_email"] == "curious@example.com"

    def test_saved_without_email_settings(self, user_client, db):
        user_client.post("/privacy", data={"kind": "delete"})
        assert db.one("SELECT emailed FROM privacy_requests")["emailed"] == 0

    @pytest.mark.parametrize("data,error", [
        ({"kind": "question", "message": ""}, b"Write your question"),
        ({"kind": "sell-it", "message": "x"}, b"Choose what you"),
        ({"kind": "question", "message": "x" * 4001}, b"under 4,000"),
        ({"kind": "question", "message": "hi", "contact_email": "bad"}, b"look like an email"),
    ])
    def test_validation(self, user_client, db, data, error):
        resp = user_client.post("/privacy", data=data)
        assert resp.status_code == 400 and error in resp.data
        assert db.all("SELECT * FROM privacy_requests") == []

    def test_rate_limited(self, client, db):
        for _ in range(5):
            client.post("/privacy", data={"kind": "question", "message": "hi", "contact_email": "a@example.com"})
        resp = client.post("/privacy", data={"kind": "question", "message": "hi", "contact_email": "a@example.com"})
        assert resp.status_code == 429
        assert len(db.all("SELECT * FROM privacy_requests")) == 5

    def test_requests_are_not_shown_in_the_app(self, app, user_client, db):
        other = app.test_client()
        signup(other, "neighbour")
        other.post("/privacy", data={"kind": "delete", "message": "Please remove everything"})
        assert b"Please remove everything" not in other.get("/tools").data
        assert b"Please remove everything" not in user_client.get("/tools").data
        # The admin gets these by email, so the admin tab no longer lists them; they are still stored.
        db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (user_client.user["id"],))
        page = user_client.get("/tools").data.decode()
        assert 'id="admin-privacy-requests"' not in page and "Please remove everything" not in page
        assert db.one("SELECT message FROM privacy_requests")["message"] == "Please remove everything"


class TestLocationCheck:
    def test_card_asks_where_when_no_location(self, user_client):
        page = user_client.get("/").data.decode()
        assert 'id="loc-card"' in page and "Where do you garden?" in page

    def test_card_asks_to_confirm_a_guessed_location(self, user_client, db):
        db.run("UPDATE users SET location = 'Leeds, GB' WHERE id = ?", (user_client.user["id"],))
        page = user_client.get("/").data.decode()
        assert "Gardening in Leeds, GB?" in page

    def test_confirming_hides_the_card(self, user_client, db):
        db.run("UPDATE users SET location = 'Leeds, GB' WHERE id = ?", (user_client.user["id"],))
        resp = user_client.post("/settings/location/confirm", headers=AJAX)
        assert resp.status_code == 200 and resp.get_json() == {"ok": True}
        assert 'id="loc-card"' not in user_client.get("/").data.decode()
        assert [a["item_name"] for a in activity(db, "location_confirmed")] == ["Leeds, GB"]

    def test_nothing_to_confirm_without_a_location(self, user_client, db):
        assert user_client.post("/settings/location/confirm", headers=AJAX).status_code == 400
        assert db.one("SELECT location_confirmed FROM users WHERE id = ?", (user_client.user["id"],))["location_confirmed"] == 0

    def test_changing_it_from_home(self, user_client, db):
        resp = user_client.post("/settings/location", data={"location": "Austin, TX", "source": "home"}, headers=AJAX)
        assert resp.get_json() == {"ok": True, "location": "Austin, TX"}
        row = db.one("SELECT location, location_confirmed FROM users WHERE id = ?", (user_client.user["id"],))
        assert (row["location"], row["location_confirmed"]) == ("Austin, TX", 1)
        assert 'id="loc-card"' not in user_client.get("/").data.decode()
        assert [a["item_name"] for a in activity(db, "location_changed_home")] == ["Austin, TX"]

    def test_setting_it_in_settings_counts_as_confirmed(self, user_client, db):
        user_client.post("/settings/location", data={"location": "Austin, TX"})
        assert 'id="loc-card"' not in user_client.get("/").data.decode()

    def test_clearing_it_brings_the_card_back(self, user_client, db):
        user_client.post("/settings/location", data={"location": "Austin, TX"})
        user_client.post("/settings/location", data={"location": ""})
        assert "Where do you garden?" in user_client.get("/").data.decode()

    def test_only_your_own_account(self, app, user_client, db):
        other = app.test_client()
        signup(other, "neighbour")
        db.run("UPDATE users SET location = 'Leeds, GB'")
        user_client.post("/settings/location/confirm", headers=AJAX)
        assert db.one("SELECT location_confirmed FROM users WHERE username = 'neighbour'")["location_confirmed"] == 0
        assert "Gardening in Leeds, GB?" in other.get("/").data.decode()

    def test_existing_accounts_with_a_location_are_not_asked(self, app, user_client, db):
        from gardenpal.web import _confirm_existing_locations
        signup(app.test_client(), "old_no_location")
        signup(app.test_client(), "brand_new")
        db.run("UPDATE users SET created_at = '2026-09-01T10:00:00'"
               " WHERE username IN ('gardener', 'old_no_location')")
        db.run("UPDATE users SET location = 'Seattle, WA' WHERE username IN ('gardener', 'brand_new')")
        db.run("UPDATE users SET created_at = '2027-01-05T10:00:00' WHERE username = 'brand_new'")

        class _Adapter:
            execute = staticmethod(db.run)

        _confirm_existing_locations(_Adapter())
        confirmed = {r["username"]: r["location_confirmed"]
                     for r in db.all("SELECT username, location_confirmed FROM users")}
        assert confirmed == {"gardener": 1, "old_no_location": 0, "brand_new": 0}
        assert 'id="loc-card"' not in user_client.get("/").data.decode()

    def test_settings_shows_not_set_instead_of_a_default_region(self, user_client):
        page = user_client.get("/tools").data.decode()
        assert "Not set" in page and "(default)" not in page


class TestNoAssumedRegion:
    def test_plant_prompts_do_not_assume_a_region(self):
        from gardenpal.plant_lookup import _claude_system, _location_hint, _make_details_prompt
        for text in (_claude_system(None), _location_hint(None), _make_details_prompt("Lavender", None)):
            assert "Pacific Northwest" not in text
        assert "null, because the user's region is unknown" in _make_details_prompt("Lavender", "")
        assert "native to Leeds" in _make_details_prompt("Lavender", "Leeds")

    def test_tips_prompt_does_not_assume_a_region(self, user_client, db, fake_ai):
        make_entry(user_client, db, "Garlic")
        fake_ai.stream_chunks = ['{"title": "Mulch the garlic", "detail": "Straw."}\n']
        user_client.get("/api/garden-tips?stream=1").get_data()
        prompt = str(fake_ai.stream_calls[0]["messages"])
        assert "Pacific Northwest" not in prompt and "Location: not set" in prompt


class TestSmtp:
    """What actually goes to the mail server (Gmail by default)."""

    @pytest.fixture
    def fake_smtp(self, monkeypatch):
        sessions = []

        class FakeSMTP:
            def __init__(self, host, port, timeout=None):
                self.host, self.port, self.steps, self.messages = host, port, [], []
                sessions.append(self)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def starttls(self, context=None):
                self.steps.append("starttls")

            def login(self, user, password):
                self.steps.append(("login", user, password))

            def send_message(self, msg):
                self.messages.append(msg)

        monkeypatch.setattr(emailer.smtplib, "SMTP", FakeSMTP)
        return sessions

    def test_sends_through_gmail_by_default(self, monkeypatch, fake_smtp):
        monkeypatch.setenv("SMTP_USER", "gardenpal.app@example.com")
        monkeypatch.setenv("SMTP_PASSWORD", "app-password")
        assert emailer.send_to_user("someone@example.com", "Hello", "Body text")
        smtp = fake_smtp[0]
        assert (smtp.host, smtp.port) == ("smtp.gmail.com", 587)
        assert smtp.steps == ["starttls", ("login", "gardenpal.app@example.com", "app-password")]
        msg = smtp.messages[0]
        assert msg["From"] == "GardenPal <gardenpal.app@example.com>" and msg["To"] == "someone@example.com"
        assert msg["Subject"] == "Hello" and msg.get_content().strip() == "Body text"

    def test_admin_notices_go_to_the_sending_account_unless_set(self, monkeypatch, fake_smtp):
        monkeypatch.setenv("SMTP_USER", "gardenpal.app@example.com")
        monkeypatch.setenv("SMTP_PASSWORD", "app-password")
        emailer.send_to_admin("Request", "Body", reply_to="user@example.com")
        msg = fake_smtp[0].messages[0]
        assert msg["To"] == "gardenpal.app@example.com" and msg["Reply-To"] == "user@example.com"
        monkeypatch.setenv("ADMIN_EMAIL", "owner@example.com")
        emailer.send_to_admin("Request", "Body")
        assert fake_smtp[1].messages[0]["To"] == "owner@example.com"

    def test_gmail_app_password_spaces_are_removed(self, monkeypatch, fake_smtp):
        monkeypatch.setenv("SMTP_USER", "gardenpal.app@example.com")
        monkeypatch.setenv("SMTP_PASSWORD", "abcd efgh ijkl mnop")
        emailer.send_to_user("someone@example.com", "Hello", "Body")
        assert fake_smtp[0].steps[1] == ("login", "gardenpal.app@example.com", "abcdefghijklmnop")

    def test_off_without_settings(self, fake_smtp):
        assert not emailer.send_to_user("someone@example.com", "Hello", "Body")
        assert not emailer.send_to_admin("Hello", "Body")
        assert fake_smtp == []

    def test_a_server_error_is_reported_not_raised(self, monkeypatch, fake_smtp):
        monkeypatch.setenv("SMTP_USER", "gardenpal.app@example.com")
        monkeypatch.setenv("SMTP_PASSWORD", "wrong")

        def refuse(self, user, password):
            raise emailer.smtplib.SMTPAuthenticationError(535, b"Username and Password not accepted")

        monkeypatch.setattr(type(emailer.smtplib.SMTP("h", 1)), "login", refuse)
        assert emailer.send_to_user("someone@example.com", "Hello", "Body") is False


class TestAdminTestEmail:
    def test_sends_and_reports(self, user_client, db, outbox):
        db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (user_client.user["id"],))
        page = user_client.post("/admin/test-email", follow_redirects=True).data.decode()
        assert "Test email sent to owner@example.com" in page
        assert [m["to"] for m in outbox] == ["owner@example.com"]

    def test_reports_missing_settings(self, user_client, db):
        db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (user_client.user["id"],))
        page = user_client.post("/admin/test-email", follow_redirects=True).data.decode()
        assert "add SMTP_USER and SMTP_PASSWORD in Vercel" in page

    def test_reports_why_it_failed(self, user_client, db, monkeypatch):
        db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (user_client.user["id"],))
        monkeypatch.setenv("SMTP_USER", "gardenpal.app@example.com")
        monkeypatch.setenv("SMTP_PASSWORD", "app-password")

        def failing(*a, **kw):
            emailer.last_error = "couldn't send via smtp.gmail.com: TimeoutError: timed out"
            return False

        monkeypatch.setattr(emailer, "_send", failing)
        page = user_client.post("/admin/test-email", follow_redirects=True).data.decode()
        assert "Test email failed: couldn&#39;t send via smtp.gmail.com: TimeoutError" in page

    def test_not_for_other_users(self, user_client, outbox):
        user_client.post("/admin/test-email")
        assert outbox == []


class TestClearResetLog:
    def _seed(self, db, uid):
        for action in ("password_reset_request", "password_reset_email", "password_reset_done", "location_confirmed"):
            db.run("INSERT INTO activity_log (user_id, action, item_name, logged_at) VALUES (?, ?, 'x', '2026-12-27T10:00:00')",
                   (uid, action))

    def test_admin_clears_only_reset_entries(self, user_client, db):
        uid = user_client.user["id"]
        db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (uid,))
        self._seed(db, uid)
        page = user_client.post("/admin/clear-reset-log", follow_redirects=True).data.decode()
        assert "Cleared 3 password reset entries." in page
        left = [r["action"] for r in db.all("SELECT action FROM activity_log WHERE item_name = 'x'")]
        assert left == ["location_confirmed"]

    def test_other_users_cannot_clear(self, user_client, db):
        self._seed(db, user_client.user["id"])
        user_client.post("/admin/clear-reset-log")
        assert len(db.all("SELECT * FROM activity_log WHERE item_name = 'x'")) == 4
