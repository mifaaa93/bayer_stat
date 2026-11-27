from datetime import date, datetime
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from db import (
    bind_group, init_db, load_group_context, mark_report_sent, open_db,
    report_already_sent,
)
from scheduled_reports import (
    KIND_WEEKLY, bound_report_targets, deliver_report, format_weekly_markdown,
    last_complete_week, md_escape, next_weekly_run, previous_week, rule_advice,
    run_weekly, unique_group_destinations,
)
from settings import TIMEZONE


def test_last_complete_week_is_previous_iso_week():
    assert last_complete_week(date(2026, 11, 26)) == (date(2026, 11, 16), date(2026, 11, 22))
    assert last_complete_week(date(2026, 11, 23)) == (date(2026, 11, 16), date(2026, 11, 22))
    assert last_complete_week(date(2026, 11, 24)) == (date(2026, 11, 16), date(2026, 11, 22))
    assert previous_week(date(2026, 11, 16)) == (date(2026, 11, 9), date(2026, 11, 15))


def test_next_weekly_run_is_monday_morning():
    before = datetime(2026, 11, 23, 10, 0, tzinfo=TIMEZONE)
    assert next_weekly_run(before) == datetime(2026, 11, 23, 11, 0, tzinfo=TIMEZONE)
    after = datetime(2026, 11, 23, 11, 0, tzinfo=TIMEZONE)
    assert next_weekly_run(after) == datetime(2026, 11, 30, 11, 0, tzinfo=TIMEZONE)


def test_bound_report_targets_are_unique_and_expand_all_buyers(monkeypatch):
    monkeypatch.setattr(
        "scheduled_reports.mysql_stats.connection",
        Mock(side_effect=RuntimeError("no mysql")),
    )
    groups = [
        {"buyer_id": "5", "buyer_name": "NEW_Anastacia", "title": "A", "chat_id": -1},
        {"buyer_id": "5", "buyer_name": "NEW_Anastacia", "title": "A2", "chat_id": -2},
        {"buyer_id": "1", "buyer_name": "NEW_Pavel", "title": "P", "chat_id": -3},
        {"buyer_id": "*", "buyer_name": "Все", "title": "All", "chat_id": -4},
    ]
    targets = bound_report_targets(groups)
    by_id = {item["buyer_id"]: item for item in targets}
    assert set(by_id) == {"1", "5"}
    assert len(by_id["5"]["groups"]) == 3
    assert len(by_id["1"]["groups"]) == 2


def test_rule_advice_flags_drop_and_idle_spend():
    snapshot = {
        "has_data": True,
        "overview": {
            "funnel": "new",
            "totals": {"starts": 40, "spend": 200},
            "report_checks": {"duplicate_rows": 2, "duplicate_examples": []},
        },
        "previous_overview": {
            "funnel": "new",
            "totals": {"starts": 100, "spend": 100},
        },
        "creatives_by_starts": {
            "rows": [{"creative_name": "Dead", "spend": 50, "starts": 0}],
        },
        "creatives_by_cost": {"rows": []},
    }
    steps = rule_advice(snapshot)
    joined = " ".join(steps)
    assert "просели" in joined
    assert "Dead" in joined
    assert "дубли" in joined


def test_format_weekly_markdown_keeps_bots_and_chatter_apart():
    snapshot = {
        "buyer_id": "5",
        "buyer_name": "NEW_Anastacia",
        "has_data": True,
        "period": {"from": "2026-11-16", "to": "2026-11-22"},
        "previous": {"from": "2026-11-09", "to": "2026-11-15"},
        "overview": {
            "funnel": "new",
            "block_titles": {"totals": "Боты", "chatter_report": "Chatter"},
            "totals": {"spend": 10, "starts": 20, "subs": 5},
            "chatter": {"chats": 8, "regs": 3, "ftd": 1},
            "report_checks": None,
        },
        "previous_overview": {
            "funnel": "new",
            "totals": {"spend": 8, "starts": 15, "subs": 4},
            "chatter": {"chats": 6, "regs": 2, "ftd": 0},
        },
        "creatives_by_starts": {"rows": [
            {"creative_name": "C1_test", "starts": 10, "spend": 4, "cost_starts": 0.4},
        ]},
        "creatives_by_cost": {"rows": []},
        "anomalies_starts": {"changes": []},
    }
    text = format_weekly_markdown(snapshot, ["Проверь C1_test"], [
        {"title": "Ads", "topic_title": "General — вся группа"},
    ])
    assert "Недельный отчёт" in text
    assert "NEW_Anastacia" in text
    assert "**Боты:**" in text
    assert "**Chatter:**" in text
    assert "реги 3" in text
    assert "старты: 15 → 20" in text
    assert "C1_test" in text
    assert "Проверь C1_test" in text


def test_md_escape_keeps_underscores_and_fences_markup():
    assert md_escape("NEW_Anastacia") == "NEW_Anastacia"
    assert md_escape("a*b[c\\d") == r"a\*b\[c\\d"
    assert md_escape(None) == ""


def test_deliver_report_edits_stub_with_rich_markdown():
    bot = Mock()
    bot.send_message.return_value = SimpleNamespace(message_id=42)
    deliver_report(bot, 480055341, "**Итог**\nNEW_Anastacia")
    bot.send_message.assert_called_once()
    kwargs = bot.edit_message_text.call_args
    assert kwargs.args[0] is None
    assert kwargs.args[1] == 480055341
    assert kwargs.args[2] == 42
    rich = kwargs.kwargs["rich_message"]
    assert rich.markdown == "**Итог**\nNEW_Anastacia"


