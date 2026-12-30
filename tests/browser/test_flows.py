from datetime import datetime
import io
import re
from urllib.parse import urlparse

import pytest
from PIL import Image

from tests.test_ai_actions import fake_ai, reply, tool_call  # noqa: F401 (fixture)
from tests.test_account import outbox  # noqa: F401 (fixture)
from tests.conftest import signup
from tests.test_garden import AJAX


def seed_entry(page, db, name="Leeks", notes=("Planted out", "Thinned to 6in", "Still harvesting")):
    page.api.post("/garden/new", data={"plant_name": name, "variety": "Autumn Giant",
                                       "planted_date": "2026-06-01", "zone_name": "Middle North"})
    entry = db.one("SELECT * FROM garden_entries WHERE plant_name = ?", (name,))
    for i, text in enumerate(notes):
        page.api.post(f"/garden/{entry['id']}/photos",
                      data={"photo_notes": text, "photo_date": f"2026-0{7 + i}-15"}, headers=AJAX)
    return entry


def growth_entries(page):
    return page.locator("#growth-log-entries > div")


def open_note_form(page):
    """The add-note form starts collapsed behind a button."""
    assert page.locator("#garden-add-note-panel").is_hidden(), "add-note form should start collapsed"
    page.click("#garden-add-note-toggle")
    page.wait_for_selector("#garden-note-input", state="visible")


def note_texts(page):
    """Each growth-log entry's note text (its last non-empty line; WebKit adds a trailing newline)."""
    return [[ln for ln in t.splitlines() if ln.strip()][-1] for t in growth_entries(page).all_inner_texts()]


def test_main_pages_load_without_js_errors(logged_in, db):
    page = logged_in
    entry = seed_entry(page, db)
    page.api.post("/ideas/new", data={"name": "Coneflower", "lookup_status": "draft"})
    plant = db.one("SELECT id FROM plants")
    paths = ["/", "/garden", f"/garden/{entry['id']}", "/garden/new", "/ideas", "/ideas/new",
             f"/ideas/{plant['id']}", "/yard", f"/yard/zones/{entry['zone_id']}", "/tools"]
    for path in paths:
        page.goto(path)
        page.wait_for_load_state("networkidle")
        assert page.js_errors == [], f"{path}: {page.js_errors}"
        assert page.dialogs == [], f"{path}: unexpected alert {page.dialogs}"


def test_add_note_shows_it_without_reload(logged_in, db):
    page = logged_in
    entry = seed_entry(page, db)
    page.goto(f"/garden/{entry['id']}")
    before = growth_entries(page).count()

    open_note_form(page)
    assert page.evaluate("document.activeElement.id") == "garden-note-input", "opening should focus the note field"
    page.fill("#garden-note-input", "Beans & peas <3 with <b>big</b> pods")
    page.wait_for_timeout(500)  # let the delayed focus-scroll run, as with real typing
    with page.expect_response(re.compile(r"/photos$")):
        page.click("#garden-photo-submit-btn")
    page.wait_for_function(f"document.querySelectorAll('#growth-log-entries > div').length > {before}")
    page.wait_for_timeout(600)

    assert page.dialogs == [], "saving showed an alert (e.g. 'Save failed')"
    first = growth_entries(page).first
    assert "Beans & peas <3 with <b>big</b> pods" in first.inner_text()
    assert first.bounding_box()["y"] < page.viewport_size["height"], "new note should be scrolled into view"
    assert page.input_value("#garden-note-input") == ""
    assert page.locator("#garden-add-note-panel").is_hidden(), "form should collapse after saving"
    assert page.locator("#garden-add-note-toggle").is_visible()
    assert page.locator("#garden-photo-loading").is_hidden()
    assert page.locator("#garden-photo-submit-btn").is_enabled()
    assert page.evaluate("window.scrollY") == 0, "the whole page shifted; header would be off-screen"
    assert page.locator(".back-btn").is_visible()

    page.reload()
    assert "Beans & peas <3 with <b>big</b> pods" in growth_entries(page).first.inner_text()


def test_add_photo_note(logged_in, db, tmp_path):
    page = logged_in
    entry = seed_entry(page, db, notes=())
    img = tmp_path / "leaf.png"
    Image.new("RGB", (300, 200), (80, 140, 60)).save(img)
    page.goto(f"/garden/{entry['id']}")

    open_note_form(page)
    page.set_input_files("#garden-photo-input", str(img))
    page.wait_for_selector("#garden-photo-preview:not([hidden])")
    page.click("#garden-photo-submit-btn")
    new_img = page.locator("#growth-log-entries > div img").first
    new_img.wait_for()
    page.wait_for_function("img => img.complete && img.naturalWidth > 0", arg=new_img.element_handle())
    assert page.dialogs == []
    assert page.locator("#garden-photo-preview").is_hidden()


def test_back_button_sticks_flush_under_header(logged_in, db):
    """WebKit offsets sticky elements by the scroll container's padding; a gap let content show through."""
    page = logged_in
    entry = seed_entry(page, db, notes=[f"Note {i}" for i in range(6)])
    page.goto(f"/garden/{entry['id']}")
    page.evaluate("document.querySelector('main').scrollTop = 99999")
    page.wait_for_timeout(200)

    main_top = page.evaluate("document.querySelector('main').getBoundingClientRect().top")
    btn = page.locator(".back-btn").bounding_box()
    assert abs(btn["y"] - main_top) <= 1, f"back button sticks {btn['y'] - main_top:.1f}px below the header"
    hit = page.evaluate(f"document.elementFromPoint(20, {main_top + 2}).closest('.back-btn') !== null")
    assert hit, "page content is visible between the header and the back button"


def test_toggle_done_for_season(logged_in, db):
    page = logged_in
    entry = seed_entry(page, db, notes=())
    page.goto(f"/garden/{entry['id']}")
    with page.expect_response(re.compile(r"/toggle-done$")):
        page.click("#done-season-btn")
    page.wait_for_selector("#done-season-chip", state="visible")
    assert page.locator("#fert-section").is_hidden()
    assert db.one("SELECT done_for_season FROM garden_entries")["done_for_season"] == 1


def test_entry_chat_reports_unconfigured_assistant(logged_in, db):
    page = logged_in
    entry = seed_entry(page, db, notes=())
    page.goto(f"/garden/{entry['id']}")
    page.click("#entry-chat-toggle")
    page.fill("#entry-chat-input", "When should I harvest?")
    page.click("#entry-chat-send")
    page.wait_for_selector("#entry-chat-messages >> text=not configured")
    assert page.locator("#entry-chat-input").is_enabled()


def test_add_edible_through_form(logged_in, db):
    page = logged_in
    page.goto("/garden/new")
    page.fill("input[name=plant_name]", "Sungold tomato")
    with page.expect_navigation():
        page.click("button:has-text('Save to Edibles')")
    assert re.search(r"/garden/\d+$", page.url)
    assert "Sungold tomato" in page.inner_text("h2")


@pytest.mark.parametrize("mode", ["name", "url"])
def test_add_ornamental(logged_in, db, mode):
    page = logged_in
    page.goto("/ideas/new")
    page.click(f".mode-card[data-mode={mode}]")
    field = "#plant-name-input" if mode == "name" else "#url-name-input"
    page.fill(field, "Japanese Anemone")
    page.keyboard.press("Escape")
    with page.expect_navigation(timeout=15000):
        page.click("#save-idea-btn")
    assert re.search(r"/ideas/\d+$", page.url), page.url
    assert db.one("SELECT name FROM plants")["name"] == "Japanese Anemone"


