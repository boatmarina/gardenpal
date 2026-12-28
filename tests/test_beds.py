"""Beds / containers inside yard zones."""

import re

from tests.conftest import signup
from tests.test_ai_actions import fake_ai  # noqa: F401 (fixture)
from tests.test_garden import make_entry


def make_zone(client, db, name="Middle North"):
    client.post("/yard/zones/new", data={"name": name})
    return db.one("SELECT * FROM yard_zones WHERE name = ? ORDER BY id DESC", (name,))


def add_bed(client, db, zone, name):
    resp = client.post(f"/yard/zones/{zone['id']}/beds", data={"name": name})
    assert resp.status_code == 302, resp.data[:300]
    return db.one("SELECT * FROM yard_beds WHERE zone_id = ? AND lower(name) = lower(?)", (zone["id"], name))


def bed_names(db, zone):
    return [r["name"] for r in db.all("SELECT name FROM yard_beds WHERE zone_id = ? ORDER BY name", (zone["id"],))]


class TestBedsOnZonePage:
    def test_existing_location_names_show_up_as_beds(self, user_client, db):
        make_entry(user_client, db, "Peas", zone_name="Middle North", location_name="Peas bed")
        make_entry(user_client, db, "Leeks", zone_name="Middle North", location_name=" peas BED ")
        make_entry(user_client, db, "Basil", zone_name="Back Deck", location_name="Basil planter")
        zone = db.one("SELECT * FROM yard_zones WHERE name = 'Middle North'")

        page = user_client.get(f"/yard/zones/{zone['id']}").data.decode()
        assert bed_names(db, zone) == ["Peas bed"], "same name in different case/spacing is one bed"
        assert "Peas bed" in page and "2 plants" in page
        assert "Basil planter" not in page, "beds from other zones must not appear"

    def test_add_bed_and_reject_bad_names(self, user_client, db):
        zone = make_zone(user_client, db)
        bed = add_bed(user_client, db, zone, "Raised bed 1")
        assert bed["user_id"] == user_client.user["id"]
        assert db.one("SELECT 1 AS x FROM activity_log WHERE action = 'bed_added'")

        dup = user_client.post(f"/yard/zones/{zone['id']}/beds", data={"name": "raised BED 1"})
        assert dup.headers["Location"].endswith(f"/yard/beds/{bed['id']}")
        user_client.post(f"/yard/zones/{zone['id']}/beds", data={"name": "   "})
        user_client.post(f"/yard/zones/{zone['id']}/beds", data={"name": "x" * 81})
        assert bed_names(db, zone) == ["Raised bed 1"]

    def test_differently_spelled_bed_keeps_earliest_spelling(self, user_client, db):
        # The earliest-planted spelling wins, even when it was inserted last (table order differs).
        for j in range(4):
            make_entry(user_client, db, f"Leeks {j}", zone_name="Middle North", location_name=" peas BED ")
        first = make_entry(user_client, db, "Peas", zone_name="Middle North", location_name="Peas bed")
        db.run("UPDATE garden_entries SET created_at = '2000-01-01T00:00:00' WHERE id = ?", (first["id"],))
        zone = db.one("SELECT * FROM yard_zones WHERE name = 'Middle North'")
        user_client.get(f"/yard/zones/{zone['id']}")
        assert bed_names(db, zone) == ["Peas bed"]

    def test_filter_chips_and_card_tags(self, user_client, db):
        make_entry(user_client, db, "Peas", zone_name="Middle North", location_name="Peas bed")
        make_entry(user_client, db, "Kale", zone_name="Middle North")
        zone = db.one("SELECT * FROM yard_zones WHERE name = 'Middle North'")
        add_bed(user_client, db, zone, "Empty pot")
        page = user_client.get(f"/yard/zones/{zone['id']}").data.decode()
        chips = re.findall(r'class="bed-chip" data-bed="([^"]*)"', page)
        assert chips == ["__all", "peas bed", "__none"], "empty beds don't get a filter chip"
        assert 'data-bed="peas bed"' in page and 'data-bed=""' in page


