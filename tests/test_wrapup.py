"""End-of-season wrap-up on Home, the perennial guess, and "would you plant it again?"."""

import pytest

from gardenpal.edible_kinds import stays_in_ground
from tests.conftest import signup
from tests.test_diary import add_edible, on

AJAX = {"X-Requested-With": "XMLHttpRequest"}


@pytest.mark.parametrize("name, variety, planted, expected", [
    ("Asparagus", None, "2026-04-01", "perennial"),
    ("Rhubarb", "Victoria", None, "perennial"),
    ("Everbearing strawberries", None, "2026-05-01", "perennial"),
    ("Spearmint", None, None, "perennial"),
    ("Blueberry", "Duke", None, "perennial"),
    ("Apple tree", None, None, "perennial"),
    ("Garlic chives", None, "2026-05-01", "perennial"),
    ("Garlic", "Music", "2026-10-20", "overwinters"),
    ("Shallots", None, "2026-09-15", "overwinters"),
    ("Garlic", None, "2026-03-10", None),            # spring-planted, harvested the same summer
    ("Cherry tomato", "Sungold", "2026-05-01", None),
    ("Ground cherry", None, None, None),
    ("Peppermint", None, None, "perennial"),
    ("Bell pepper", None, None, None),
    ("Pineapple", None, None, None),
    ("Lemon basil", None, None, None),
    ("Zucchini", None, "2026-06-01", None),
    ("", None, None, None),
    # Plurals and compounds (Gooseberries was sorted as "probably finished")
    ("Gooseberries", None, None, "perennial"),
    ("Currants", "Red Lake", None, "perennial"),
    ("Figs", None, None, "perennial"),
    ("Peaches", None, None, "perennial"),
    ("Grapevine", None, None, "perennial"),
    ("Strawberries", None, None, "perennial"),
    ("Cherry tomatoes", None, None, None),
    ("Potatoes", None, None, None),
    ("Bell peppers", None, None, None),
    ("Asparagus", None, None, "perennial"),
])
def test_stays_in_ground(name, variety, planted, expected):
    assert stays_in_ground(name, variety, planted) == expected


def last_season(db, uid):
    ids = {}
    ids["zucchini"] = add_edible(db, uid, "Zucchini", "2026-06-01", [("2026-08-01", "Huge plants")])
    ids["tomato"] = add_edible(db, uid, "Tomato", "2026-05-15")
    ids["garlic"] = add_edible(db, uid, "Garlic", "2026-10-20")
    ids["rhubarb"] = add_edible(db, uid, "Rhubarb", "2025-04-01", [("2026-05-01", "First harvest")])
    ids["beans"] = add_edible(db, uid, "Bush beans", "2026-06-10")
    db.run("UPDATE garden_entries SET done_for_season = 1 WHERE id = ?", (ids["beans"],))
    ids["peas"] = add_edible(db, uid, "Snap pea", "2027-03-01")
    return ids


def done(db, eid):
    return db.one("SELECT done_for_season FROM garden_entries WHERE id = ?", (eid,))["done_for_season"]


class TestWrapUpCard:
    def test_shows_in_the_new_season_with_the_count(self, user_client, db):
        last_season(db, user_client.user["id"])
        page = on(user_client, "2027-01-04").get("/").data.decode()
        assert 'id="wrapup-card"' in page and "Wrap up your 2026 garden" in page
        assert "4 plants are still marked as growing" in page      # not the done beans, not 2027 peas

    def test_not_during_the_season_or_without_leftovers(self, user_client, db):
        last_season(db, user_client.user["id"])
        assert b'id="wrapup-card"' not in on(user_client, "2026-11-20").get("/").data
        db.run("UPDATE garden_entries SET done_for_season = 1")
        assert b'id="wrapup-card"' not in on(user_client, "2027-01-04").get("/").data

    def test_dismiss_hides_it_for_the_year(self, user_client, db):
        last_season(db, user_client.user["id"])
        on(user_client, "2027-01-04")
        assert user_client.post("/garden/wrap-up/dismiss", headers=AJAX).get_json() == {"ok": True}
        assert b'id="wrapup-card"' not in user_client.get("/").data
        assert db.one("SELECT 1 AS x FROM activity_log WHERE action = 'season_wrapup_dismissed'")