def test_growth_log_form_is_above_notes_and_new_notes_land_in_date_order(logged_in, db):
    page = logged_in
    entry = seed_entry(page, db)  # notes dated Jul 15, Aug 15, Sep 15
    page.goto(f"/garden/{entry['id']}")
    form_y = page.locator("#garden-add-note").bounding_box()["y"]
    assert form_y < growth_entries(page).first.bounding_box()["y"], "add-note form should sit above the notes"

    open_note_form(page)
    page.fill("#garden-note-input", "Backfilled: first true leaves")
    page.fill("input[name=photo_date]", "2026-08-01")
    page.click("#garden-photo-submit-btn")
    page.wait_for_function("document.querySelectorAll('#growth-log-entries > div').length === 4")
    texts = note_texts(page)
    assert texts == ["Still harvesting", "Thinned to 6in", "Backfilled: first true leaves", "Planted out"]

    page.reload()
    assert note_texts(page) == texts


def test_plant_chat_can_mark_done_for_season(logged_in, db, fake_ai):
    page = logged_in
    entry = seed_entry(page, db, notes=())
    fake_ai.script += [reply("", tool_call("set_done_for_season", done=True), stop="tool_use"),
                       reply("Marked your leeks as done for the season.")]
    page.goto(f"/garden/{entry['id']}")
    page.click("#entry-chat-toggle")
    page.fill("#entry-chat-input", "These are finished, I pulled them")
    page.click("#entry-chat-send")
    page.wait_for_selector("#done-season-chip", state="visible")
    assert page.inner_text("#done-season-label") == "Done for the season"
    assert page.locator("#fert-section").is_hidden()
    assert db.one("SELECT done_for_season FROM garden_entries")["done_for_season"] == 1


def test_add_note_cancel_collapses_form(logged_in, db):
    page = logged_in
    entry = seed_entry(page, db, notes=("Planted out",))
    page.goto(f"/garden/{entry['id']}")
    toggle = page.locator("#garden-add-note-toggle")
    assert toggle.is_visible() and "Add a note" in toggle.inner_text()
    open_note_form(page)
    assert toggle.is_hidden()
    page.click("#garden-add-note-cancel")
    assert page.locator("#garden-add-note-panel").is_hidden()
    assert toggle.is_visible()
    assert db.one("SELECT COUNT(*) AS n FROM garden_photos")["n"] == 1


def test_zone_page_filters_plants_by_bed(logged_in, db):
    page = logged_in
    for name, bed in (("Peas", "Peas bed"), ("Snap peas", "Peas bed"), ("Kale", "Brassica bed"), ("Garlic", None)):
        data = {"plant_name": name, "zone_name": "Middle North"}
        if bed:
            data["location_name"] = bed
        page.api.post("/garden/new", data=data)
    zone = db.one("SELECT id FROM yard_zones")
    page.api.post("/yard/plants/new", data={"zone_id": zone["id"], "plant_name": "Lavender"})
    page.goto(f"/yard/zones/{zone['id']}")

    def visible_cards():
        return sorted(t.splitlines()[0].strip() for t in page.locator("article.card:visible h3").all_inner_texts())

    assert visible_cards() == ["Garlic", "Kale", "Lavender", "Peas", "Snap peas"]
    page.click(".bed-chip[data-bed='peas bed']")
    assert visible_cards() == ["Peas", "Snap peas"]
    assert page.locator("#zone-ornamentals").is_hidden(), "ornamentals aren't in beds"
    assert "bed=peas+bed" in page.url or "bed=peas%20bed" in page.url

    page.click(".bed-chip[data-bed='__none']")
    assert visible_cards() == ["Garlic", "Lavender"]

    page.reload()  # the filter survives a reload via the URL
    assert visible_cards() == ["Garlic", "Lavender"]
    page.click(".bed-chip[data-bed='__all']")
    assert len(visible_cards()) == 5


def test_add_bed_then_record_details_and_notes(logged_in, db):
    page = logged_in
    page.api.post("/yard/zones/new", data={"name": "Back deck"})
    zone = db.one("SELECT id FROM yard_zones")
    page.goto(f"/yard/zones/{zone['id']}")
    assert page.locator("#bed-add-form").is_hidden()
    page.click("#bed-add-toggle")
    page.fill("#bed-add-name", "Herb planter")
    with page.expect_navigation():
        page.click("#bed-add-form button[type=submit]")
    assert re.search(r"/yard/beds/\d+$", page.url)

    page.click("#bed-edit-toggle")
    page.fill("input[name=sun_exposure]", "Full sun until 3pm")
    page.fill("textarea[name=soil_notes]", "Potting mix + worm castings")
    with page.expect_navigation():
        page.click("#bed-edit-form button[type=submit]")
    assert "Full sun until 3pm" in page.inner_text("#bed-details")
    assert "worm castings" in page.inner_text("#bed-details")

    assert page.locator("#bed-note-form").is_hidden()
    page.click("#bed-note-toggle")
    page.fill("#bed-note-input", "Top-dressed with compost")
    with page.expect_navigation():
        page.click("#bed-note-form button[type=submit]")
    assert "Top-dressed with compost" in page.inner_text("#bed-notes")

    page.click(".back-btn")
    page.wait_for_url(re.compile(rf"/yard/zones/{zone['id']}$"))
    row = page.locator(".bed-row", has_text="Herb planter")
    assert "Full sun until 3pm" in row.inner_text() and "1 note" in row.inner_text()


def test_edible_form_bed_picker(logged_in, db):
    page = logged_in
    page.api.post("/garden/new", data={"plant_name": "Peas", "zone_name": "Middle North", "location_name": "Pea trellis"})
    zone = db.one("SELECT id FROM yard_zones")
    page.api.post(f"/yard/zones/{zone['id']}/beds", data={"name": "Raised bed 1"})
    bed = db.one("SELECT id FROM yard_beds WHERE name = 'Raised bed 1'")
    page.api.post(f"/yard/beds/{bed['id']}/edit", data={"name": "Raised bed 1", "bed_type": "raised_bed"})

    page.goto("/garden/new")
    assert page.locator("#bed-select").is_hidden(), "no zone yet: free-text location"
    assert page.locator("#loc-name-input").is_visible()
    page.fill("input[name=plant_name]", "Leeks")
    page.click("#zone-name-input")
    page.locator("#zone-name-dropdown li", has_text="Middle North").click()
    assert page.locator("#bed-select").is_visible()
    options = page.locator("#bed-select option").all_inner_texts()
    assert options == ["No bed", "Pea trellis", "Raised bed 1", "+ New bed…"]
    assert page.locator("#loc-name-input").is_hidden()

    type_field = page.locator("#location-type-field")
    assert type_field.is_visible(), "no bed chosen yet: the type can still be set"
    page.select_option("#bed-select", "Raised bed 1")
    assert type_field.is_hidden(), "an existing bed already has its type"
    assert page.input_value("select[name=location_type]") == "raised_bed"
    page.select_option("#bed-select", "__new")
    assert type_field.is_visible(), "a new bed needs a type"
    assert page.locator("#loc-name-dropdown").is_hidden(), "naming a new bed shouldn't suggest existing ones"
    page.select_option("#bed-select", "Pea trellis")
    assert type_field.is_hidden()
    page.select_option("#bed-select", "")
    assert type_field.is_visible()
    page.select_option("#bed-select", "Raised bed 1")
    with page.expect_navigation():
        page.click("button:has-text('Save to Edibles')")
    assert db.one("SELECT location_name FROM garden_entries WHERE plant_name = 'Leeks'")["location_name"] == "Raised bed 1"

    page.goto("/garden/new")
    page.fill("input[name=plant_name]", "Chard")
    page.click("#zone-name-input")
    page.locator("#zone-name-dropdown li", has_text="Middle North").click()
    page.select_option("#bed-select", "__new")
    assert page.locator("#loc-name-input").is_visible()
    page.fill("#loc-name-input", "Chard bed")
    page.select_option("select[name=location_type]", "grow_bag")
    with page.expect_navigation():
        page.click("button:has-text('Save to Edibles')")
    assert db.one("SELECT location_name FROM garden_entries WHERE plant_name = 'Chard'")["location_name"] == "Chard bed"
    page.goto(f"/yard/zones/{zone['id']}")
    assert db.one("SELECT bed_type FROM yard_beds WHERE name = 'Chard bed'")["bed_type"] == "grow_bag"

    entry = db.one("SELECT id FROM garden_entries WHERE plant_name = 'Leeks'")
    page.goto(f"/garden/{entry['id']}/edit")
    assert page.input_value("#bed-select") == "Raised bed 1", "edit form preselects the plant's bed"
    assert page.locator("#location-type-field").is_hidden(), "editing a plant in an existing bed hides the type"

    # Switching to a zone with no beds brings the type field back with the free-text location.
    page.api.post("/yard/zones/new", data={"name": "Empty zone"})
    page.goto(f"/garden/{entry['id']}/edit")
    page.fill("#zone-name-input", "Empty")
    page.locator("#zone-name-dropdown li", has_text="Empty zone").click()
    assert page.locator("#bed-select").is_hidden()
    assert page.locator("#location-type-field").is_visible()