class TestBedPage:
    def test_details_plants_and_notes(self, user_client, db):
        entry = make_entry(user_client, db, "Peas", zone_name="Middle North", location_name="Peas bed")
        zone = db.one("SELECT * FROM yard_zones WHERE id = ?", (entry["zone_id"],))
        user_client.get(f"/yard/zones/{zone['id']}")
        bed = db.one("SELECT * FROM yard_beds")

        page = user_client.get(f"/yard/beds/{bed['id']}").data.decode()
        assert "Peas bed" in page and "Peas" in page and f"/garden/{entry['id']}" in page

        user_client.post(f"/yard/beds/{bed['id']}/edit",
                         data={"name": "Peas bed", "sun_exposure": "Part sun", "soil_notes": "Added 2in compost"})
        row = db.one("SELECT sun_exposure, soil_notes FROM yard_beds WHERE id = ?", (bed["id"],))
        assert row == {"sun_exposure": "Part sun", "soil_notes": "Added 2in compost"}

        user_client.post(f"/yard/beds/{bed['id']}/notes", data={"notes": "Soil test: pH 6.5", "note_date": "2026-10-01"})
        user_client.post(f"/yard/beds/{bed['id']}/notes", data={"notes": "  "})
        notes = db.all("SELECT * FROM yard_bed_notes")
        assert [n["notes"] for n in notes] == ["Soil test: pH 6.5"] and notes[0]["note_date"] == "2026-10-01"
        page = user_client.get(f"/yard/beds/{bed['id']}").data.decode()
        assert "Part sun" in page and "Added 2in compost" in page and "Soil test: pH 6.5" in page

        user_client.post(f"/yard/bed-notes/{notes[0]['id']}/delete")
        assert db.one("SELECT 1 AS x FROM yard_bed_notes") is None
        actions = {r["action"] for r in db.all("SELECT action FROM activity_log")}
        assert {"bed_updated", "bed_note_added"} <= actions

    def test_sun_exposure_is_free_text(self, app, user_client, db):
        from gardenpal.web import init_db
        zone = make_zone(user_client, db)
        bed = add_bed(user_client, db, zone, "Pot")
        user_client.post(f"/yard/beds/{bed['id']}/edit", data={"name": "Pot", "sun_exposure": " Morning sun, ~4 hrs "})
        assert db.one("SELECT sun_exposure FROM yard_beds")["sun_exposure"] == "Morning sun, ~4 hrs"
        page = user_client.get(f"/yard/beds/{bed['id']}").data.decode()
        assert "Morning sun, ~4 hrs" in page and 'name="sun_exposure"' in page and "<select name=\"sun_exposure\"" not in page
        assert "Morning sun, ~4 hrs" in user_client.get(f"/yard/zones/{zone['id']}").data.decode()

        user_client.post(f"/yard/beds/{bed['id']}/edit", data={"name": "Pot", "sun_exposure": "x" * 200})
        assert len(db.one("SELECT sun_exposure FROM yard_beds")["sun_exposure"]) == 80
        user_client.post(f"/yard/beds/{bed['id']}/edit", data={"name": "Pot", "sun_exposure": ""})
        assert db.one("SELECT sun_exposure FROM yard_beds")["sun_exposure"] is None

        # A value saved back when this was a fixed choice becomes the same words as text.
        db.run("UPDATE yard_beds SET sun_exposure = 'part_sun'")
        with app.app_context():
            init_db()
        assert db.one("SELECT sun_exposure FROM yard_beds")["sun_exposure"] == "Part sun"

    def test_rename_moves_plants_in_that_zone_only(self, user_client, db):
        a = make_entry(user_client, db, "Peas", zone_name="North", location_name="Bed A")
        b = make_entry(user_client, db, "Beans", zone_name="South", location_name="Bed A")
        north = db.one("SELECT * FROM yard_zones WHERE name = 'North'")
        user_client.get(f"/yard/zones/{north['id']}")
        bed = db.one("SELECT * FROM yard_beds WHERE zone_id = ?", (north["id"],))
        user_client.post(f"/yard/beds/{bed['id']}/edit", data={"name": "Pea trellis"})
        loc = {r["id"]: r["location_name"] for r in db.all("SELECT id, location_name FROM garden_entries")}
        assert loc == {a["id"]: "Pea trellis", b["id"]: "Bed A"}

    def test_rename_cannot_clash_with_another_bed(self, user_client, db):
        zone = make_zone(user_client, db)
        add_bed(user_client, db, zone, "Bed A")
        b = add_bed(user_client, db, zone, "Bed B")
        user_client.post(f"/yard/beds/{b['id']}/edit", data={"name": "bed a"})
        assert bed_names(db, zone) == ["Bed A", "Bed B"]

    def test_delete_only_when_empty(self, user_client, db):
        make_entry(user_client, db, "Peas", zone_name="North", location_name="Bed A")
        zone = db.one("SELECT * FROM yard_zones WHERE name = 'North'")
        user_client.get(f"/yard/zones/{zone['id']}")
        used = db.one("SELECT * FROM yard_beds")
        user_client.post(f"/yard/beds/{used['id']}/delete")
        assert db.one("SELECT 1 AS x FROM yard_beds WHERE id = ?", (used["id"],))

        empty = add_bed(user_client, db, zone, "Spare pot")
        user_client.post(f"/yard/beds/{empty['id']}/notes", data={"notes": "cracked"})
        user_client.post(f"/yard/beds/{empty['id']}/delete")
        assert db.one("SELECT 1 AS x FROM yard_beds WHERE id = ?", (empty["id"],)) is None
        assert db.one("SELECT 1 AS x FROM yard_bed_notes") is None


class TestBedAccess:
    def test_other_user_cannot_see_or_change_beds(self, app, user_client, db):
        zone = make_zone(user_client, db)
        bed = add_bed(user_client, db, zone, "Secret bed")
        user_client.post(f"/yard/beds/{bed['id']}/notes", data={"notes": "private"})
        note = db.one("SELECT id FROM yard_bed_notes")

        intruder = app.test_client()
        signup(intruder, "intruder")
        assert b"Secret bed" not in intruder.get(f"/yard/beds/{bed['id']}", follow_redirects=True).data
        intruder.post(f"/yard/zones/{zone['id']}/beds", data={"name": "Planted by intruder"})
        intruder.post(f"/yard/beds/{bed['id']}/edit", data={"name": "Hacked", "soil_notes": "x"})
        intruder.post(f"/yard/beds/{bed['id']}/notes", data={"notes": "hi"})
        intruder.post(f"/yard/bed-notes/{note['id']}/delete")
        intruder.post(f"/yard/beds/{bed['id']}/delete")

        assert bed_names(db, zone) == ["Secret bed"]
        assert db.one("SELECT soil_notes FROM yard_beds")["soil_notes"] is None
        assert [n["notes"] for n in db.all("SELECT notes FROM yard_bed_notes")] == ["private"]

    def test_garden_partner_can_use_beds(self, app, db):
        alice = app.test_client()
        signup(alice, "alice")
        bob = app.test_client()
        signup(bob, "bob")
        alice.post("/settings/share-garden", data={"partner_username": "bob"})
        bob.post("/settings/share-garden", data={"partner_username": "alice"})
        zone = make_zone(alice, db)
        bed = add_bed(alice, db, zone, "Shared bed")
        assert b"Shared bed" in bob.get(f"/yard/beds/{bed['id']}").data
        bob.post(f"/yard/beds/{bed['id']}/notes", data={"notes": "watered deeply"})
        assert db.one("SELECT notes FROM yard_bed_notes")["notes"] == "watered deeply"


class TestBedsInAiContext:
    def _bed_with_details(self, client, db):
        entry = make_entry(client, db, "Peas", zone_name="Middle North", location_name="Peas bed")
        client.get(f"/yard/zones/{entry['zone_id']}")
        bed = db.one("SELECT * FROM yard_beds")
        client.post(f"/yard/beds/{bed['id']}/edit",
                    data={"name": "Peas bed", "sun_exposure": "Shade", "soil_notes": "Heavy clay"})
        client.post(f"/yard/beds/{bed['id']}/notes", data={"notes": "Added gypsum", "note_date": "2026-09-01"})
        return entry

    def test_plant_chat_gets_its_bed_details(self, user_client, db, fake_ai):
        entry = self._bed_with_details(user_client, db)
        user_client.post("/api/entry-chat", json={"message": "why so slow?", "entry_id": entry["id"]})
        system = fake_ai.calls[0]["system"]
        assert "Peas bed" in system and "Shade" in system and "Heavy clay" in system and "Added gypsum" in system

    def test_garden_wide_chats_list_beds(self, user_client, db, fake_ai):
        self._bed_with_details(user_client, db)
        user_client.post("/api/garden-chat", json={"message": "how are my beds?"})
        user_client.post("/api/home-chat", json={"message": "how are my beds?"})
        for call in fake_ai.calls:
            assert "Peas bed (zone Middle North)" in call["system"] and "Heavy clay" in call["system"]