class TestWrapUpPage:
    def test_groups_finished_and_staying(self, user_client, db):
        last_season(db, user_client.user["id"])
        page = on(user_client, "2027-01-04").get("/garden/wrap-up").data.decode()
        finished, staying = page.split('id="wrapup-staying"')
        finished = finished.split('id="wrapup-finished"')[1]
        assert "Zucchini" in finished and "Tomato" in finished
        assert "Garlic" in staying and "Rhubarb" in staying and "Planted in fall to overwinter" in staying
        assert "Bush beans" not in page and "Snap pea" not in page
        assert finished.count("checked") == 2 and "checked" not in staying.split("Save wrap-up")[0]
        assert db.one("SELECT 1 AS x FROM activity_log WHERE action = 'season_wrapup_opened'")

    def test_save_marks_done_records_plant_again_and_closes_the_card(self, user_client, db):
        ids = last_season(db, user_client.user["id"])
        on(user_client, "2027-01-04")
        resp = user_client.post("/garden/wrap-up", data={
            f"done_{ids['zucchini']}": "1", f"done_{ids['tomato']}": "1",
            f"again_{ids['zucchini']}": "no", f"again_note_{ids['zucchini']}": "  Way too   much zucchini ",
            f"again_{ids['tomato']}": "yes",
            f"again_{ids['garlic']}": "sometimes",                    # not a valid answer: ignored
        }, follow_redirects=True)
        page = resp.data.decode()
        assert "Marked 2 done for the season. 2 kept growing into 2027." in page
        assert 'id="wrapup-card"' not in page
        assert done(db, ids["zucchini"]) == 1 and done(db, ids["tomato"]) == 1
        assert done(db, ids["garlic"]) == 0 and done(db, ids["rhubarb"]) == 0
        notes = {r["entry_id"]: r for r in db.all("SELECT * FROM garden_photos WHERE plant_again IS NOT NULL")}
        assert notes[ids["zucchini"]]["notes"] == "Would plant again: No — Way too much zucchini"
        assert notes[ids["tomato"]]["notes"] == "Would plant again: Yes"
        assert ids["garlic"] not in notes
        assert db.one("SELECT item_name FROM activity_log WHERE action = 'season_wrapup_done'")["item_name"] == \
            "2 done, 2 kept growing, 2 plant-again answers"

    def test_a_plant_again_note_does_not_move_last_seasons_plant_into_this_one(self, user_client, db):
        ids = last_season(db, user_client.user["id"])
        on(user_client, "2027-01-04")
        user_client.post("/garden/wrap-up", data={f"done_{ids['zucchini']}": "1", f"again_{ids['zucchini']}": "yes"})
        assert b"Zucchini" not in user_client.get("/garden").data
        assert b"Zucchini" in user_client.get("/garden?year=2026").data
        assert b"Zucchini" not in user_client.get("/export/diary").data
        last = user_client.get("/export/diary?year=2026").data.decode()
        assert "Plant again: Yes" in last and "Would plant again" not in last   # a badge, not a log line

    def test_empty_page_when_nothing_is_left(self, user_client, db):
        page = on(user_client, "2027-01-04").get("/garden/wrap-up").data.decode()
        assert "Nothing left to wrap up" in page and "wrapup-form" not in page

    def test_another_user_cannot_wrap_up_my_plants(self, app, user_client, db):
        ids = last_season(db, user_client.user["id"])
        other = on(app.test_client(), "2027-01-04")
        signup(other, "neighbour")
        assert b"Zucchini" not in other.get("/garden/wrap-up").data
        other.post("/garden/wrap-up", data={f"done_{ids['zucchini']}": "1", f"again_{ids['zucchini']}": "no"})
        assert done(db, ids["zucchini"]) == 0
        assert db.one("SELECT COUNT(*) AS n FROM garden_photos WHERE plant_again IS NOT NULL")["n"] == 0
        assert other.post(f"/garden/{ids['zucchini']}/plant-again", json={"answer": "no"}).status_code == 404


class TestPlantAgainOnPlantPage:
    def test_save_and_change_the_answer(self, user_client, db):
        eid = add_edible(db, user_client.user["id"], "Zucchini", "2026-06-01")
        on(user_client, "2026-09-20")
        data = user_client.post(f"/garden/{eid}/plant-again", json={"answer": "maybe", "note": "mildew"}).get_json()
        assert data["ok"] and data["answer"] == "Maybe" and data["note"] == "mildew"
        user_client.post(f"/garden/{eid}/plant-again", json={"answer": "yes"})
        rows = db.all("SELECT notes, plant_again, photo_date FROM garden_photos WHERE entry_id = ?", (eid,))
        assert rows == [{"notes": "Would plant again: Yes", "plant_again": "yes", "photo_date": "2026-09-20"}]
        page = user_client.get(f"/garden/{eid}").data.decode()
        assert 'id="plant-again-panel"' in page and "Would plant again: Yes" in page
        assert db.one("SELECT COUNT(*) AS n FROM activity_log WHERE action = 'plant_again'")["n"] == 2

    def test_bad_answer(self, user_client, db):
        eid = add_edible(db, user_client.user["id"], "Zucchini", "2026-06-01")
        resp = user_client.post(f"/garden/{eid}/plant-again", json={"answer": "definitely"})
        assert resp.status_code == 400 and "Choose" in resp.get_json()["error"]

    def test_admin_sees_wrapup_and_plant_again_activity(self, user_client, db):
        db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (user_client.user["id"],))
        eid = add_edible(db, user_client.user["id"], "Zucchini", "2026-06-01")
        user_client.post(f"/garden/{eid}/plant-again", json={"answer": "no"})
        on(user_client, "2027-01-04").get("/garden/wrap-up")
        page = user_client.get("/tools").data.decode()
        assert "plant again" in page and "Zucchini: No" in page and "wrap-up opened" in page
