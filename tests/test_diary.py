"""The season diary across years, and the new-year pop-up that offers last season's diary.

Dates are set with the gp_local_date cookie, which the app reads as the user's local date,
so these tests run as if it were January 2027."""
import json

from tests.conftest import signup


def on(client, day):
    """Make the app see `day` (YYYY-MM-DD) as today for this client."""
    client.set_cookie("gp_local_date", day)
    return client


def add_edible(db, user_id, name, planted, notes=()):
    row = db.one(
        "INSERT INTO garden_entries (user_id, plant_name, planted_date, created_at)"
        " VALUES (?, ?, ?, ?) RETURNING id",
        (user_id, name, planted, planted + "T09:00:00"),
    )
    for day, text in notes:
        db.run(
            "INSERT INTO garden_photos (entry_id, user_id, photo_date, notes, created_at) VALUES (?, ?, ?, ?, ?)",
            (row["id"], user_id, day, text, day + "T09:00:00"),
        )
    return row["id"]


def two_seasons(db, user_id):
    add_edible(db, user_id, "Brandywine tomato", "2026-05-10",
               notes=[("2026-07-01", "First ripe fruit"), ("2027-01-03", "Pulled the stakes")])
    add_edible(db, user_id, "Zucchini", "2026-06-01", notes=[("2026-08-15", "Too many zucchini")])
    add_edible(db, user_id, "Snap pea", "2027-01-02")


class TestDiaryYears:
    def test_defaults_to_this_year(self, user_client, db):
        two_seasons(db, user_client.user["id"])
        db.run("UPDATE garden_entries SET done_for_season = 1 WHERE plant_name = 'Zucchini'")
        page = on(user_client, "2027-01-05").get("/export/diary").data.decode()
        assert "Edibles — 2027 Season" in page
        assert "Snap pea" in page and "Zucchini" not in page
        assert "Brandywine tomato" in page, "a 2026 plant with a 2027 note is still part of 2027"

    def test_plants_not_marked_done_carry_into_this_season(self, user_client, db):
        uid = user_client.user["id"]
        add_edible(db, uid, "Garlic", "2026-10-20")                     # overwintering, never marked done
        done = add_edible(db, uid, "Squash", "2026-06-01")
        db.run("UPDATE garden_entries SET done_for_season = 1 WHERE id = ?", (done,))
        db.run("INSERT INTO garden_entries (user_id, plant_name, created_at) VALUES (?, 'Mint', '2026-04-01T09:00:00')",
               (uid,))  # no dates
        this_year = on(user_client, "2027-01-05").get("/export/diary").data.decode()
        assert "Garlic" in this_year and "Mint" in this_year and "Squash" not in this_year
        last_year = user_client.get("/export/diary?year=2026").data.decode()
        assert "Garlic" in last_year and "Squash" in last_year and "Mint" not in last_year

    def test_past_season_shows_only_that_year(self, user_client, db):
        two_seasons(db, user_client.user["id"])
        page = on(user_client, "2027-01-05").get("/export/diary?year=2026").data.decode()
        assert "Edibles — 2026 Season" in page and '<div class="cover-year">2026</div>' in page
        assert "Brandywine tomato" in page and "First ripe fruit" in page and "Zucchini" in page
        assert "Snap pea" not in page
        assert "Pulled the stakes" not in page, "notes from the next year stay out of a past diary"

    def test_year_picker_lists_seasons_newest_first(self, user_client, db):
        two_seasons(db, user_client.user["id"])
        page = on(user_client, "2027-01-05").get("/export/diary?year=2026").data.decode()
        assert 'id="diary-year"' in page
        assert page.index('<option value="2027"') < page.index('<option value="2026" selected')

    def test_no_picker_with_only_one_season(self, user_client, db):
        add_edible(db, user_client.user["id"], "Snap pea", "2027-01-02")
        page = on(user_client, "2027-01-05").get("/export/diary").data.decode()
        assert 'id="diary-year"' not in page

    def test_bad_or_unknown_years_fall_back_to_this_year(self, user_client, db):
        two_seasons(db, user_client.user["id"])
        on(user_client, "2027-01-05")
        for bad in ("abc", "1999", "2031", "2025", ""):
            page = user_client.get(f"/export/diary?year={bad}").data.decode()
            assert "Edibles — 2027 Season" in page, bad

    def test_ornamental_notes_are_kept_to_their_year(self, user_client, db):
        uid = user_client.user["id"]
        plant = db.one("INSERT INTO plants (user_id, name, created_at) VALUES (?, ?, ?) RETURNING id",
                       (uid, "Lavender", "2026-04-01T09:00:00"))
        for day, text in (("2026-06-20", "Full bloom"), ("2027-01-04", "Cut back")):
            db.run("INSERT INTO plant_notes (plant_id, user_id, note_date, notes, created_at) VALUES (?, ?, ?, ?, ?)",
                   (plant["id"], uid, day, text, day + "T09:00:00"))
        on(user_client, "2027-01-05")
        past = user_client.get("/export/diary?year=2026").data.decode()
        now = user_client.get("/export/diary").data.decode()
        assert "Full bloom" in past and "Cut back" not in past
        assert "Cut back" in now and "Full bloom" not in now

    def test_pdf_for_a_past_season(self, user_client, db):
        two_seasons(db, user_client.user["id"])
        resp = on(user_client, "2027-01-05").get("/export/diary.pdf?year=2026")
        assert resp.status_code == 200 and resp.data[:4] == b"%PDF"
        assert 'filename="garden-diary-2026.pdf"' in resp.headers["Content-Disposition"]

    def test_opening_logs_the_season(self, user_client, db):
        two_seasons(db, user_client.user["id"])
        on(user_client, "2027-01-05").get("/export/diary?year=2026")
        row = db.one("SELECT item_name FROM activity_log WHERE action = 'diary_opened' ORDER BY id DESC LIMIT 1")
        assert row["item_name"] == "2026"

    def test_settings_links_to_past_seasons(self, user_client, db):
        on(user_client, "2027-01-05")
        assert b'id="past-diaries"' not in user_client.get("/tools").data
        two_seasons(db, user_client.user["id"])
        page = user_client.get("/tools").data.decode()
        assert 'id="past-diaries"' in page and 'href="/export/diary?year=2026"' in page
        assert 'href="/export/diary?year=2027"' not in page, "this year is the Open Diary button"