class TestAdminAndWhatsNew:
    def test_admin_sees_bed_activity(self, user_client, db):
        db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (user_client.user["id"],))
        zone = make_zone(user_client, db)
        add_bed(user_client, db, zone, "Herb pot")
        page = user_client.get("/tools").data.decode()
        assert "Beds &amp; containers activity" in page and "Herb pot (Middle North)" in page

    def test_beds_entry_shows_once_to_existing_users(self, app, user_client, db):
        # A brand-new account is marked as having seen the newest entry, so it isn't shown.
        seen = db.one("SELECT whats_new_seen FROM users WHERE id = ?", (user_client.user["id"],))["whats_new_seen"]
        assert seen == "2026-12-c"
        assert "Track the beds and containers" not in user_client.get("/").data.decode()

        # Anyone who used the app while it was a draft was left at the previous entry: they get it once.
        db.run("UPDATE users SET whats_new_seen = '2026-09-a' WHERE id = ?", (user_client.user["id"],))
        assert "Track the beds and containers" in user_client.get("/").data.decode()
        assert "Track the beds and containers" not in user_client.get("/").data.decode()
        seen = db.one("SELECT whats_new_seen FROM users WHERE id = ?", (user_client.user["id"],))["whats_new_seen"]
        assert seen == "2026-12-c"


def add_ornamental(client, db, zone, name="Lavender", **extra):
    resp = client.post("/yard/plants/new", data={"zone_id": zone["id"], "plant_name": name, **extra})
    assert resp.status_code == 302, resp.data[:300]
    return db.one("SELECT * FROM yard_plants WHERE plant_name = ? ORDER BY id DESC", (name,))


class TestBedTypeAndSize:
    def test_edit_type_and_size(self, user_client, db):
        zone = make_zone(user_client, db)
        bed = add_bed(user_client, db, zone, "Herb pot")
        user_client.post(f"/yard/beds/{bed['id']}/edit",
                         data={"name": "Herb pot", "bed_type": "container", "size": "15 gal"})
        assert db.one("SELECT bed_type, size FROM yard_beds") == {"bed_type": "container", "size": "15 gal"}
        page = user_client.get(f"/yard/beds/{bed['id']}").data.decode()
        assert "Container · 15 gal" in page
        assert "Container" in user_client.get(f"/yard/zones/{zone['id']}").data.decode()

        user_client.post(f"/yard/beds/{bed['id']}/edit", data={"name": "Herb pot", "bed_type": "castle", "size": "x" * 200})
        row = db.one("SELECT bed_type, size FROM yard_beds")
        assert row["bed_type"] == "container" and len(row["size"]) == 60


class TestOrnamentalsInBeds:
    def test_set_bed_from_plant_page_including_new_and_clear(self, user_client, db):
        zone = make_zone(user_client, db)
        bed = add_bed(user_client, db, zone, "Front pots")
        yp = add_ornamental(user_client, db, zone)
        lib = db.one("SELECT id FROM plants WHERE name = 'Lavender'")

        resp = user_client.post(f"/yard/plants/{yp['id']}/bed", data={"bed_choice": str(bed["id"]), "plant_id": lib["id"]})
        assert resp.headers["Location"].endswith(f"/ideas/{lib['id']}")
        assert db.one("SELECT bed_id FROM yard_plants")["bed_id"] == bed["id"]

        user_client.post(f"/yard/plants/{yp['id']}/bed", data={"bed_choice": "__new", "new_bed_name": "Window box"})
        new_bed = db.one("SELECT id FROM yard_beds WHERE name = 'Window box'")
        assert new_bed and db.one("SELECT bed_id FROM yard_plants")["bed_id"] == new_bed["id"]

        user_client.post(f"/yard/plants/{yp['id']}/bed", data={"bed_choice": ""})
        assert db.one("SELECT bed_id FROM yard_plants")["bed_id"] is None

    def test_cannot_use_a_bed_from_another_zone(self, user_client, db):
        zone = make_zone(user_client, db, "North")
        other = make_zone(user_client, db, "South")
        far_bed = add_bed(user_client, db, other, "South bed")
        yp = add_ornamental(user_client, db, zone)
        user_client.post(f"/yard/plants/{yp['id']}/bed", data={"bed_choice": str(far_bed["id"])})
        assert db.one("SELECT bed_id FROM yard_plants")["bed_id"] is None

    def test_choose_bed_when_adding_from_yard(self, user_client, db):
        zone = make_zone(user_client, db)
        bed = add_bed(user_client, db, zone, "Front pots")
        add_ornamental(user_client, db, zone, "Lavender", bed_choice=str(bed["id"]))
        add_ornamental(user_client, db, zone, "Salvia", bed_choice="__new", new_bed_name="Border")
        add_ornamental(user_client, db, zone, "Hosta")
        beds = {r["plant_name"]: r["bed"] for r in db.all(
            "SELECT yp.plant_name, b.name AS bed FROM yard_plants yp LEFT JOIN yard_beds b ON b.id = yp.bed_id")}
        assert beds == {"Lavender": "Front pots", "Salvia": "Border", "Hosta": None}

    def test_bed_page_zone_filter_and_delete_count_ornamentals(self, user_client, db):
        zone = make_zone(user_client, db)
        bed = add_bed(user_client, db, zone, "Front pots")
        add_ornamental(user_client, db, zone, "Lavender", bed_choice=str(bed["id"]))
        assert "Lavender" in user_client.get(f"/yard/beds/{bed['id']}").data.decode()
        zone_page = user_client.get(f"/yard/zones/{zone['id']}").data.decode()
        assert 'data-bed="front pots"' in zone_page and "1 plant" in zone_page
        user_client.post(f"/yard/beds/{bed['id']}/delete")
        assert db.one("SELECT 1 AS x FROM yard_beds WHERE id = ?", (bed["id"],)), "bed with an ornamental can't be deleted"

    def test_other_user_cannot_set_bed(self, app, user_client, db):
        zone = make_zone(user_client, db)
        bed = add_bed(user_client, db, zone, "Front pots")
        yp = add_ornamental(user_client, db, zone)
        intruder = app.test_client()
        signup(intruder, "intruder")
        intruder.post(f"/yard/plants/{yp['id']}/bed", data={"bed_choice": str(bed["id"])})
        assert db.one("SELECT bed_id FROM yard_plants")["bed_id"] is None

    def test_ornamental_page_shows_bed_notes(self, user_client, db):
        zone = make_zone(user_client, db)
        bed = add_bed(user_client, db, zone, "Front pots")
        add_ornamental(user_client, db, zone, "Lavender", bed_choice=str(bed["id"]))
        user_client.post(f"/yard/beds/{bed['id']}/notes", data={"notes": "Repotted with grit", "note_date": "2026-04-01"})
        lib = db.one("SELECT id FROM plants WHERE name = 'Lavender'")
        page = user_client.get(f"/ideas/{lib['id']}").data.decode()
        assert "Bed note · Front pots" in page and "Repotted with grit" in page