def test_ornamental_zone_card_edits_zone_and_bed_together(logged_in, db):
    page = logged_in
    page.api.post("/yard/zones/new", data={"name": "Front yard"})
    page.api.post("/yard/zones/new", data={"name": "Back yard"})
    front = db.one("SELECT id FROM yard_zones WHERE name = 'Front yard'")
    back = db.one("SELECT id FROM yard_zones WHERE name = 'Back yard'")
    page.api.post(f"/yard/zones/{front['id']}/beds", data={"name": "Front pots"})
    page.api.post(f"/yard/zones/{back['id']}/beds", data={"name": "Under plum tree"})
    page.api.post("/yard/plants/new", data={"zone_id": front["id"], "plant_name": "Lavender"})
    yp = db.one("SELECT id FROM yard_plants")
    page.api.post(f"/yard/plants/{yp['id']}/notes", data={"notes": "Bloomed early"})
    lib = db.one("SELECT id FROM plants WHERE name = 'Lavender'")

    page.goto(f"/ideas/{lib['id']}")
    card = page.locator(".pz-card")
    assert "Front yard" in card.locator(".pz-placement").inner_text()
    assert card.locator(".pz-bed-value").inner_text() == "No bed"
    assert card.locator(".pz-bed-form").is_hidden(), "zone and bed show as text until you tap the pencil"

    # Set a bed in the same zone.
    card.locator(".pz-edit-toggle").click()
    assert card.locator(".pz-placement").is_hidden()
    assert card.locator(".pz-bed-select option").all_inner_texts() == ["No bed", "Front pots", "+ New bed…"]
    card.locator(".pz-bed-select").select_option(label="Front pots")
    with page.expect_navigation():
        card.locator(".pz-bed-form button[type=submit]").click()
    assert page.locator(".pz-card .pz-bed-value").inner_text() == "Front pots"

    # Cancel puts everything back.
    page.locator(".pz-edit-toggle").click()
    page.locator(".pz-zone-select").select_option(label="Back yard")
    page.locator(".pz-edit-cancel").click()
    assert page.locator(".pz-bed-form").is_hidden()
    page.locator(".pz-edit-toggle").click()
    assert page.input_value(".pz-zone-select") == str(front["id"])
    assert page.locator(".pz-bed-select option:checked").inner_text() == "Front pots"

    # Move to another zone: the bed list follows the zone, and notes come along.
    page.locator(".pz-zone-select").select_option(label="Back yard")
    assert page.locator(".pz-bed-select option").all_inner_texts() == ["No bed", "Under plum tree", "+ New bed…"]
    page.locator(".pz-bed-select").select_option(label="Under plum tree")
    with page.expect_navigation():
        page.locator(".pz-bed-form button[type=submit]").click()
    row = db.one("SELECT yp.zone_id, b.name AS bed FROM yard_plants yp LEFT JOIN yard_beds b ON b.id = yp.bed_id")
    assert row == {"zone_id": back["id"], "bed": "Under plum tree"}
    assert "Back yard" in page.locator(".pz-placement").inner_text()
    assert "Bloomed early" in page.locator(".pz-card").inner_text()

    # A new bed from the editor.
    page.locator(".pz-edit-toggle").click()
    page.locator(".pz-bed-select").select_option("__new")
    page.fill(".pz-bed-new input", "Window box")
    with page.expect_navigation():
        page.locator(".pz-bed-form button[type=submit]").click()
    assert page.locator(".pz-card .pz-bed-value").inner_text() == "Window box"


def test_add_ornamental_from_yard_offers_zone_beds(logged_in, db):
    page = logged_in
    page.api.post("/yard/zones/new", data={"name": "Front yard"})
    page.api.post("/yard/zones/new", data={"name": "Back yard"})
    front = db.one("SELECT id FROM yard_zones WHERE name = 'Front yard'")
    back = db.one("SELECT id FROM yard_zones WHERE name = 'Back yard'")
    page.api.post(f"/yard/zones/{front['id']}/beds", data={"name": "Front pots"})

    page.goto(f"/yard/plants/new?zone_id={front['id']}")
    page.wait_for_load_state("networkidle")
    zone_sel = page.locator('#common-fields select[name="zone_id"]')
    if page.locator("#common-fields").is_hidden():
        page.evaluate("document.getElementById('common-fields').hidden = false")
    assert page.locator("#yard-bed-field").is_visible()
    assert page.locator("#yard-bed-select option").all_inner_texts() == ["No bed", "Front pots", "+ New bed…"]
    zone_sel.select_option(str(back["id"]))
    assert page.locator("#yard-bed-select option").all_inner_texts() == ["No bed", "+ New bed…"]
    page.select_option("#yard-bed-select", "__new")
    assert page.locator("#yard-bed-new input").is_visible()


def test_merge_bed_suggests_target_and_spot(logged_in, db):
    page = logged_in
    for name, loc in (("Kale", "Raised bed 1"), ("Peas", "Raised bed 1 - north end"), ("Basil", "Herb pot")):
        page.api.post("/garden/new", data={"plant_name": name, "zone_name": "Garden", "location_name": loc})
    zone = db.one("SELECT id FROM yard_zones")
    page.goto(f"/yard/zones/{zone['id']}")
    page.locator(".bed-row", has_text="north end").click()
    page.wait_for_url(re.compile(r"/yard/beds/\d+$"))

    assert page.locator("#bed-merge-form").is_hidden()
    page.click("#bed-merge-toggle")
    target = page.locator("#bed-merge-target")
    assert target.locator("option:checked").inner_text() == "Raised bed 1", "the bed this name starts with is preselected"
    assert page.input_value("#bed-merge-spot") == "north end"
    target.select_option(label="Herb pot")
    assert page.input_value("#bed-merge-spot") == "Raised bed 1 - north end"
    target.select_option(label="Raised bed 1")
    page.fill("#bed-merge-spot", "north end, by the fence")
    target.select_option(label="Herb pot")
    target.select_option(label="Raised bed 1")
    assert page.input_value("#bed-merge-spot") == "north end, by the fence", "typed text isn't overwritten"

    page.evaluate("window.confirm = () => true")
    with page.expect_navigation():
        page.click("#bed-merge-form button[type=submit]")
    assert page.inner_text("h2") == "Raised bed 1"
    assert "north end, by the fence" in page.locator(".bed-row", has_text="Peas").inner_text()
    row = db.one("SELECT location_name, bed_spot FROM garden_entries WHERE plant_name = 'Peas'")
    assert row == {"location_name": "Raised bed 1", "bed_spot": "north end, by the fence"}
    assert [r["name"] for r in db.all("SELECT name FROM yard_beds ORDER BY name")] == ["Herb pot", "Raised bed 1"]