def test_unique_group_destinations_drop_duplicate_chats():
    groups = [
        {"chat_id": -1, "topic_id": None, "title": "A"},
        {"chat_id": -1, "topic_id": None, "title": "A copy"},
        {"chat_id": -2, "topic_id": 7, "title": "B"},
        {"chat_id": -2, "topic_id": 8, "title": "B other topic"},
    ]
    dests = unique_group_destinations(groups)
    assert [(item["chat_id"], item["topic_id"]) for item in dests] == [
        (-1, None), (-2, 7), (-2, 8),
    ]


def test_run_weekly_skips_already_sent_and_sends_once(monkeypatch):
    with TemporaryDirectory() as folder:
        path = str(Path(folder) / "bot.sqlite3")
        monkeypatch.setattr("scheduled_reports.DATABASE", path)
        with closing(open_db(path)) as conn:
            init_db(conn)
            bind_group(conn, -100, "Group", None, "5", "NEW_Anastacia")
            first, last = last_complete_week(date(2026, 11, 26))
        sent = []

        def fake_snapshot(analyst, *_args):
            return {
                "kind": KIND_WEEKLY,
                "buyer_id": analyst.buyer_id,
                "buyer_name": analyst.buyer_name,
                "has_data": True,
                "period": {"from": str(first), "to": str(last)},
                "previous": {"from": "2026-11-09", "to": "2026-11-15"},
                "overview": {"funnel": "new", "totals": {"starts": 1}, "report_checks": None},
                "previous_overview": {"funnel": "new", "totals": {"starts": 1}},
                "creatives_by_starts": {"rows": []},
                "creatives_by_cost": {"rows": []},
                "anomalies_starts": {"changes": []},
            }

        monkeypatch.setattr("scheduled_reports._make_analyst", lambda *_: SimpleNamespace(
            buyer_id="5", buyer_name="NEW_Anastacia",
        ))
        monkeypatch.setattr("scheduled_reports.build_weekly_snapshot", fake_snapshot)
        monkeypatch.setattr("scheduled_reports.llm_advice", lambda *_: ["Смотри топ"])
        monkeypatch.setattr(
            "scheduled_reports.deliver_report",
            lambda bot, chat_id, text, thread_id=None: (
                sent.append((chat_id, text, thread_id)) or abs(int(chat_id))
            ),
        )
        monkeypatch.setattr(
            "scheduled_reports.last_complete_week",
            lambda today=None: (first, last),
        )
        bot = Mock()
        assert run_weekly(bot, force=False) == 1
        assert run_weekly(bot, force=False) == 0
        assert run_weekly(bot, force=True) == 1
        assert sent[0][0] == -100
        assert "NEW_Anastacia" in sent[0][1]
        with closing(open_db(path)) as conn:
            assert report_already_sent(conn, KIND_WEEKLY, "5", str(first), str(last))
            mark_report_sent(conn, KIND_WEEKLY, "5", str(first), str(last))


def test_run_weekly_one_snapshot_two_groups_and_stores_context(monkeypatch):
    with TemporaryDirectory() as folder:
        path = str(Path(folder) / "bot.sqlite3")
        monkeypatch.setattr("scheduled_reports.DATABASE", path)
        with closing(open_db(path)) as conn:
            init_db(conn)
            bind_group(conn, -100, "Group A", None, "5", "NEW_Anastacia")
            bind_group(conn, -200, "Group B", None, "5", "NEW_Anastacia", 12, "Ads")
            first, last = last_complete_week(date(2026, 11, 26))
        snapshots = []

        def fake_snapshot(analyst, *_args):
            snapshots.append(analyst.buyer_id)
            return {
                "kind": KIND_WEEKLY,
                "buyer_id": analyst.buyer_id,
                "buyer_name": analyst.buyer_name,
                "has_data": True,
                "period": {"from": str(first), "to": str(last)},
                "previous": {"from": "2026-11-09", "to": "2026-11-15"},
                "overview": {"funnel": "new", "totals": {"starts": 9}, "report_checks": None},
                "previous_overview": {"funnel": "new", "totals": {"starts": 8}},
                "creatives_by_starts": {"rows": []},
                "creatives_by_cost": {"rows": []},
                "anomalies_starts": {"changes": []},
            }

        monkeypatch.setattr("scheduled_reports._make_analyst", lambda *_: SimpleNamespace(
            buyer_id="5", buyer_name="NEW_Anastacia",
        ))
        monkeypatch.setattr("scheduled_reports.build_weekly_snapshot", fake_snapshot)
        monkeypatch.setattr("scheduled_reports.llm_advice", lambda *_: ["Смотри топ"])
        monkeypatch.setattr(
            "scheduled_reports.last_complete_week",
            lambda today=None: (first, last),
        )
        bot = Mock()
        bot.send_message.side_effect = (
            lambda chat_id, *_args, **_kwargs: SimpleNamespace(message_id=abs(int(chat_id)))
        )
        assert run_weekly(bot, force=True) == 2
        assert snapshots == ["5"]
        chats = [call.args[0] for call in bot.send_message.call_args_list]
        assert set(chats) == {-100, -200}
        thread_ids = [
            call.kwargs.get("message_thread_id")
            for call in bot.send_message.call_args_list
        ]
        assert 12 in thread_ids
        with closing(open_db(path)) as conn:
            first_ctx = load_group_context(conn, -100, None, 10**9)
            second_ctx = load_group_context(conn, -200, 12, 10**9)
        assert first_ctx and "Недельный отчёт" in first_ctx[-1]["content"]
        assert second_ctx and "Недельный отчёт" in second_ctx[-1]["content"]
        assert first_ctx[-1]["role"] == "assistant"