class TestBedNotesInGrowthLog:
    def _setup(self, client, db):
        entry = make_entry(client, db, "Peas", zone_name="North", location_name="Bed A")
        client.get(f"/yard/zones/{entry['zone_id']}")
        bed = db.one("SELECT * FROM yard_beds")
        for date, text in (("2026-03-01", "Added compost"), ("2026-08-01", "Mulched"), ("2026-10-01", "Pulled everything")):
            client.post(f"/yard/beds/{bed['id']}/notes", data={"notes": text, "note_date": date})
        return entry, bed

    def test_bed_notes_show_in_growth_log_in_date_order(self, user_client, db):
        entry, bed = self._setup(user_client, db)
        user_client.post(f"/garden/{entry['id']}/photos",
                         data={"photo_notes": "First flowers", "photo_date": "2026-06-15"},
                         headers={"X-Requested-With": "XMLHttpRequest"})
        page = user_client.get(f"/garden/{entry['id']}").data.decode()
        order = [page.index(t) for t in ("Pulled everything", "Mulched", "First flowers", "Added compost")]
        assert order == sorted(order), "newest first, bed notes interleaved with the plant's own notes"
        assert page.count("Bed note · Bed A") == 3

    def test_notes_after_done_for_season_are_left_out(self, user_client, db):
        entry, bed = self._setup(user_client, db)
        user_client.post(f"/garden/{entry['id']}/toggle-done", headers={"X-Requested-With": "XMLHttpRequest"})
        assert db.one("SELECT done_for_season_at FROM garden_entries")["done_for_season_at"]
        db.run("UPDATE garden_entries SET done_for_season_at = '2026-09-01'")
        page = user_client.get(f"/garden/{entry['id']}").data.decode()
        assert "Added compost" in page and "Mulched" in page
        assert "Pulled everything" not in page

        user_client.post(f"/garden/{entry['id']}/toggle-done", headers={"X-Requested-With": "XMLHttpRequest"})
        assert db.one("SELECT done_for_season_at FROM garden_entries")["done_for_season_at"] is None
        assert "Pulled everything" in user_client.get(f"/garden/{entry['id']}").data.decode()

    def test_backfills_done_date_for_plants_marked_done_earlier(self, app, user_client, db):
        from gardenpal.web import init_db
        entry = make_entry(user_client, db, "Peas")
        db.run("UPDATE garden_entries SET done_for_season = 1, done_for_season_at = NULL WHERE id = ?", (entry["id"],))
        db.run("INSERT INTO activity_log (user_id, action, item_name, logged_at) VALUES (?, 'garden_done_season', 'Peas', '2026-09-12T10:00:00')",
               (user_client.user["id"],))
        with app.app_context():
            init_db()
        assert db.one("SELECT done_for_season_at FROM garden_entries")["done_for_season_at"] == "2026-09-12"


class TestEdibleBedPicker:
    def test_forms_get_beds_for_each_zone(self, user_client, db):
        entry = make_entry(user_client, db, "Peas", zone_name="North", location_name="Bed A")
        zone = db.one("SELECT * FROM yard_zones")
        bed = add_bed(user_client, db, zone, "Bed B")
        user_client.post(f"/yard/beds/{bed['id']}/edit", data={"name": "Bed B", "bed_type": "raised_bed"})
        for path in ("/garden/new", f"/garden/{entry['id']}/edit", f"/garden/{entry['id']}/duplicate"):
            page = user_client.get(path).data.decode()
            m = re.search(r"data-zone-beds='([^']*)'", page)
            assert m, path
            assert '"name": "Bed A"' in m.group(1) and '"type": "raised_bed"' in m.group(1), path


def zone_named(db, name):
    return db.one("SELECT * FROM yard_zones WHERE name = ?", (name,))


def bed_named(db, name):
    return db.one("SELECT * FROM yard_beds WHERE lower(name) = lower(?)", (name,))


class TestSpotInBed:
    def test_saved_from_forms_and_shown(self, user_client, db):
        entry = make_entry(user_client, db, "Peas", zone_name="North", location_name="Bed A", bed_spot="north end")
        assert entry["bed_spot"] == "north end"
        assert "north end" in user_client.get(f"/garden/{entry['id']}").data.decode()
        zone = zone_named(db, "North")
        assert "Bed A · north end" in user_client.get(f"/yard/zones/{zone['id']}").data.decode()
        assert "north end" in user_client.get(f"/yard/beds/{bed_named(db, 'Bed A')['id']}").data.decode()
        assert 'value="north end"' in user_client.get(f"/garden/{entry['id']}/edit").data.decode()
        assert 'value="north end"' in user_client.get(f"/garden/{entry['id']}/duplicate").data.decode()

        user_client.post(f"/garden/{entry['id']}/edit", data={"plant_name": "Peas", "zone_name": "North",
                                                               "location_name": "Bed A", "bed_spot": "by the trellis"})
        assert db.one("SELECT bed_spot FROM garden_entries")["bed_spot"] == "by the trellis"
        user_client.post(f"/garden/{entry['id']}/edit", data={"plant_name": "Peas", "zone_name": "North",
                                                               "location_name": "Bed A"})
        assert db.one("SELECT bed_spot FROM garden_entries")["bed_spot"] == "by the trellis", "a form without the field keeps it"
        user_client.post(f"/garden/{entry['id']}/edit", data={"plant_name": "Peas", "zone_name": "North",
                                                               "location_name": "Bed A", "bed_spot": " "})
        assert db.one("SELECT bed_spot FROM garden_entries")["bed_spot"] is None

    def test_in_csv_export_and_ai_context(self, user_client, db, fake_ai):
        entry = make_entry(user_client, db, "Peas", zone_name="North", location_name="Bed A", bed_spot="north end")
        csv_text = user_client.get("/export/garden.csv").data.decode()
        assert "Spot in Bed" in csv_text.splitlines()[0] and "north end" in csv_text
        user_client.post("/api/entry-chat", json={"message": "hi", "entry_id": entry["id"]})
        user_client.post("/api/garden-chat", json={"message": "hi"})
        user_client.post("/api/home-chat", json={"message": "hi"})
        assert len(fake_ai.calls) == 3
        for call in fake_ai.calls:
            assert "north end" in call["system"]

    def test_assistant_can_set_spot(self, user_client, db, fake_ai):
        from tests.test_ai_actions import reply, tool_call
        entry = make_entry(user_client, db, "Peas", zone_name="North", location_name="Bed A")
        for path in ("/api/garden-chat", "/api/home-chat"):
            spot = f"spot via {path}"
            fake_ai.script += [reply("", tool_call("update_garden_entry", entry_id=entry["id"], bed_spot=spot),
                                     stop="tool_use"), reply("Done.")]
            user_client.post(path, json={"message": "peas are at the south end"})
            assert db.one("SELECT bed_spot FROM garden_entries")["bed_spot"] == spot, path