def test_spot_in_bed_field_on_edible_form(logged_in, db):
    page = logged_in
    page.goto("/garden/new")
    page.fill("input[name=plant_name]", "Garlic")
    page.fill("#loc-name-input", "Long bed")
    page.fill("#bed-spot-input", "south corner")
    with page.expect_navigation():
        page.click("button:has-text('Save to Edibles')")
    assert "south corner" in page.inner_text("#entry-bed-spot")
    entry = db.one("SELECT id FROM garden_entries")
    page.goto(f"/garden/{entry['id']}/edit")
    assert page.input_value("#bed-spot-input") == "south corner"


def test_home_assistant_open_by_default_with_examples(logged_in, db, fake_ai, browser, live_server):
    page = logged_in
    page.goto("/")
    panel, examples = page.locator("#home-chat-panel"), page.locator("#home-chat-examples")
    assert panel.is_visible() and page.locator("#home-chat-input").is_visible(), "the assistant is open on load"
    assert examples.is_visible(), "examples show while nothing has been asked yet"
    assert page.get_attribute("#home-chat-toggle", "aria-expanded") == "true"
    assert page.evaluate("document.activeElement.id") != "home-chat-input", "no keyboard pop-up on load"

    # Collapsing is remembered for this session only.
    page.click("#home-chat-toggle")
    assert panel.is_hidden() and examples.is_visible()
    page.reload()
    assert panel.is_hidden(), "stays collapsed after a reload in the same session"
    other = browser.new_context(base_url=live_server, service_workers="block")
    other_page = other.new_page()
    other_page.goto("/auth/login")
    other_page.fill("input[name=username]", "tester")
    other_page.fill("input[name=password]", "password123")
    other_page.click("button[type=submit]")
    other_page.wait_for_url(lambda url: url.endswith("/"), wait_until="domcontentloaded")
    assert other_page.locator("#home-chat-panel").is_visible(), "a new session starts open again"
    other.close()

    # Once you've asked something, the conversation replaces the examples.
    page.click("#home-chat-toggle")
    fake_ai.script.append(reply("Your garden looks great."))
    page.fill("#home-chat-input", "How is my garden?")
    page.click("#home-chat-send")
    page.wait_for_selector("#home-chat-messages >> text=Your garden looks great.")
    assert examples.is_hidden()
    page.reload()
    assert panel.is_visible() and examples.is_hidden(), "the conversation is still there after a reload"


def _gated_tip_stream(lines, gate):
    """Hand out the first tip line, then wait for the test to open the gate."""
    yield lines[0]
    gate.wait(15)
    yield from lines[1:]


def test_home_tips_appear_one_at_a_time(logged_in, db, fake_ai):
    import threading

    page = logged_in
    page.api.post("/garden/new", data={"plant_name": "Garlic", "planted_date": "2026-10-01"})
    gate = threading.Event()
    fake_ai.stream_chunks = _gated_tip_stream([
        '{"title": "Mulch the garlic", "detail": "Add straw before the first hard freeze."}\n',
        '{"title": "Pull spent tomatoes", "detail": "Compost the vines unless they had blight."}\n',
    ], gate)
    try:
        page.goto("/")
        content = page.locator("#tips-content")
        # The first tip is on screen while the model is still writing the second.
        content.get_by_text("Mulch the garlic").wait_for()
        assert content.get_by_text("New").is_visible()
        assert "of" not in content.inner_text(), "only one tip so far, so no 1-of-n nav yet"
    finally:
        gate.set()
    content.get_by_text("1 of 2").wait_for()
    # Once the batch is saved, the page caches it for the next visit.
    page.wait_for_function("localStorage.getItem('gp_tips_v2')")
    cached = page.evaluate("JSON.parse(localStorage.getItem('gp_tips_v2'))")
    assert [t["title"] for t in cached] == ["Mulch the garlic", "Pull spent tomatoes"]
    page.screenshot(path="test-results/home-tips-streamed.png")

    # The browser reports how long it waited, for the admin view.
    for _ in range(50):
        row = db.one("SELECT client_first_ms, client_total_ms FROM garden_tips_timing")
        if row["client_total_ms"] is not None:
            break
        page.wait_for_timeout(100)
    assert row["client_first_ms"] is not None and row["client_total_ms"] >= row["client_first_ms"]

    # Tapping refresh puts a new tip in front; the earlier ones are still a swipe away.
    fake_ai.stream_chunks = ['{"title": "Sow a cover crop", "detail": "Crimson clover fixes nitrogen."}\n']
    page.click("#tips-refresh-btn")
    content.get_by_text("Sow a cover crop").wait_for()
    content.get_by_text("1 of 3").wait_for()
    page.click("#tips-content button:has-text('→')")
    assert content.get_by_text("Mulch the garlic").is_visible()
    assert not content.get_by_text("New").is_visible(), "older tips lose the New badge"


def test_ask_assistant_about_a_tip(logged_in, db, fake_ai):
    page = logged_in
    page.api.post("/garden/new", data={"plant_name": "Garlic", "planted_date": "2026-10-01"})
    fake_ai.stream_chunks = [
        '{"title": "Mulch the garlic", "detail": "Add straw before the first hard freeze."}\n',
        '{"title": "Pull spent tomatoes", "detail": "Compost the vines unless they had blight."}\n',
    ]
    page.goto("/")
    tips = page.locator("#tips-content")
    tips.get_by_text("1 of 2").wait_for()
    chip, examples = page.locator("#home-chat-tip"), page.locator("#home-chat-examples")

    # Ask about the second tip.
    page.click("#tips-content button:has-text('→')")
    page.click("#tip-ask-btn")
    assert chip.is_visible() and page.inner_text("#home-chat-tip-title") == "Pull spent tomatoes"
    assert examples.is_hidden(), "the rotating examples make way for the tip"
    assert page.evaluate("document.activeElement.id") == "home-chat-input", "ready to type the question"
    assert "this tip" in page.get_attribute("#home-chat-input", "placeholder")
    page.screenshot(path="test-results/tip-ask-chip.png")

    # Changing your mind removes it.
    page.click("#home-chat-tip-clear")
    assert chip.is_hidden() and "this tip" not in page.get_attribute("#home-chat-input", "placeholder")

    # Ask for real.
    page.click("#tip-ask-btn")
    fake_ai.script.append(reply("Bag them if there was any blight."))
    page.fill("#home-chat-input", "What if they had blight?")
    page.click("#home-chat-send")
    page.wait_for_selector("#home-chat-messages >> text=Bag them if there was any blight.")
    sent = fake_ai.calls[-1]["messages"][-1]["content"]
    assert "Pull spent tomatoes" in sent and sent.endswith("What if they had blight?")
    assert chip.is_hidden(), "the tip is used for one question, then cleared"
    assert page.inner_text("#home-chat-messages .home-chat-about") == "About: Pull spent tomatoes"
    page.screenshot(path="test-results/tip-asked.png")

    # The conversation, with the tip label, survives a reload in the same session,
    # and a follow-up still carries the tip to the assistant.
    page.reload()
    page.wait_for_selector("#home-chat-messages .home-chat-about")
    fake_ai.script.append(reply("Yes, burn or bin them."))
    page.fill("#home-chat-input", "Even the roots?")
    page.click("#home-chat-send")
    page.wait_for_selector("#home-chat-messages >> text=Yes, burn or bin them.")
    assert "Pull spent tomatoes" in fake_ai.calls[-1]["messages"][0]["content"]


