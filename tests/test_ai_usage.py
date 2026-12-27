"""Token usage of every Claude call is recorded, and the admin view turns it into cost."""

from types import SimpleNamespace

import pytest

from gardenpal.ai_usage import estimate_cost
from tests.conftest import signup
from tests.test_ai_actions import fake_ai, reply, tool_call, usage  # noqa: F401 (fixture)
from tests.test_garden import make_entry


def usage_rows(db):
    return db.all("SELECT * FROM ai_usage_log ORDER BY id")


class TestRecording:
    def test_a_chat_message_is_recorded_against_the_user_and_feature(self, user_client, db, fake_ai):
        fake_ai.script.append(reply("Looks good.", tokens=usage(12000, 250, cache_read_input_tokens=4000)))
        user_client.post("/api/home-chat", json={"message": "How is my garden?"})
        rows = usage_rows(db)
        assert len(rows) == 1
        row = rows[0]
        assert row["user_id"] == user_client.user["id"]
        assert row["feature"] == "home_chat" and row["model"] == "claude-sonnet-5-5"
        assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"]) == (12000, 250, 4000)

    def test_each_round_of_a_tool_loop_is_recorded(self, user_client, db, fake_ai):
        entry = make_entry(user_client, db, "Peas")
        fake_ai.script += [
            reply("", tool_call("set_done_for_season", done=True), stop="tool_use"),
            reply("Done."),
        ]
        user_client.post("/api/entry-chat", json={"message": "peas are finished", "entry_id": entry["id"]})
        assert [r["feature"] for r in usage_rows(db)] == ["entry_chat", "entry_chat"]

    def test_streamed_tips_are_recorded(self, user_client, db, fake_ai):
        make_entry(user_client, db, "Garlic")
        fake_ai.stream_chunks = ['{"title": "Mulch the garlic", "detail": "Straw."}\n']
        user_client.get("/api/garden-tips?stream=1").get_data()
        rows = usage_rows(db)
        assert len(rows) == 1
        assert rows[0]["feature"] == "garden_tips"
        assert (rows[0]["input_tokens"], rows[0]["output_tokens"]) == (2000, 300)

    def test_tips_without_streaming_are_recorded(self, user_client, db, fake_ai):
        make_entry(user_client, db, "Garlic")
        fake_ai.stream_chunks = ['{"title": "Mulch the garlic", "detail": "Straw."}\n']
        user_client.get("/api/garden-tips")
        assert [r["feature"] for r in usage_rows(db)] == ["garden_tips"]

    def test_a_failed_stream_records_nothing_and_still_answers(self, user_client, db, fake_ai):
        make_entry(user_client, db, "Garlic")
        fake_ai.stream_error = RuntimeError("overloaded")
        resp = user_client.get("/api/garden-tips?stream=1")
        assert resp.status_code == 200 and '"type": "done"' in resp.get_data(as_text=True)
        assert usage_rows(db) == []

    def test_a_response_without_usage_is_ignored(self, user_client, db, fake_ai):
        fake_ai.script.append(SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="Hi")]))
        resp = user_client.post("/api/home-chat", json={"message": "Hi"})
        assert resp.status_code == 200
        assert usage_rows(db) == []

    def test_usage_is_kept_per_user(self, app, user_client, db, fake_ai):
        user_client.post("/api/home-chat", json={"message": "Hi"})
        other = app.test_client()
        signup(other, "neighbour")
        other.post("/api/home-chat", json={"message": "Hi"})
        neighbour = db.one("SELECT id FROM users WHERE username = 'neighbour'")["id"]
        assert sorted(r["user_id"] for r in usage_rows(db)) == sorted([user_client.user["id"], neighbour])


class TestCostEstimate:
    def test_list_prices(self):
        assert estimate_cost("claude-sonnet-5-5", 1_000_000, 1_000_000) == pytest.approx(12.0)
        assert estimate_cost("claude-haiku-4-5-20251001", 1_000_000, 0) == pytest.approx(1.0)

    def test_cache_reads_and_writes(self):
        # Reads at 10% of the input price, 5-minute writes at 125%.
        assert estimate_cost("claude-sonnet-5-5", 0, 0, cache_read_tokens=1_000_000) == pytest.approx(0.2)
        assert estimate_cost("claude-sonnet-5-5", 0, 0, cache_write_tokens=1_000_000) == pytest.approx(2.5)

    def test_unknown_model(self):
        assert estimate_cost("some-new-model", 1000, 1000) is None


def make_admin(db, client):
    db.run("UPDATE users SET is_admin = 1 WHERE id = ?", (client.user["id"],))


def add_usage(db, user_id, feature, model, inp, out, logged_at="2026-12-20T10:00:00"):
    db.run(
        "INSERT INTO ai_usage_log (user_id, feature, model, input_tokens, output_tokens, logged_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, feature, model, inp, out, logged_at),
    )


class TestAdminPanel:
    @pytest.fixture(autouse=True)
    def _fixed_now(self, monkeypatch):
        """The panel covers the last 30 days; pin 'now' so seeded dates stay inside it."""
        import gardenpal.web as web
        from datetime import datetime as real_datetime

        class _Now(real_datetime):
            @classmethod
            def utcnow(cls):
                return real_datetime(2026, 12, 27, 12, 0, 0)

        monkeypatch.setattr(web, "datetime", _Now)

    def test_shows_totals_per_user_and_per_feature(self, app, user_client, db):
        make_admin(db, user_client)
        other = app.test_client()
        signup(other, "neighbour")
        me = user_client.user["id"]
        neighbour = db.one("SELECT id FROM users WHERE username = 'neighbour'")["id"]
        add_usage(db, me, "home_chat", "claude-sonnet-5-5", 1_000_000, 100_000)    # $2 + $1 = $3.00
        add_usage(db, neighbour, "garden_tips", "claude-sonnet-5-5", 500_000, 0)   # $1.00
        add_usage(db, me, "home_chat", "claude-sonnet-5-5", 1_000_000, 0,           # outside 30 days
                  logged_at="2026-10-01T10:00:00")
        page = user_client.get("/tools").data.decode()
        assert "AI usage &amp; cost" in page
        assert 'data-stat="ai-total">$4.00' in page
        assert 'data-stat="ai-per-user">$2.00' in page
        assert "gardener" in page and "neighbour" in page
        assert "home chat" in page and "garden tips" in page
        assert "2 calls" in page and "1 call ·" in page and "$3.00 each" in page

    def test_warns_about_models_without_a_price(self, user_client, db):
        make_admin(db, user_client)
        add_usage(db, user_client.user["id"], "home_chat", "claude-new-model", 1000, 1000)
        assert "No price set for claude-new-model" in user_client.get("/tools").data.decode()

    def test_small_costs_per_call_show_in_cents(self, user_client, db):
        make_admin(db, user_client)
        add_usage(db, user_client.user["id"], "home_chat", "claude-sonnet-5-5", 12000, 300)  # $0.027
        assert "2.7¢ each" in user_client.get("/tools").data.decode()

    def test_empty_state(self, user_client, db):
        make_admin(db, user_client)
        assert "No AI calls recorded yet." in user_client.get("/tools").data.decode()

    def test_non_admin_does_not_see_it(self, user_client, db):
        add_usage(db, user_client.user["id"], "home_chat", "claude-sonnet-5-5", 1000, 1000)
        assert "AI usage &amp; cost" not in user_client.get("/tools").data.decode()