class TestMergeBeds:
    def _setup(self, client, db):
        """'Raised bed 1' is a real bed; 'Raised bed 1 - north end' is a spot recorded as a location."""
        a = make_entry(client, db, "Kale", zone_name="Garden", location_name="Raised bed 1")
        b = make_entry(client, db, "Peas", zone_name="Garden", location_name="Raised bed 1 - north end")
        c = make_entry(client, db, "Beans", zone_name="Garden", location_name="raised bed 1 - NORTH end",
                       bed_spot="already set")
        zone = zone_named(db, "Garden")
        client.get(f"/yard/zones/{zone['id']}")
        return zone, bed_named(db, "Raised bed 1"), bed_named(db, "Raised bed 1 - north end"), (a, b, c)

    def test_merge_moves_plants_notes_and_details(self, user_client, db):
        zone, real, dup, (a, b, c) = self._setup(user_client, db)
        orn = add_ornamental(user_client, db, zone, "Nasturtium", bed_choice=str(dup["id"]))
        user_client.post(f"/yard/beds/{dup['id']}/notes", data={"notes": "Slugs here", "note_date": "2026-05-01"})
        user_client.post(f"/yard/beds/{dup['id']}/edit", data={"name": dup["name"], "sun_exposure": "Shade", "size": "2 ft"})
        user_client.post(f"/yard/beds/{real['id']}/edit", data={"name": real["name"], "sun_exposure": "Full sun"})

        resp = user_client.post(f"/yard/beds/{dup['id']}/merge", data={"target_bed_id": real["id"], "spot": "north end"})
        assert resp.headers["Location"].endswith(f"/yard/beds/{real['id']}")
        rows = {r["plant_name"]: (r["location_name"], r["bed_spot"]) for r in db.all(
            "SELECT plant_name, location_name, bed_spot FROM garden_entries")}
        assert rows == {"Kale": ("Raised bed 1", None), "Peas": ("Raised bed 1", "north end"),
                        "Beans": ("Raised bed 1", "already set")}
        assert bed_names(db, zone) == ["Raised bed 1"]
        assert db.one("SELECT bed_id FROM yard_plants WHERE id = ?", (orn["id"],))["bed_id"] == real["id"]
        assert db.one("SELECT bed_id FROM yard_bed_notes")["bed_id"] == real["id"]
        merged = db.one("SELECT sun_exposure, size FROM yard_beds")
        assert merged == {"sun_exposure": "Full sun", "size": "2 ft"}, "target's details win; missing ones are filled in"
        assert db.one("SELECT item_name FROM activity_log WHERE action = 'bed_merged'")["item_name"] \
            == "Raised bed 1 - north end → Raised bed 1"
        page = user_client.get(f"/yard/beds/{real['id']}").data.decode()
        assert "3 plants moved" in page, "two edibles and one ornamental"
        assert "north end" in page and "Slugs here" in page

    def test_spot_defaults_to_the_rest_of_the_old_name(self, user_client, db):
        zone, real, dup, _ = self._setup(user_client, db)
        user_client.post(f"/yard/beds/{dup['id']}/merge", data={"target_bed_id": real["id"]})
        assert db.one("SELECT bed_spot FROM garden_entries WHERE plant_name = 'Peas'")["bed_spot"] == "north end"

    def test_empty_spot_skips_the_label(self, user_client, db):
        zone, real, dup, _ = self._setup(user_client, db)
        user_client.post(f"/yard/beds/{dup['id']}/merge", data={"target_bed_id": real["id"], "spot": ""})
        assert db.one("SELECT bed_spot FROM garden_entries WHERE plant_name = 'Peas'")["bed_spot"] is None

    def test_bed_page_suggests_target_and_spot(self, user_client, db):
        zone, real, dup, _ = self._setup(user_client, db)
        add_bed(user_client, db, zone, "Herb pot")
        page = user_client.get(f"/yard/beds/{dup['id']}").data.decode()
        assert re.search(rf'<option value="{real["id"]}" data-spot="north end" selected>', page)
        assert 'data-spot="Raised bed 1 - north end"' in page, "unrelated beds suggest the whole old name"
        only_bed_zone = make_zone(user_client, db, "Lonely")
        lone = add_bed(user_client, db, only_bed_zone, "Only bed")
        assert 'id="bed-merge-form"' not in user_client.get(f"/yard/beds/{lone['id']}").data.decode()

    def test_invalid_targets_are_refused(self, app, user_client, db):
        zone, real, dup, _ = self._setup(user_client, db)
        other_zone = make_zone(user_client, db, "Elsewhere")
        far = add_bed(user_client, db, other_zone, "Far bed")
        for target in (dup["id"], far["id"], 999999, ""):
            user_client.post(f"/yard/beds/{dup['id']}/merge", data={"target_bed_id": target})
        assert bed_names(db, zone) == ["Raised bed 1", "Raised bed 1 - north end"]

        intruder = app.test_client()
        signup(intruder, "intruder")
        intruder.post(f"/yard/beds/{dup['id']}/merge", data={"target_bed_id": real["id"]})
        assert bed_names(db, zone) == ["Raised bed 1", "Raised bed 1 - north end"]
        assert db.one("SELECT location_name FROM garden_entries WHERE plant_name = 'Peas'")["location_name"] \
            == "Raised bed 1 - north end"


class TestPlaceholderBedCleanup:
    def test_auto_bed_disappears_once_its_plant_moves(self, user_client, db):
        entry = make_entry(user_client, db, "Peas", zone_name="Garden", location_name="Raised bed 1 - north end")
        make_entry(user_client, db, "Kale", zone_name="Garden", location_name="Raised bed 1")
        zone = zone_named(db, "Garden")
        user_client.get(f"/yard/zones/{zone['id']}")
        assert len(bed_names(db, zone)) == 2
        user_client.post(f"/garden/{entry['id']}/edit", data={"plant_name": "Peas", "zone_name": "Garden",
                                                               "location_name": "Raised bed 1", "bed_spot": "north end"})
        page = user_client.get(f"/yard/zones/{zone['id']}").data.decode()
        assert bed_names(db, zone) == ["Raised bed 1"]
        assert "2 plants" in page

    def test_beds_with_details_notes_or_added_on_purpose_stay(self, user_client, db):
        zone = make_zone(user_client, db, "Garden")
        add_bed(user_client, db, zone, "Manual empty")
        for name in ("With details", "With note"):
            make_entry(user_client, db, f"Plant in {name}", zone_name="Garden", location_name=name)
        user_client.get(f"/yard/zones/{zone['id']}")
        user_client.post(f"/yard/beds/{bed_named(db, 'With details')['id']}/edit",
                         data={"name": "With details", "soil_notes": "sandy"})
        user_client.post(f"/yard/beds/{bed_named(db, 'With note')['id']}/notes", data={"notes": "hello"})
        db.run("UPDATE garden_entries SET location_name = NULL")
        user_client.get(f"/yard/zones/{zone['id']}")
        assert bed_names(db, zone) == ["Manual empty", "With details", "With note"]

    def test_backfill_flags_only_beds_that_came_from_location_names(self, app, user_client, db):
        from gardenpal.web import init_db
        make_entry(user_client, db, "Peas", zone_name="Garden", location_name="From location")
        zone = zone_named(db, "Garden")
        add_bed(user_client, db, zone, "Added by hand")
        renamed = add_bed(user_client, db, zone, "Old name")
        user_client.post(f"/yard/beds/{renamed['id']}/edit", data={"name": "Renamed by hand"})
        user_client.get(f"/yard/zones/{zone['id']}")
        db.run("ALTER TABLE yard_beds DROP COLUMN auto_created")  # as on a database from before the flag
        with app.app_context():
            init_db()
        flags = {r["name"]: r["auto_created"] for r in db.all("SELECT name, auto_created FROM yard_beds")}
        assert flags == {"From location": 1, "Added by hand": 0, "Renamed by hand": 0}