def test_admin_sees_ai_cost_panel(logged_in, db):
    """The AI usage & cost panel shows on the admin tab and fits a phone screen."""
    page = logged_in
    me = db.one("SELECT id FROM users WHERE username = 'tester'")["id"]
    db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (me,))
    now = datetime.utcnow().isoformat(timespec="seconds")
    for feature, inp, out in [("home_chat", 14000, 400), ("home_chat", 9000, 250), ("garden_tips", 3000, 900)]:
        db.run("INSERT INTO ai_usage_log (user_id, feature, model, input_tokens, output_tokens, logged_at)"
               " VALUES (?, ?, 'claude-sonnet-5-5', ?, ?, ?)", (me, feature, inp, out, now))
    page.goto("/tools")
    page.click("#tab-admin")
    panel = page.locator("#admin-ai-cost")
    panel.scroll_into_view_if_needed()
    assert panel.is_visible()
    assert panel.locator("[data-stat=ai-total]").inner_text() == "$0.07"
    assert "home chat" in panel.inner_text() and "garden tips" in panel.inner_text()
    overflow = panel.evaluate("el => el.scrollWidth - el.clientWidth")
    assert overflow <= 0, f"panel is {overflow}px wider than the screen"
    panel.screenshot(path="test-results/admin-ai-cost.png")
    assert page.js_errors == []


def test_forgot_password_by_email(page, app, db, outbox):
    """Log in page → Forgot password → email link → new password → log in with it."""
    api = app.test_client()
    signup(api, "forgetful")
    db.run("UPDATE users SET email = 'forgetful@example.com' WHERE username = 'forgetful'")
    page.goto("/auth/login")
    page.click("text=Forgot password?")
    page.wait_for_url(lambda url: urlparse(url).path == "/auth/forgot", wait_until="load")
    page.fill("input[name=who]", "forgetful@example.com")
    # WebKit has now and then never shown the "sent" page in CI; say which step stalled.
    try:
        with page.expect_response(lambda r: urlparse(r.url).path == "/auth/forgot"
                                  and r.request.method == "POST", timeout=10000) as sent:
            page.click("button:has-text('Send reset link')")
    except Exception as exc:
        raise AssertionError(f"the reset form was never answered (page at {page.url}): {exc}") from None
    assert sent.value.status == 200, f"reset form answered {sent.value.status}"
    try:
        page.wait_for_selector("#forgot-sent", timeout=10000)
    except Exception:
        raise AssertionError(f"answered 200 but the page at {page.url} shows: "
                             f"{page.inner_text('main')[:300]!r}") from None
    page.screenshot(path="test-results/forgot-sent.png")
    link = re.search(r"/auth/reset/\S+", outbox[0]["text"]).group(0)

    page.goto(link)
    page.fill("input[name=password]", "brand-new-pass")
    page.fill("input[name=confirm_password]", "brand-new-pass")
    page.screenshot(path="test-results/reset-form.png")
    page.click("button:has-text('Save password')")
    page.wait_for_url(lambda url: urlparse(url).path == "/auth/login", wait_until="domcontentloaded")
    assert page.get_by_text("Password updated").is_visible()
    page.fill("input[name=username]", "forgetful")
    page.fill("input[name=password]", "brand-new-pass")
    page.click("button[type=submit]")
    page.wait_for_url(lambda url: urlparse(url).path == "/", wait_until="domcontentloaded")
    assert page.js_errors == [] and page.dialogs == []


def test_location_card_confirm(logged_in, db):
    page = logged_in
    db.run("UPDATE users SET location = 'Leeds, GB' WHERE username = 'tester'")
    page.goto("/")
    card = page.locator("#loc-card")
    assert card.get_by_text("Gardening in Leeds, GB?").is_visible()
    card.screenshot(path="test-results/location-card.png")
    page.click("#loc-card-yes")
    card.wait_for(state="detached")
    page.reload()
    assert page.locator("#loc-card").count() == 0
    assert db.one("SELECT location_confirmed FROM users WHERE username = 'tester'")["location_confirmed"] == 1
    assert page.js_errors == []


def test_location_card_change(logged_in, db):
    page = logged_in
    db.run("UPDATE users SET location = 'Leeds, GB' WHERE username = 'tester'")
    page.goto("/")
    page.click("#loc-card-change")
    assert page.evaluate("document.activeElement.id") == "loc-card-input"
    page.fill("#loc-card-input", "Austin, TX")
    page.locator("#loc-card-form button[type=submit]").click()
    page.locator("#loc-card").wait_for(state="detached")
    row = db.one("SELECT location, location_confirmed FROM users WHERE username = 'tester'")
    assert (row["location"], row["location_confirmed"]) == ("Austin, TX", 1)
    assert page.js_errors == [] and page.dialogs == []


def test_location_card_asks_when_unknown(logged_in, db):
    page = logged_in
    page.goto("/")
    card = page.locator("#loc-card")
    assert card.get_by_text("Where do you garden?").is_visible()
    assert page.locator("#loc-card-form").is_visible()
    page.fill("#loc-card-input", "Portland, OR")
    page.locator("#loc-card-form button[type=submit]").click()
    card.wait_for(state="detached")
    assert db.one("SELECT location FROM users WHERE username = 'tester'")["location"] == "Portland, OR"
    assert page.js_errors == []


def test_privacy_page_and_request(logged_in, db):
    page = logged_in
    page.goto("/tools")
    page.click("#privacy-link")
    page.wait_for_url(lambda url: urlparse(url).path == "/privacy", wait_until="domcontentloaded")
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 0, f"page is {overflow}px wider than the screen"
    page.screenshot(path="test-results/privacy.png", full_page=True)
    page.select_option("select[name=kind]", "export")
    page.fill("input[name=contact_email]", "tester@example.com")
    page.click("#privacy-contact button[type=submit]")
    page.wait_for_selector("#privacy-sent")
    row = db.one("SELECT kind, username, contact_email FROM privacy_requests")
    assert (row["kind"], row["username"], row["contact_email"]) == ("export", "tester", "tester@example.com")
    assert page.js_errors == [] and page.dialogs == []


def test_logged_out_brand_bar_log_in_link_is_a_pill(page):
    """Regression: the button-reset rules stripped the brand bar's Log in link of its pill style."""
    page.goto("/privacy")
    link = page.locator("header .brand-user")
    style = link.evaluate("el => { const s = getComputedStyle(el); return [s.borderTopLeftRadius, s.textTransform, s.fontSize]; }")
    assert style[0] == "999px" and style[1] == "uppercase", style
    assert float(style[2].rstrip("px")) < 13, style
    link.screenshot(path="test-results/brand-login-link.png")


def test_login_screen_create_account_button(page):
    page.goto("/auth/login")
    page.screenshot(path="test-results/login-screen.png")
    btn = page.locator("#create-account-btn")
    box = btn.bounding_box()
    assert box["height"] >= 36 and box["width"] > 250, box  # a full-width button, not a text link
    btn.click()
    page.wait_for_url(lambda url: urlparse(url).path == "/auth/signup", wait_until="domcontentloaded")
    assert page.js_errors == []