class TestDiaryIsolation:
    def test_another_users_seasons_and_plants_stay_private(self, app, user_client, db):
        two_seasons(db, user_client.user["id"])
        other = on(app.test_client(), "2027-01-05")
        signup(other, "neighbour")
        page = other.get("/export/diary?year=2026").data.decode()
        assert "Brandywine tomato" not in page and "Edibles — 2027 Season" in page
        assert 'id="diary-year"' not in page
        assert b'id="past-diaries"' not in other.get("/tools").data
        assert b'id="diary-prompt"' not in other.get("/").data


def prompt_shown(client, day):
    return b'id="diary-prompt"' in on(client, day).get("/").data


class TestNewYearPrompt:
    def test_shown_on_the_first_visit_of_the_first_two_days(self, user_client, db):
        add_edible(db, user_client.user["id"], "Brandywine tomato", "2026-05-10")
        assert prompt_shown(user_client, "2027-01-02")
        assert not prompt_shown(user_client, "2027-01-02"), "once a day"
        assert prompt_shown(user_client, "2027-01-04")
        assert not prompt_shown(user_client, "2027-01-09"), "only two days"
        state = json.loads(db.one("SELECT diary_prompt FROM users WHERE id = ?",
                                  (user_client.user["id"],))["diary_prompt"])
        assert state == {"year": 2026, "days": ["2027-01-02", "2027-01-04"], "opened": False}
        assert db.one("SELECT COUNT(*) AS n FROM activity_log WHERE action = 'diary_prompt_shown'")["n"] == 2

    def test_only_offered_in_january_to_march(self, user_client, db):
        add_edible(db, user_client.user["id"], "Brandywine tomato", "2026-05-10")
        assert not prompt_shown(user_client, "2027-10-20"), "a first visit in October is too late"
        assert not prompt_shown(user_client, "2027-04-01")
        assert prompt_shown(user_client, "2027-03-31")
        assert db.one("SELECT COUNT(*) AS n FROM activity_log WHERE action = 'diary_prompt_shown'")["n"] == 1

    def test_content_links_to_last_seasons_diary_and_explains_settings(self, user_client, db):
        add_edible(db, user_client.user["id"], "Brandywine tomato", "2026-05-10")
        page = on(user_client, "2027-01-02").get("/").data.decode()
        assert "Your 2026 garden diary is ready" in page
        assert 'href="/export/diary?year=2026&amp;from=prompt"' in page
        assert "Settings" in page and "Past seasons" in page

    def test_opening_the_diary_from_it_stops_it(self, user_client, db):
        add_edible(db, user_client.user["id"], "Brandywine tomato", "2026-05-10")
        assert prompt_shown(user_client, "2027-01-02")
        page = user_client.get("/export/diary?year=2026&from=prompt").data.decode()
        assert "Edibles — 2026 Season" in page
        assert not prompt_shown(user_client, "2027-01-03")
        row = db.one("SELECT item_name FROM activity_log WHERE action = 'diary_opened' ORDER BY id DESC LIMIT 1")
        assert row["item_name"] == "2026 (from new-year pop-up)"

    def test_opening_from_settings_does_not_stop_it(self, user_client, db):
        add_edible(db, user_client.user["id"], "Brandywine tomato", "2026-05-10")
        assert prompt_shown(user_client, "2027-01-02")
        user_client.get("/export/diary?year=2026")
        assert prompt_shown(user_client, "2027-01-03")

    def test_not_shown_without_anything_from_last_season(self, user_client, db):
        add_edible(db, user_client.user["id"], "Snap pea", "2027-01-02")
        assert not prompt_shown(user_client, "2027-01-02")

    def test_not_shown_in_the_season_itself(self, user_client, db):
        add_edible(db, user_client.user["id"], "Brandywine tomato", "2026-05-10")
        assert not prompt_shown(user_client, "2026-12-30")

    def test_comes_back_the_next_new_year(self, user_client, db):
        uid = user_client.user["id"]
        add_edible(db, uid, "Brandywine tomato", "2026-05-10")
        user_client.get("/export/diary?year=2026&from=prompt")
        on(user_client, "2027-01-02")
        add_edible(db, uid, "Snap pea", "2027-04-02")
        page = on(user_client, "2028-01-03").get("/").data.decode()
        assert "Your 2027 garden diary is ready" in page

    def test_never_on_top_of_whats_new(self, user_client, db):
        add_edible(db, user_client.user["id"], "Brandywine tomato", "2026-05-10")
        db.run("UPDATE users SET whats_new_seen = NULL WHERE id = ?", (user_client.user["id"],))
        page = on(user_client, "2027-01-02").get("/").data.decode()
        assert 'id="whats-new-overlay"' in page and 'id="diary-prompt"' not in page
        assert prompt_shown(user_client, "2027-01-02"), "it waits for the next visit"

    def test_admin_sees_it_in_diary_usage(self, app, user_client, db):
        add_edible(db, user_client.user["id"], "Brandywine tomato", "2026-05-10")
        prompt_shown(user_client, "2027-01-02")
        user_client.get("/export/diary?year=2026&from=prompt")
        db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (user_client.user["id"],))
        page = user_client.get("/tools").data.decode()
        assert "new-year pop-up" in page and "2026 (from new-year pop-up)" in page