class TestBedTypeBelongsToTheBed:
    def test_new_bed_takes_the_type_chosen_on_the_plant_form(self, user_client, db):
        make_entry(user_client, db, "Peas", zone_name="Garden", location_name="Trough", location_type="container")
        zone = zone_named(db, "Garden")
        user_client.get(f"/yard/zones/{zone['id']}")
        assert bed_named(db, "Trough")["bed_type"] == "container"

    def test_plant_in_an_existing_bed_gets_that_beds_type(self, user_client, db):
        make_entry(user_client, db, "Peas", zone_name="Garden", location_name="Trough", location_type="container")
        zone = zone_named(db, "Garden")
        user_client.get(f"/yard/zones/{zone['id']}")
        # The form hides the type for an existing bed; whatever it submits, the bed's type wins.
        kale = make_entry(user_client, db, "Kale", zone_name="Garden", location_name="trough", location_type="in_ground")
        assert kale["location_type"] == "container"
        chard = make_entry(user_client, db, "Chard", zone_name="Garden", location_name="Trough")
        assert chard["location_type"] == "container"
        user_client.post(f"/garden/{chard['id']}/edit", data={"plant_name": "Chard", "zone_name": "Garden",
                                                               "location_name": "Trough", "location_type": "grow_bag"})
        assert db.one("SELECT location_type FROM garden_entries WHERE id = ?", (chard["id"],))["location_type"] == "container"

    def test_bed_without_a_type_leaves_the_plants_type_alone(self, user_client, db):
        zone = make_zone(user_client, db, "Garden")
        add_bed(user_client, db, zone, "Mystery bed")
        entry = make_entry(user_client, db, "Peas", zone_name="Garden", location_name="Mystery bed", location_type="in_ground")
        assert entry["location_type"] == "in_ground"
        assert bed_named(db, "Mystery bed")["bed_type"] is None, "a bed added on purpose isn't changed by a plant"

    def test_changing_the_beds_type_updates_its_plants(self, user_client, db):
        a = make_entry(user_client, db, "Peas", zone_name="Garden", location_name="Trough", location_type="container")
        other = make_entry(user_client, db, "Kale", zone_name="Garden", location_name="Elsewhere", location_type="in_ground")
        user_client.get(f"/yard/zones/{zone_named(db, 'Garden')['id']}")
        bed = bed_named(db, "Trough")
        user_client.post(f"/yard/beds/{bed['id']}/edit", data={"name": "Trough", "bed_type": "raised_bed"})
        types = {r["id"]: r["location_type"] for r in db.all("SELECT id, location_type FROM garden_entries")}
        assert types == {a["id"]: "raised_bed", other["id"]: "in_ground"}

    def test_older_untyped_bed_takes_its_earliest_plants_type(self, user_client, db):
        make_entry(user_client, db, "Peas", zone_name="Garden", location_name="Trough", location_type="grow_bag")
        make_entry(user_client, db, "Kale", zone_name="Garden", location_name="Trough", location_type="container")
        zone = zone_named(db, "Garden")
        user_client.get(f"/yard/zones/{zone['id']}")
        db.run("UPDATE yard_beds SET bed_type = NULL")  # as created before beds had a type
        db.run("UPDATE garden_entries SET location_type = 'grow_bag' WHERE plant_name = 'Peas'")
        db.run("UPDATE garden_entries SET location_type = 'container' WHERE plant_name = 'Kale'")
        user_client.get(f"/yard/zones/{zone['id']}")
        assert bed_named(db, "Trough")["bed_type"] == "grow_bag"

        # Once someone has edited the bed, a cleared type stays cleared.
        user_client.post(f"/yard/beds/{bed_named(db, 'Trough')['id']}/edit", data={"name": "Trough", "bed_type": ""})
        user_client.get(f"/yard/zones/{zone['id']}")
        assert bed_named(db, "Trough")["bed_type"] is None

    def test_merged_plants_take_the_target_beds_type(self, user_client, db):
        make_entry(user_client, db, "Kale", zone_name="Garden", location_name="Raised bed 1", location_type="raised_bed")
        make_entry(user_client, db, "Peas", zone_name="Garden", location_name="Raised bed 1 - north end", location_type="other")
        user_client.get(f"/yard/zones/{zone_named(db, 'Garden')['id']}")
        user_client.post(f"/yard/beds/{bed_named(db, 'Raised bed 1 - north end')['id']}/merge",
                         data={"target_bed_id": bed_named(db, "Raised bed 1")["id"]})
        assert db.one("SELECT location_type FROM garden_entries WHERE plant_name = 'Peas'")["location_type"] == "raised_bed"

    def test_typed_placeholder_bed_is_still_cleaned_up(self, user_client, db):
        entry = make_entry(user_client, db, "Peas", zone_name="Garden", location_name="Spot name", location_type="container")
        zone = zone_named(db, "Garden")
        user_client.get(f"/yard/zones/{zone['id']}")
        assert bed_named(db, "Spot name")["bed_type"] == "container"
        db.run("UPDATE garden_entries SET location_name = NULL WHERE id = ?", (entry["id"],))
        user_client.get(f"/yard/zones/{zone['id']}")
        assert bed_names(db, zone) == []