def test_settings_button_in_header_is_easy_to_tap(logged_in):
    """Regression: the header's settings link was just the 20px gear icon, too small to tap reliably."""
    page = logged_in
    page.goto("/garden")
    link = page.locator("header a[title=Settings]")
    box = link.bounding_box()
    assert box["width"] >= 44 and box["height"] >= 44, box
    # Nothing sits on top of it, anywhere in its tap area.
    for fx, fy in [(0.5, 0.5), (0.15, 0.5), (0.85, 0.5), (0.5, 0.15), (0.5, 0.85)]:
        covered = page.evaluate(
            "([x, y]) => { const el = document.elementFromPoint(x, y); return el.closest('header a[title=Settings]') ? null : el.outerHTML.slice(0, 120); }",
            [box["x"] + box["width"] * fx, box["y"] + box["height"] * fy])
        assert covered is None, covered
    page.locator("header").screenshot(path="test-results/header-settings.png")
    link.click()
    page.wait_for_url(lambda url: urlparse(url).path == "/tools", wait_until="domcontentloaded")


def test_email_setting_works_like_location(logged_in, db):
    """Email and location use the same display row with Add/Change and an inline form."""
    page = logged_in
    page.goto("/tools")
    for key in ("email", "loc"):
        assert page.locator(f"#{key}-display").get_by_text("Not set").is_visible()
        assert page.inner_text(f"#{key}-change") == "Add"
        assert page.locator(f"#{key}-form").is_hidden()
    page.click("#email-change")
    assert page.evaluate("document.activeElement.id") == "email-input"
    page.fill("#email-input", "tester@example.com")
    page.locator("#email-form button[type=submit]").click()
    page.wait_for_load_state("domcontentloaded")
    assert page.locator("#email-display").get_by_text("tester@example.com").is_visible()
    assert page.inner_text("#email-change") == "Change"
    assert db.one("SELECT email FROM users WHERE username = 'tester'")["email"] == "tester@example.com"
    page.locator("#email-section").screenshot(path="test-results/settings-email.png")
    assert page.js_errors == [] and page.dialogs == []


def test_admin_send_test_email(logged_in, db, outbox):
    page = logged_in
    db.run("UPDATE users SET is_admin = 1 WHERE username = 'tester'")
    page.goto("/tools")
    page.click("#tab-admin")
    page.click("#test-email-btn")
    page.wait_for_selector("text=Test email sent to owner@example.com")
    assert [m["subject"] for m in outbox] == ["GardenPal test email"]
    assert page.js_errors == [] and page.dialogs == []


def test_send_feedback_from_header_with_screenshot(logged_in, db, outbox, tmp_path):
    from PIL import Image
    shot = tmp_path / "shot.png"
    Image.new("RGB", (300, 600), (200, 120, 80)).save(shot)
    page = logged_in
    page.goto("/garden")
    page.screenshot(path="test-results/header-feedback.png", clip={"x": 0, "y": 0, "width": 390, "height": 110})
    page.click("#header-feedback")
    page.wait_for_selector("#feedback-form")
    assert page.is_checked("#fb-kind-bug")
    page.click("label.fb-kind:has(#fb-kind-idea)")
    assert page.text_content("#fb-message-label") == "What would you like?"
    page.fill("#fb-message", "A frost alert would be great")
    page.set_input_files("#fb-screenshot", str(shot))
    page.wait_for_selector("#fb-screenshot-preview:not([hidden])")
    page.fill("#fb-email", "tester@example.com")
    page.evaluate("document.querySelector('.container').scrollTop = 0; window.scrollTo(0, 0)")
    page.screenshot(path="test-results/feedback-form.png")
    page.click("#fb-submit")
    page.wait_for_selector("#feedback-sent")
    r = db.one("SELECT * FROM feedback_reports")
    assert r["kind"] == "idea" and r["page"] == "/garden" and r["screenshot_path"]
    assert r["contact_email"] == "tester@example.com"
    assert r["device"].startswith("browser · screen ")
    assert outbox[0]["reply_to"] == "tester@example.com"
    page.click("text=Done")
    page.wait_for_url("**/garden")
    assert page.js_errors == [] and page.dialogs == []


def test_report_bug_from_settings_and_admin_sees_it(logged_in, db, outbox):
    page = logged_in
    page.goto("/tools")
    page.click("#feedback-bug-btn")
    page.fill("#fb-message", "Tips spinner never stops")
    page.click("#fb-submit")
    page.wait_for_selector("#feedback-sent")
    db.run("UPDATE users SET is_admin = 1 WHERE username = 'tester'")
    page.goto("/tools")
    page.click("#tab-admin")
    item = page.locator("#admin-feedback .feedback-item").first
    assert "Tips spinner never stops" in item.inner_text() and "tester" in item.inner_text()
    page.locator("#admin-feedback").screenshot(path="test-results/admin-feedback.png")
    assert page.js_errors == [] and page.dialogs == []


def test_error_page_report_link(logged_in, app, db, monkeypatch, outbox):
    def boom():
        raise RuntimeError("kaboom")
    monkeypatch.setitem(app.view_functions, "garden_index", boom)
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)
    page = logged_in
    page.goto("/garden")
    page.click("#error-report-link")
    page.wait_for_selector("#fb-error-note")
    assert page.is_checked("#fb-kind-bug")
    page.fill("#fb-message", "Garden page crashed")
    page.click("#fb-submit")
    page.wait_for_selector("#feedback-sent")
    r = db.one("SELECT * FROM feedback_reports")
    assert r["error_id"] and r["page"] == "/garden"
    assert "Error log entry: #" in outbox[0]["text"]


def test_feedback_kind_buttons_are_the_same_height(logged_in):
    page = logged_in
    page.goto("/feedback")
    bug = page.locator("label.fb-kind:has(#fb-kind-bug) span").bounding_box()
    idea = page.locator("label.fb-kind:has(#fb-kind-idea) span").bounding_box()
    assert abs(bug["height"] - idea["height"]) < 1 and abs(bug["y"] - idea["y"]) < 1
    page.locator(".fb-kinds").screenshot(path="test-results/feedback-kinds.png")


def test_admin_clear_reset_log(logged_in, db):
    page = logged_in
    uid = db.one("SELECT id FROM users WHERE username = 'tester'")["id"]
    db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (uid,))
    db.run("INSERT INTO activity_log (user_id, action, item_name, logged_at)"
           " VALUES (?, 'password_reset_request', 'no email on account', '2026-12-27T10:00:00')", (uid,))
    page.goto("/tools")
    page.click("#tab-admin")
    assert "Needs you" in page.inner_text("#admin-account-activity")
    assert page.locator("#admin-tips-timing").count() == 0
    page.evaluate("window.confirm = () => true")
    page.click("#clear-reset-log-btn")
    page.wait_for_selector("text=Cleared 1 password reset entry.")
    assert db.all("SELECT * FROM activity_log WHERE action LIKE 'password%'") == []
    assert page.js_errors == []


def test_home_assistant_examples_sit_below_input_until_chatting(logged_in):
    page = logged_in
    page.goto("/")
    page.wait_for_selector("#home-chat-input")
    # No empty strip or divider above the input before the first message.
    assert page.locator("#home-chat-messages").is_hidden()
    assert page.evaluate("getComputedStyle(document.getElementById('home-chat-input-row')).borderTopStyle") == "none"
    toggle = page.locator("#home-chat-toggle").bounding_box()
    row = page.locator("#home-chat-input-row").bounding_box()
    examples = page.locator("#home-chat-examples").bounding_box()
    assert row["y"] - (toggle["y"] + toggle["height"]) <= 16
    assert examples["y"] >= row["y"] + row["height"] - 1
    page.locator("#home-chat-card").screenshot(path="test-results/home-assistant.png")

    # With a conversation this session the examples go away, even after a reload.
    page.evaluate("""sessionStorage.setItem('home_chat_v1', JSON.stringify(
        {open: true, history: [{role: 'user', content: 'hi'}, {role: 'assistant', content: 'Hello!'}]}))""")
    page.reload()
    page.wait_for_selector("#home-chat-input")
    assert page.locator("#home-chat-examples").is_hidden()
    page.click("#home-chat-toggle")
    assert page.locator("#home-chat-examples").is_hidden()
    assert page.js_errors == []