class TestPretendDate:
    """Admins can see the app as it will be on another day (Settings → Pretend date)."""

    def _admin(self, user_client, db):
        db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (user_client.user["id"],))
        add_edible(db, user_client.user["id"], "Brandywine tomato", "2026-05-10")
        return user_client

    def test_admin_sees_the_new_year_with_a_banner(self, user_client, db):
        c = self._admin(user_client, db)
        c.post("/admin/pretend-date", data={"pretend_date": "2027-01-02"})
        page = c.get("/").data.decode()
        assert 'id="pretend-banner"' in page and "2027" in page
        assert "Your 2026 garden diary is ready" in page
        assert 'id="season-year"' in c.get("/garden").data.decode()
        assert db.one("SELECT 1 AS x FROM activity_log WHERE action = 'admin_pretend_date'")

    def test_turning_it_off_goes_back_to_today_and_resets_the_popup(self, user_client, db):
        c = self._admin(user_client, db)
        c.post("/admin/pretend-date", data={"pretend_date": "2027-01-02"})
        c.get("/")
        resp = c.post("/admin/pretend-date", data={"action": "off", "from": "/garden"})
        assert resp.headers["Location"].endswith("/garden")
        row = db.one("SELECT pretend_date, diary_prompt FROM users WHERE id = ?", (c.user["id"],))
        assert row == {"pretend_date": None, "diary_prompt": None}
        page = on(c, "2026-12-29").get("/").data.decode()
        assert 'id="pretend-banner"' not in page and 'id="diary-prompt"' not in page

    def test_bad_dates_are_rejected(self, user_client, db):
        c = self._admin(user_client, db)
        for bad in ("", "tomorrow", "2027-02-30", "1999-01-01"):
            c.post("/admin/pretend-date", data={"pretend_date": bad})
            assert db.one("SELECT pretend_date FROM users WHERE id = ?", (c.user["id"],))["pretend_date"] is None, bad

    def test_off_redirect_stays_on_the_site(self, user_client, db):
        c = self._admin(user_client, db)
        resp = c.post("/admin/pretend-date", data={"action": "off", "from": "//evil.example/x"})
        assert "evil.example" not in resp.headers["Location"]

    def test_non_admins_cannot_use_it(self, user_client, db):
        add_edible(db, user_client.user["id"], "Brandywine tomato", "2026-05-10")
        user_client.post("/admin/pretend-date", data={"pretend_date": "2027-01-02"})
        assert db.one("SELECT pretend_date FROM users WHERE id = ?", (user_client.user["id"],))["pretend_date"] is None
        assert b'id="admin-pretend-date"' not in user_client.get("/tools").data

    def test_a_stored_date_is_ignored_for_non_admins(self, user_client, db):
        add_edible(db, user_client.user["id"], "Brandywine tomato", "2026-05-10")
        db.run("UPDATE users SET pretend_date = '2027-01-02' WHERE id = ?", (user_client.user["id"],))
        page = on(user_client, "2026-12-29").get("/").data.decode()
        assert 'id="pretend-banner"' not in page and 'id="diary-prompt"' not in page

    def test_other_users_keep_the_real_date(self, app, user_client, db):
        c = self._admin(user_client, db)
        c.post("/admin/pretend-date", data={"pretend_date": "2027-01-02"})
        other = on(app.test_client(), "2026-12-29")
        signup(other, "neighbour")
        add_edible(db, db.one("SELECT id FROM users WHERE username = 'neighbour'")["id"], "Kale", "2026-05-10")
        page = other.get("/").data.decode()
        assert 'id="pretend-banner"' not in page and 'id="diary-prompt"' not in page


def test_pretend_banner_shows_the_full_date_for_any_year(user_client, db):
    db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (user_client.user["id"],))
    user_client.post("/admin/pretend-date", data={"pretend_date": "2024-03-05"})
    assert "pretending it's <strong>Mar 5, 2024</strong>" in user_client.get("/").data.decode()


def test_new_season_whats_new_shows_once_and_holds_back_the_diary_popup(user_client, db):
    uid = user_client.user["id"]
    add_edible(db, uid, "Brandywine tomato", "2026-05-10")
    db.run("UPDATE users SET whats_new_seen = '2026-12-c' WHERE id = ?", (uid,))
    first = on(user_client, "2027-01-02").get("/").data.decode()
    assert "Ready for a new season" in first and 'id="diary-prompt"' not in first
    second = on(user_client, "2027-01-03").get("/").data.decode()
    assert "Ready for a new season" not in second and 'id="diary-prompt"' in second