class TestMoveOrnamentalBetweenZones:
    def test_move_with_bed_keeps_notes(self, user_client, db):
        front = make_zone(user_client, db, "Front")
        back = make_zone(user_client, db, "Back")
        back_bed = add_bed(user_client, db, back, "Under plum tree")
        yp = add_ornamental(user_client, db, front)
        user_client.post(f"/yard/plants/{yp['id']}/notes", data={"notes": "Bloomed early"})
        user_client.post(f"/yard/plants/{yp['id']}/bed", data={"zone_id": back["id"], "bed_choice": str(back_bed["id"])})
        row = db.one("SELECT zone_id, bed_id FROM yard_plants")
        assert row == {"zone_id": back["id"], "bed_id": back_bed["id"]}
        assert db.one("SELECT yard_plant_id FROM yard_plant_notes")["yard_plant_id"] == yp["id"]
        assert db.one("SELECT item_name FROM activity_log WHERE action = 'yard_plant_moved'")["item_name"] == "Lavender → Back"

    def test_new_bed_is_created_in_the_new_zone(self, user_client, db):
        front = make_zone(user_client, db, "Front")
        back = make_zone(user_client, db, "Back")
        yp = add_ornamental(user_client, db, front)
        user_client.post(f"/yard/plants/{yp['id']}/bed",
                         data={"zone_id": back["id"], "bed_choice": "__new", "new_bed_name": "Window box"})
        bed = bed_named(db, "Window box")
        assert bed["zone_id"] == back["id"]
        assert db.one("SELECT zone_id, bed_id FROM yard_plants") == {"zone_id": back["id"], "bed_id": bed["id"]}

    def test_old_zones_bed_with_new_zone_is_refused(self, user_client, db):
        front = make_zone(user_client, db, "Front")
        back = make_zone(user_client, db, "Back")
        front_bed = add_bed(user_client, db, front, "Front pots")
        yp = add_ornamental(user_client, db, front, bed_choice=str(front_bed["id"]))
        user_client.post(f"/yard/plants/{yp['id']}/bed", data={"zone_id": back["id"], "bed_choice": str(front_bed["id"])})
        assert db.one("SELECT zone_id, bed_id FROM yard_plants") == {"zone_id": front["id"], "bed_id": front_bed["id"]}

    def test_cannot_move_into_someone_elses_zone(self, app, user_client, db):
        front = make_zone(user_client, db, "Front")
        yp = add_ornamental(user_client, db, front)
        stranger = app.test_client()
        signup(stranger, "stranger")
        theirs = make_zone(stranger, db, "Their zone")
        user_client.post(f"/yard/plants/{yp['id']}/bed", data={"zone_id": theirs["id"], "bed_choice": ""})
        assert db.one("SELECT zone_id FROM yard_plants")["zone_id"] == front["id"]

    def test_card_shows_zone_and_bed_as_text(self, user_client, db):
        zone = make_zone(user_client, db, "Front")
        bed = add_bed(user_client, db, zone, "Front pots")
        add_ornamental(user_client, db, zone, "Lavender", bed_choice=str(bed["id"]))
        lib = db.one("SELECT id FROM plants WHERE name = 'Lavender'")
        page = user_client.get(f"/ideas/{lib['id']}").data.decode()
        assert re.search(r'class="pz-value pz-bed-value"[^>]*>Front pots<', page)
        assert f'href="/yard/beds/{bed["id"]}"' in page
        assert re.search(r'class="pz-bed-form stack" hidden', page), "the editor starts closed"


class TestAssistantBedTools:
    def _beds(self, client, db):
        for name, loc in (("Beans", "Beans bed"), ("Peas", "Peas bed"), ("Kale", "Strawberry bed")):
            make_entry(client, db, name, zone_name="Garden", location_name=loc, location_type="raised_bed")
        zone = zone_named(db, "Garden")
        client.get(f"/yard/zones/{zone['id']}")
        beans, peas, straw = (bed_named(db, n) for n in ("Beans bed", "Peas bed", "Strawberry bed"))
        client.post(f"/yard/beds/{beans['id']}/edit", data={"name": "Beans bed", "soil_notes": "Cedar Grove Vegomix"})
        client.post(f"/yard/beds/{peas['id']}/edit", data={"name": "Peas bed", "soil_notes": "Clay loam"})
        return beans, peas, straw

    def _run(self, client, fake_ai, path, tool, **inp):
        from tests.test_ai_actions import reply, tool_call
        fake_ai.script += [reply("", tool_call(tool, **inp), stop="tool_use"), reply("Done.")]
        resp = client.post(path, json={"message": "please"})
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()

    def soil(self, db):
        return {r["name"]: r["soil_notes"] for r in db.all("SELECT name, soil_notes FROM yard_beds")}

    def test_tools_offered_and_every_bed_listed_with_its_id(self, user_client, db, fake_ai):
        beans, peas, straw = self._beds(user_client, db)
        for path in ("/api/home-chat", "/api/garden-chat"):
            user_client.post(path, json={"message": "hi"})
        for call in fake_ai.calls:
            names = {t["name"] for t in call["tools"]}
            assert {"update_beds", "add_bed_note"} <= names
            assert f"ID {straw['id']}: Strawberry bed (zone Garden): Raised bed" in call["system"]
            assert f"ID {beans['id']}: Beans bed (zone Garden)" in call["system"]

    def test_append_soil_to_many_beds_without_duplicating(self, user_client, db, fake_ai):
        beans, peas, straw = self._beds(user_client, db)
        data = self._run(user_client, fake_ai, "/api/home-chat", "update_beds",
                         bed_ids=[beans["id"], peas["id"], straw["id"]], soil_notes="Cedar grove vegomix")
        assert data["changed"] is True
        assert self.soil(db) == {"Beans bed": "Cedar Grove Vegomix",
                                 "Peas bed": "Clay loam; Cedar grove vegomix",
                                 "Strawberry bed": "Cedar grove vegomix"}
        assert "Cedar grove vegomix" in user_client.get(f"/yard/beds/{straw['id']}").data.decode()

    def test_replace_soil_and_set_other_details(self, user_client, db, fake_ai):
        beans, peas, straw = self._beds(user_client, db)
        self._run(user_client, fake_ai, "/api/garden-chat", "update_beds", bed_ids=[peas["id"]],
                  soil_notes="Vegomix", soil_mode="replace", size="4x8 ft", sun_exposure="Full sun", bed_type="container")
        row = db.one("SELECT soil_notes, size, sun_exposure, bed_type FROM yard_beds WHERE id = ?", (peas["id"],))
        assert row == {"soil_notes": "Vegomix", "size": "4x8 ft", "sun_exposure": "Full sun", "bed_type": "container"}
        assert db.one("SELECT location_type FROM garden_entries WHERE plant_name = 'Peas'")["location_type"] == "container"
        assert self.soil(db)["Beans bed"] == "Cedar Grove Vegomix", "beds not named are untouched"

        self._run(user_client, fake_ai, "/api/garden-chat", "update_beds", bed_ids=[peas["id"]], size="")
        assert db.one("SELECT size FROM yard_beds WHERE id = ?", (peas["id"],))["size"] is None

    def test_bad_input_and_other_peoples_beds_are_refused(self, app, user_client, db, fake_ai):
        from tests.test_ai_actions import tool_results
        beans, peas, straw = self._beds(user_client, db)
        stranger = app.test_client()
        signup(stranger, "stranger")
        theirs = add_bed(stranger, db, make_zone(stranger, db, "Theirs"), "Their bed")
        self._run(user_client, fake_ai, "/api/home-chat", "update_beds",
                  bed_ids=[theirs["id"], 999999, beans["id"]], soil_notes="hacked", soil_mode="replace")
        assert db.one("SELECT soil_notes FROM yard_beds WHERE id = ?", (theirs["id"],))["soil_notes"] is None
        assert db.one("SELECT soil_notes FROM yard_beds WHERE id = ?", (beans["id"],))["soil_notes"] == "hacked"
        assert "not found" in " ".join(tool_results(fake_ai.calls[-1]))

        self._run(user_client, fake_ai, "/api/home-chat", "update_beds", bed_ids=[beans["id"]], bed_type="castle")
        assert "bed_type must be one of" in " ".join(tool_results(fake_ai.calls[-1]))
        self._run(user_client, fake_ai, "/api/home-chat", "update_beds", bed_ids=[beans["id"]])
        assert "Nothing to update" in " ".join(tool_results(fake_ai.calls[-1]))

    def test_partner_can_update_shared_beds(self, app, db, fake_ai):
        alice = app.test_client()
        signup(alice, "alice")
        bob = app.test_client()
        signup(bob, "bob")
        alice.post("/settings/share-garden", data={"partner_username": "bob"})
        bob.post("/settings/share-garden", data={"partner_username": "alice"})
        bed = add_bed(alice, db, make_zone(alice, db, "Shared"), "Shared bed")
        self._run(bob, fake_ai, "/api/home-chat", "update_beds", bed_ids=[bed["id"]], soil_notes="Compost")
        assert db.one("SELECT soil_notes FROM yard_beds")["soil_notes"] == "Compost"

    def test_add_note_to_several_beds(self, user_client, db, fake_ai):
        beans, peas, straw = self._beds(user_client, db)
        self._run(user_client, fake_ai, "/api/garden-chat", "add_bed_note",
                  bed_ids=[beans["id"], peas["id"]], note="Added 2in compost", note_date="2026-10-01")
        notes = db.all("SELECT bed_id, note_date, notes FROM yard_bed_notes ORDER BY bed_id")
        assert notes == [{"bed_id": beans["id"], "note_date": "2026-10-01", "notes": "Added 2in compost"},
                         {"bed_id": peas["id"], "note_date": "2026-10-01", "notes": "Added 2in compost"}]
        peas_entry = db.one("SELECT id FROM garden_entries WHERE plant_name = 'Peas'")
        assert "Added 2in compost" in user_client.get(f"/garden/{peas_entry['id']}").data.decode()
        actions = [r["action"] for r in db.all("SELECT action FROM activity_log WHERE action = 'bed_note_added'")]
        assert len(actions) == 2