def test_header_feedback_pill_sits_beside_the_wordmark(logged_in):
    page = logged_in
    page.goto("/garden")
    brand = page.locator(".brand-label").bounding_box()
    pill = page.locator("#header-feedback").bounding_box()
    settings = page.locator(".brand-settings").bounding_box()
    assert pill["x"] > brand["x"] + brand["width"] and pill["x"] + pill["width"] < settings["x"]
    mid = lambda b: b["y"] + b["height"] / 2
    assert abs(mid(pill) - mid(brand)) < 3
    page.click("#header-feedback")
    page.wait_for_selector("#feedback-form")
    assert page.locator("#header-feedback").count() == 0


@pytest.mark.parametrize("path,footer_id", [("/auth/login", "login-footer"), ("/auth/signup", "signup-footer")])
@pytest.mark.parametrize("size", [(320, 568), (390, 844), (430, 932)])
def test_auth_privacy_link_sits_at_the_bottom(page, size, path, footer_id):
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto(path)
    # On a phone too short for the whole form, it's the last thing when scrolled to the end.
    page.evaluate("const c = document.querySelector('.container'); c.scrollTop = c.scrollHeight")
    footer = page.locator(f"#{footer_id}").bounding_box()
    gap = size[1] - (footer["y"] + footer["height"])
    assert 0 <= gap <= 24, f"Privacy link should hug the bottom, {gap}px gap at {size}"
    # Nothing on the page overlaps it, and the form is still above it.
    panel = page.locator(".auth-panel").bounding_box()
    assert panel["y"] + panel["height"] <= footer["y"]
    page.screenshot(path=f"test-results/{footer_id}-{size[0]}x{size[1]}.png")


def test_top_edge_strip_keeps_ios_from_blurring_the_header(logged_in):
    """iOS 26 blurs the top of Home Screen apps unless WebKit finds a fixed, full-width,
    solid box at the top centre. #gp-top-edge is that box; the progress bar rides inside it,
    and it stays above the page but below pop-ups."""
    page = logged_in
    page.goto("/garden")
    hit = page.evaluate("""() => {
        let el = document.elementFromPoint(innerWidth / 2, 4);
        while (el && !['fixed', 'sticky'].includes(getComputedStyle(el).position)) el = el.parentElement;
        if (!el) return null;
        const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
        return {id: el.id, top: r.top, width: r.width, height: r.height, bg: cs.backgroundColor, z: +cs.zIndex};
    }""")
    assert hit and hit["id"] == "gp-top-edge", hit
    assert hit["top"] == 0 and hit["width"] >= 0.9 * (390 - 8) and hit["height"] > 10, hit
    assert hit["bg"] == "rgb(243, 233, 221)", "the page colour, fully opaque"
    assert hit["z"] < 900, "pop-ups and the lightbox cover it"

    # It must not cover the header's buttons.
    strip_bottom = hit["top"] + hit["height"]
    for sel in ("#header-feedback", ".brand-settings", ".brand-label"):
        assert page.locator(sel).bounding_box()["y"] >= strip_bottom, sel

    # The progress bar sits at the very top, inside the strip.
    page.evaluate("""() => { const b = document.getElementById('gp-bar');
        b.style.transition = 'none'; b.style.opacity = '1'; b.style.animation = 'none'; b.style.width = '60%'; }""")
    bar = page.locator("#gp-bar").bounding_box()
    assert bar["y"] <= 1 and bar["height"] >= 3, bar
    assert page.get_attribute('meta[name="apple-mobile-web-app-status-bar-style"]', "content") == "default"
    page.screenshot(path="test-results/top-edge.png", clip={"x": 0, "y": 0, "width": 390, "height": 160})
    assert page.js_errors == []


@pytest.mark.parametrize("path,title", [("/auth/login", "GardenPal"), ("/auth/signup", "Start growing.")])
def test_auth_pages_show_the_name_once(page, path, title):
    page.goto(path)
    assert page.locator("header .brand-label").count() == 0
    assert page.inner_text(".hero-title") == title
    if path == "/auth/signup":
        assert "GardenPal" in page.inner_text(".hero-sub")
    page.screenshot(path=f"test-results/auth-header-{path.rsplit('/', 1)[1]}.png", clip={"x": 0, "y": 0, "width": 390, "height": 300})


def test_other_pages_keep_the_header_wordmark(page):
    page.goto("/auth/forgot")
    assert page.locator("header .brand-label").is_visible()


def test_home_visit_with_fresh_tips_is_quiet(logged_in, db, fake_ai):
    """Going back to Home with tips from the last few days shows them as they were:
    no "refreshing" badge and no new batch."""
    page = logged_in
    page.api.post("/garden/new", data={"plant_name": "Garlic", "planted_date": "2026-10-01"})
    fake_ai.stream_chunks = [
        '{"title": "Mulch the garlic", "detail": "Add straw before the first hard freeze."}\n',
        '{"title": "Pull spent tomatoes", "detail": "Compost the vines unless they had blight."}\n',
    ]
    page.goto("/")
    page.locator("#tips-content").get_by_text("1 of 2").wait_for()
    page.wait_for_function("localStorage.getItem('gp_tips_v2')")
    calls = len(fake_ai.stream_calls)

    page.add_init_script("""window.__badgeShown = false;
        new MutationObserver(() => { const b = document.getElementById('tips-refreshing');
          if (b && !b.hidden) window.__badgeShown = true; })
          .observe(document, {subtree: true, attributes: true, childList: true});""")
    page.goto("/garden")
    with page.expect_response(lambda r: "/api/garden-tips" in r.url):
        page.goto("/")
    page.wait_for_timeout(300)
    assert page.locator("#tips-content").get_by_text("1 of 2").is_visible()
    assert page.evaluate("window.__badgeShown") is False, "no 'refreshing' badge for tips that are still fresh"
    assert len(fake_ai.stream_calls) == calls
    assert page.js_errors == []


def test_new_year_diary_popup_and_past_seasons(logged_in):
    """In the new year, Home offers last season's diary on the first visit of the first two days
    the app is opened; opening it stops the offer. Settings and the diary link to past seasons."""
    import datetime as _dt
    page = logged_in
    page.api.post("/garden/new", data={"plant_name": "Brandywine tomato", "planted_date": "2026-05-10"})

    def open_home_on(day):
        page.clock.set_system_time(_dt.datetime.fromisoformat(day + "T09:00:00"))
        page.goto("/garden")   # sets the local-date cookie the server reads
        page.goto("/")

    dialog = page.locator("#diary-prompt")
    open_home_on("2027-01-02")
    assert dialog.is_visible()
    assert "Your 2026 garden diary is ready" in dialog.inner_text()
    assert "Past seasons" in page.inner_text("#diary-prompt-later-note")
    page.screenshot(path="test-results/diary-new-year-popup.png")
    page.click("#diary-prompt-later")
    assert dialog.count() == 0

    page.reload()
    assert dialog.count() == 0, "once a day"

    open_home_on("2027-01-03")
    with page.expect_popup() as pop:
        page.click("#diary-prompt-open")
    diary = pop.value
    diary.wait_for_load_state()
    assert "Edibles — 2026 Season" in diary.inner_text("body")
    assert dialog.count() == 0, "the pop-up closes when the diary opens"

    # The diary's own year picker switches seasons.
    assert diary.locator("#diary-year").is_visible()
    with diary.expect_navigation():
        diary.select_option("#diary-year", "2027")
    assert "Edibles — 2027 Season" in diary.inner_text("body")
    diary.close()

    open_home_on("2027-01-04")
    assert dialog.count() == 0, "opened once, never again"

    page.goto("/tools")
    link = page.locator("#past-diaries a", has_text="2026")
    assert link.is_visible()
    page.locator("#past-diaries").screenshot(path="test-results/settings-past-diaries.png")
    assert page.js_errors == []


def test_edibles_season_selector_and_bed_history(logged_in, db):
    import datetime as _dt
    page = logged_in
    page.clock.set_system_time(_dt.datetime(2027, 4, 5, 9, 0))
    for name, planted in (("Zucchini", "2026-06-01"), ("Garlic", "2026-10-20"), ("Snap pea", "2027-03-01")):
        page.api.post("/garden/new", data={"plant_name": name, "planted_date": planted,
                                           "zone_name": "Middle North", "location_name": "Bed A"})
    db.run("UPDATE garden_entries SET done_for_season = 1 WHERE plant_name = 'Zucchini'")

    page.goto("/garden")   # sets the local-date cookie
    page.goto("/garden")
    picker = page.locator("#season-year")
    assert picker.is_visible() and picker.input_value() == "2027"
    assert page.get_by_text("Snap pea").first.is_visible() and page.get_by_text("Garlic").first.is_visible()
    assert page.get_by_text("Zucchini").count() == 0
    page.screenshot(path="test-results/edibles-season-picker.png", clip={"x": 0, "y": 0, "width": 390, "height": 330})

    with page.expect_navigation():
        picker.select_option("2026")
    assert "year=2026" in page.url and page.locator("#season-year").input_value() == "2026"
    page.get_by_text("Zucchini").first.click()
    page.wait_for_url("**/garden/*")
    back = page.locator("a.back-btn")
    assert back.get_attribute("href") == "/garden?year=2026"
    back.click()
    page.wait_for_url("**/garden?year=2026")

    zone = db.one("SELECT id FROM yard_zones WHERE name = 'Middle North'")
    page.goto(f"/yard/zones/{zone['id']}")
    assert page.locator("#zone-history").get_by_text("Zucchini").is_visible()
    bed = db.one("SELECT id FROM yard_beds WHERE zone_id = ? AND lower(name) = 'bed a'", (zone["id"],))
    page.goto(f"/yard/beds/{bed['id']}")
    history = page.locator("#bed-history")
    assert history.get_by_text("Zucchini").is_visible() and history.get_by_text("2026").is_visible()
    history.evaluate("el => el.scrollIntoView({block: 'center'})")
    page.screenshot(path="test-results/bed-history.png")
    assert page.js_errors == []


def test_admin_pretend_date_shows_the_new_season(logged_in, db):
    page = logged_in
    db.run("UPDATE users SET is_admin = 1 WHERE username = 'tester'")
    page.api.post("/garden/new", data={"plant_name": "Zucchini", "planted_date": "2026-06-01"})
    page.goto("/tools")
    page.click("#tab-admin")
    page.fill("#pretend-date-input", "2027-01-02")
    page.click("#pretend-date-save")
    page.wait_for_selector("#pretend-banner")
    assert "Jan 2, 2027" in page.inner_text("#pretend-banner")

    page.goto("/")
    assert page.locator("#diary-prompt").is_visible()
    page.screenshot(path="test-results/pretend-date-home.png")
    page.click("#diary-prompt-later")
    page.goto("/garden")
    assert page.locator("#season-year").input_value() == "2027"
    page.screenshot(path="test-results/pretend-date-edibles.png", clip={"x": 0, "y": 0, "width": 390, "height": 420})

    page.click("#pretend-off")
    page.wait_for_selector("text=Back to today's date.")
    assert page.locator("#pretend-banner").count() == 0
    assert "/garden" in page.url and page.locator("#season-year").count() == 0
    assert page.js_errors == []


def test_season_wrapup_and_plant_again(logged_in, db):
    import datetime as _dt
    page = logged_in
    for name, planted in (("Zucchini", "2026-06-01"), ("Garlic", "2026-10-20"), ("Rhubarb", "2025-04-01")):
        page.api.post("/garden/new", data={"plant_name": name, "planted_date": planted})
    page.clock.set_system_time(_dt.datetime(2027, 1, 4, 9, 0))
    page.goto("/garden")   # sets the local-date cookie
    page.goto("/")
    close = page.locator("#diary-prompt-later")
    if close.count():
        close.click()
    card = page.locator("#wrapup-card")
    assert card.is_visible() and "Wrap up your 2026 garden" in card.inner_text()
    card.screenshot(path="test-results/wrapup-card.png")

    page.click("#wrapup-open")
    page.wait_for_url("**/garden/wrap-up")
    finished, staying = page.locator("#wrapup-finished"), page.locator("#wrapup-staying")
    assert "Zucchini" in finished.inner_text()
    assert "Garlic" in staying.inner_text() and "Rhubarb" in staying.inner_text()
    row = finished.locator(".wrap-row").first
    assert row.locator(".plant-again-note-input").is_hidden()
    row.locator(".plant-again-choice-no").click()
    assert row.locator(".plant-again-note-input").is_visible()
    row.locator(".plant-again-note-input").fill("Too much zucchini")
    page.screenshot(path="test-results/wrapup-page.png", full_page=True)
    staying.screenshot(path="test-results/wrapup-staying.png")
    page.click("#wrapup-save")
    page.wait_for_selector("text=Marked 1 done for the season. 2 kept growing into 2027.")
    assert page.locator("#wrapup-card").count() == 0

    # On a plant's page, the question comes after marking it done there.
    garlic = db.one("SELECT id FROM garden_entries WHERE plant_name = 'Garlic'")
    page.goto(f"/garden/{garlic['id']}")
    panel = page.locator("#plant-again-panel")
    assert panel.is_hidden()
    page.click("#done-season-btn")
    panel.wait_for(state="visible")
    panel.locator(".plant-again-choice-yes").click()
    page.fill("#plant-again-note", "Huge bulbs")
    panel.screenshot(path="test-results/plant-again-panel.png")
    with page.expect_navigation():
        page.click("#plant-again-save")
    assert page.get_by_text("Would plant again: Yes — Huge bulbs").first.is_visible()
    assert page.js_errors == []


def test_fall_wrapup_card(logged_in, db):
    import datetime as _dt
    page = logged_in
    page.api.post("/garden/new", data={"plant_name": "Zucchini", "planted_date": "2026-06-01"})
    page.api.post("/garden/new", data={"plant_name": "Gooseberries", "planted_date": "2025-04-01"})
    page.clock.set_system_time(_dt.datetime(2026, 10, 20, 9, 0))
    page.goto("/garden")   # sets the local-date cookie
    page.goto("/")
    if page.locator("#diary-prompt-later").count():      # the 2025 plant offers the 2025 diary first
        page.click("#diary-prompt-later")
    card = page.locator("#wrapup-card")
    assert card.is_visible() and "Wrapping up your 2026 garden?" in card.inner_text()
    card.screenshot(path="test-results/wrapup-card-fall.png")
    page.click("#wrapup-open")
    page.wait_for_url("**/garden/wrap-up")
    assert "Zucchini" in page.locator("#wrapup-finished").inner_text()
    assert "Gooseberries" in page.locator("#wrapup-staying").inner_text()
    page.click("#wrapup-save")
    page.wait_for_selector("text=Marked 1 done for the season. 1 still growing.")
    assert page.locator("#wrapup-card").count() == 0
    assert page.js_errors == []