class TestDiaryOrder:
    def test_zones_come_before_the_ornamental_library(self, user_client, db):
        zone = make_zone(user_client, db)
        add_ornamental(user_client, db, zone)
        page = user_client.get("/export/diary").data.decode()
        assert page.index("<h2>Garden Zones</h2>") < page.index("<h2>Ornamentals — Garden Library</h2>")
        assert page.index("Season</h2>") < page.index("<h2>Garden Zones</h2>")

    def test_pdf_still_renders_with_zones_first(self, user_client, db):
        zone = make_zone(user_client, db)
        add_ornamental(user_client, db, zone)
        resp = user_client.get("/export/diary.pdf")
        assert resp.status_code == 200 and resp.data[:4] == b"%PDF"


class TestBedsBySeason:
    """A bed (and its zone) lists this season's edibles; earlier ones are its history."""

    def _seed(self, user_client, db):
        from tests.test_diary import on
        on(user_client, "2027-04-05")
        old = make_entry(user_client, db, "Zucchini", zone_name="Middle North", location_name="Bed A",
                         planted_date="2026-06-01")
        db.run("UPDATE garden_entries SET done_for_season = 1 WHERE id = ?", (old["id"],))
        older = make_entry(user_client, db, "Bush beans", zone_name="Middle North", location_name="Bed A",
                           planted_date="2025-06-01")
        db.run("UPDATE garden_entries SET done_for_season = 1 WHERE id = ?", (older["id"],))
        make_entry(user_client, db, "Garlic", zone_name="Middle North", location_name="Bed A",
                   planted_date="2026-10-20")                 # overwintering, still growing
        make_entry(user_client, db, "Snap pea", zone_name="Middle North", location_name="Bed A",
                   planted_date="2027-03-01")
        zone = db.one("SELECT * FROM yard_zones WHERE name = 'Middle North'")
        user_client.get(f"/yard/zones/{zone['id']}")  # beds are made from location names here
        bed = db.one("SELECT * FROM yard_beds WHERE zone_id = ? AND lower(name) = 'bed a'", (zone["id"],))
        return zone, bed

    def test_bed_page_shows_this_season_and_history(self, user_client, db):
        zone, bed = self._seed(user_client, db)
        page = user_client.get(f"/yard/beds/{bed['id']}").data.decode()
        current, history = page.split('id="bed-history"')
        assert "Snap pea" in current and "Garlic" in current
        assert "Zucchini" not in current and "Bush beans" not in current
        assert "Zucchini" in history and "Bush beans" in history
        assert history.index(">2026<") < history.index("Zucchini") < history.index(">2025<") < history.index("Bush beans")

    def test_zone_page_and_bed_counts_are_this_season(self, user_client, db):
        zone, bed = self._seed(user_client, db)
        page = user_client.get(f"/yard/zones/{zone['id']}").data.decode()
        current, history = page.split('id="zone-history"')
        assert "Snap pea" in current and "Zucchini" not in current
        assert "Zucchini" in history and "2025" in history
        assert '<span class="bed-chip-count">2</span>' in current

    def test_last_seasons_plants_are_current_in_their_own_season(self, user_client, db):
        from tests.test_diary import on
        zone, bed = self._seed(user_client, db)
        on(user_client, "2026-08-01")
        page = user_client.get(f"/yard/beds/{bed['id']}").data.decode()
        current = page.split('id="bed-history"')[0]
        assert "Zucchini" in current and "Garlic" in current and "Snap pea" not in current

    def test_a_bed_with_only_history_is_not_offered_for_deletion(self, user_client, db):
        from tests.test_diary import on
        zone, bed = self._seed(user_client, db)
        db.run("DELETE FROM garden_entries WHERE plant_name IN ('Snap pea', 'Garlic')")
        page = user_client.get(f"/yard/beds/{bed['id']}").data.decode()
        assert "Nothing planted here this season yet." in page
        assert "Delete bed" not in page and 'id="bed-history"' in page

    def test_another_user_cannot_see_the_history(self, app, user_client, db):
        zone, bed = self._seed(user_client, db)
        other = app.test_client()
        signup(other, "neighbour")
        assert b"Zucchini" not in other.get(f"/yard/beds/{bed['id']}", follow_redirects=True).data
        assert b"Zucchini" not in other.get(f"/yard/zones/{zone['id']}", follow_redirects=True).data
