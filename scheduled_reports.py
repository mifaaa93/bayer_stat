"""Weekly buyer reports: MySQL snapshot first, then a short LLM advice section."""

from __future__ import annotations

import html
import json
import logging
import os
import re
import threading
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from typing import Any

from telebot import types

import mysql_stats
from ai_analysis import Analyst, RICH_ANSWER_LIMIT
from db import (
    init_db, list_all_groups, mark_report_sent, open_db, record_group_message,
    report_already_sent,
)
from settings import (
    DATABASE, SCHEDULED_REPORT_CHAT_ID, TIMEZONE, WEEKLY_REPORT_HOUR,
)

log = logging.getLogger("scheduled-reports")

KIND_WEEKLY = "weekly"
REPORT_CONTEXT_LIMIT = 8000
_CREATIVE_FIELDS = (
    "creative_name", "starts", "subs", "spend", "regs", "ftd",
    "cost_starts", "cost_subs", "spend_incomplete",
)
_TOTAL_FIELDS = (
    "spend", "starts", "subs", "regs", "ftd", "chats",
    "cost_starts", "cost_subs", "cost_regs", "cost_ftd",
    "conversion_starts_to_subs", "conversion_regs_to_ftd",
    "spend_incomplete",
)
_ADVICE_PROMPT = """\
Ты пишешь блок «Что делать дальше» для недельного отчёта байера.
Используй только числа из JSON. Новые цифры не выдумывай.
Воронки new и old не складывай. Боты и Chatter не складывай.
Не советуй отключать креатив из-за одного дня или из-за расхода без стартов в тот же день.
Мало FTD (<5) — не делай выводов по конверсии.
Старты при нулевом budget — долетевший трафик, не «бесплатный масштаб».
Ответ: 4–8 коротких пунктов Markdown на русском, без преамбулы и без заголовка.
Если данных мало — так и скажи, без рекомендаций «на всякий случай»."""


def last_complete_week(today: date | None = None) -> tuple[date, date]:
    """Previous finished ISO week (Monday–Sunday) before the week of today."""
    day = today or datetime.now(TIMEZONE).date()
    this_monday = day - timedelta(days=day.weekday())
    last_monday = this_monday - timedelta(days=7)
    last_sunday = this_monday - timedelta(days=1)
    return last_monday, last_sunday


def previous_week(first: date) -> tuple[date, date]:
    prev_monday = first - timedelta(days=7)
    return prev_monday, first - timedelta(days=1)


def next_weekly_run(now: datetime | None = None) -> datetime:
    moment = now or datetime.now(TIMEZONE)
    hour = WEEKLY_REPORT_HOUR
    days_ahead = (0 - moment.weekday()) % 7
    run = (moment + timedelta(days=days_ahead)).replace(
        hour=hour, minute=0, second=0, microsecond=0,
    )
    if run <= moment:
        run += timedelta(days=7)
    return run


# InputRichMessage markdown: keep underscores in names, fence * [ \ so they
# cannot close **bold** or start a link.
_MD_ESCAPE = str.maketrans({
    "\\": "\\\\",
    "*": "\\*",
    "[": "\\[",
})


def md_escape(value: Any) -> str:
    if value is None:
        return ""
    return str(value).translate(_MD_ESCAPE)


def _to_html(text: str) -> str:
    escaped = html.escape(text, quote=False)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    return re.sub(r"^## (.+)$", r"<b>\1</b>", escaped, flags=re.MULTILINE)


def _num(value: Any) -> str:
    if value is None:
        return "нет данных"
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, float):
        if value != value:
            return "нет данных"
        if abs(value - round(value)) < 1e-9:
            return f"{int(round(value))}"
        text = f"{value:.2f}".rstrip("0").rstrip(".")
        return text.replace(".", ",")
    return str(value)


def _pct(before: Any, after: Any) -> str | None:
    try:
        before_n = float(before)
        after_n = float(after)
    except (TypeError, ValueError):
        return None
    if before_n == 0:
        return None
    change = (after_n - before_n) / before_n * 100
    sign = "+" if change > 0 else ""
    return f"{sign}{change:.0f}%"


def _pick(payload: dict | None, keys: tuple[str, ...]) -> dict:
    payload = payload or {}
    return {key: payload.get(key) for key in keys if key in payload}


def _compact_creatives(payload: dict | None, limit: int = 12) -> dict:
    payload = payload or {}
    if payload.get("funnel") == "both":
        return {
            "funnel": "both",
            "has_data": payload.get("has_data"),
            "new_funnel": _compact_creatives(payload.get("new_funnel") or {}, limit),
            "old_funnel": _compact_creatives(payload.get("old_funnel") or {}, limit),
        }
    rows = []
    for row in payload.get("rows") or []:
        item = _pick(row, _CREATIVE_FIELDS)
        name = str(item.get("creative_name") or "")
        if name in mysql_stats.PLACEHOLDER_CREATIVES:
            continue
        rows.append(item)
        if len(rows) >= limit:
            break
    return {
        "has_data": bool(payload.get("has_data") and rows),
        "rows": rows,
        "matching_rows": payload.get("matching_rows"),
        "truncated": bool(payload.get("truncated")),
    }


def _compact_checks(payload: dict | None) -> dict | None:
    if not payload:
        return None
    checks = payload.get("report_checks") or {}
    duplicates = checks.get("duplicate_rows") or {}
    events = checks.get("events_without_budget") or {}
    conflicts = checks.get("conflicting_budgets") or {}
    compact = {
        "duplicate_rows": duplicates.get("rows") or 0,
        "duplicate_examples": (duplicates.get("examples") or [])[:3],
        "events_without_budget_rows": events.get("rows") or 0,
        "events_without_budget_starts": events.get("starts") or 0,
        "conflicting_budget_rows": conflicts.get("rows") or 0,
    }
    if not any(compact[key] for key in (
        "duplicate_rows", "events_without_budget_rows", "conflicting_budget_rows",
    )):
        return None
    return compact


def _compact_overview(payload: dict | None) -> dict:
    payload = payload or {}
    if payload.get("error"):
        return {"has_data": False, "error": payload["error"]}
    if payload.get("funnel") == "both":
        return {
            "funnel": "both",
            "has_data": payload.get("has_data"),
            "note": payload.get("note"),
            "new_funnel": _compact_overview(payload.get("new_funnel") or {}),
            "old_funnel": _compact_overview(payload.get("old_funnel") or {}),
        }
    chatter = payload.get("chatter_report") or {}
    return {
        "has_data": bool(payload.get("has_data")),
        "funnel": payload.get("funnel") or "new",
        "platform": payload.get("platform"),
        "block_titles": payload.get("block_titles") or {},
        "totals": _pick(payload.get("totals") or {}, _TOTAL_FIELDS),
        "creative_count": payload.get("creative_count"),
        "chatter": _pick((chatter.get("totals") or {}), _TOTAL_FIELDS) or None,
        "report_checks": _compact_checks(payload),
        "error": payload.get("error"),
    }


def _compact_anomalies(payload: dict | None, limit: int = 8) -> dict:
    payload = payload or {}
    if payload.get("funnel") == "both":
        return {
            "funnel": "both",
            "has_data": payload.get("has_data"),
            "new_funnel": _compact_anomalies(payload.get("new_funnel") or {}, limit),
            "old_funnel": _compact_anomalies(payload.get("old_funnel") or {}, limit),
        }
    changes = list(payload.get("changes") or [])[:limit]
    return {
        "has_data": bool(payload.get("has_data") and changes),
        "metric": payload.get("metric"),
        "changes": changes,
    }


def _funnel_parts(payload: dict) -> list[tuple[str, dict]]:
    if payload.get("funnel") == "both":
        return [
            ("Новая воронка", payload.get("new_funnel") or {}),
            ("Старая воронка (Farm)", payload.get("old_funnel") or {}),
        ]
    label = "Новая воронка" if payload.get("funnel") != "old" else "Старая воронка"
    return [(label, payload)]


def bound_report_targets(groups: list[dict]) -> list[dict]:
    """One report per bound buyer. All-buyers groups expand to Pavel and Anastacia."""
    targets: dict[str, dict] = {}
    all_buyer_groups = [group for group in groups if group.get("buyer_id") == "*"]
    for group in groups:
        buyer_id = str(group.get("buyer_id") or "")
        if not buyer_id or buyer_id == "*":
            continue
        item = targets.setdefault(buyer_id, {
            "buyer_id": buyer_id,
            "buyer_name": group.get("buyer_name") or buyer_id,
            "groups": [],
        })
        item["groups"].append(group)
    if all_buyer_groups:
        names = {"1": "NEW_Pavel", "5": "NEW_Anastacia"}
        try:
            with mysql_stats.connection() as conn:
                for buyer_id in mysql_stats.SELECTABLE_IDS:
                    found = mysql_stats.buyer(conn, buyer_id)
                    if found:
                        names[buyer_id] = found.get("name") or names.get(buyer_id, buyer_id)
        except Exception:
            log.exception("Could not resolve names for all-buyers groups")
        for buyer_id in mysql_stats.SELECTABLE_IDS:
            item = targets.setdefault(buyer_id, {
                "buyer_id": buyer_id,
                "buyer_name": names.get(buyer_id, buyer_id),
                "groups": [],
            })
            item["groups"].extend(all_buyer_groups)
    return list(targets.values())


def unique_group_destinations(groups: list[dict]) -> list[dict]:
    seen: set[tuple] = set()
    result = []
    for group in groups:
        key = (group.get("chat_id"), group.get("topic_id"))
        if key in seen or group.get("chat_id") is None:
            continue
        seen.add(key)
        result.append(group)
    return result


def _make_analyst(buyer_id: str, buyer_name: str) -> Analyst:
    analyst = Analyst(
        buyer_id, buyer_name,
        os.environ["OPENAI_API_KEY"],
        os.environ.get("OPENAI_MODEL", "gpt-5.6-sol"),
        os.getenv("OPENAI_BASE_URL", "https://ru.cheapvibecode.ru/v1"),
        reasoning_effort="medium",
    )
    analyst._question = (
        "недельная сводка воронка чаты регистрации FTD креативы рекомендации"
    )
    return analyst


def build_weekly_snapshot(analyst: Analyst, first: date, last: date,
                          prev_first: date, prev_last: date) -> dict:
    period = {"from": str(first), "to": str(last)}
    previous = {"from": str(prev_first), "to": str(prev_last)}
    overview = analyst.call_tool("get_overview", {
        "date_from": str(first), "date_to": str(last),
    })
    previous_overview = analyst.call_tool("get_overview", {
        "date_from": str(prev_first), "date_to": str(prev_last),
    })
    creatives = analyst.call_tool("list_creatives", {
        "date_from": str(first), "date_to": str(last),
        "sort_by": "starts", "order": "desc", "limit": 12,
    })
    costly = analyst.call_tool("list_creatives", {
        "date_from": str(first), "date_to": str(last),
        "sort_by": "cost_starts", "order": "desc", "limit": 8,
    })
    anomalies_starts = analyst.call_tool("find_anomalies", {
        "first_from": str(prev_first), "first_to": str(prev_last),
        "second_from": str(first), "second_to": str(last),
        "metric": "starts", "min_baseline": 10, "limit": 8,
    })
    anomalies_spend = analyst.call_tool("find_anomalies", {
        "first_from": str(prev_first), "first_to": str(prev_last),
        "second_from": str(first), "second_to": str(last),
        "metric": "spend", "min_baseline": 20, "limit": 8,
    })
    has_data = bool(
        (isinstance(overview, dict) and overview.get("has_data"))
        or (isinstance(previous_overview, dict) and previous_overview.get("has_data"))
    )
    return {
        "kind": KIND_WEEKLY,
        "buyer_id": analyst.buyer_id,
        "buyer_name": analyst.buyer_name,
        "period": period,
        "previous": previous,
        "has_data": has_data,
        "overview": _compact_overview(overview),
        "previous_overview": _compact_overview(previous_overview),
        "creatives_by_starts": _compact_creatives(creatives),
        "creatives_by_cost": _compact_creatives(costly, limit=8),
        "anomalies_starts": _compact_anomalies(anomalies_starts),
        "anomalies_spend": _compact_anomalies(anomalies_spend),
    }


def rule_advice(snapshot: dict) -> list[str]:
    steps: list[str] = []
    for label, current in _funnel_parts(snapshot.get("overview") or {}):
        previous_parts = dict(_funnel_parts(snapshot.get("previous_overview") or {}))
        previous = previous_parts.get(label) or {}
        prefix = f"{label}: " if snapshot.get("overview", {}).get("funnel") == "both" else ""
        now_totals = current.get("totals") or {}
        prev_totals = previous.get("totals") or {}
        starts_now = now_totals.get("starts")
        starts_prev = prev_totals.get("starts")
        spend_now = now_totals.get("spend")
        spend_prev = prev_totals.get("spend")
        change = _pct(starts_prev, starts_now)
        if (
            starts_prev is not None and starts_now is not None
            and starts_prev >= 20 and change and change.startswith("-")
            and abs(float(change.strip("%+"))) >= 40
        ):
            steps.append(
                f"{prefix}старты { _num(starts_prev) } → { _num(starts_now) } "
                f"({change}) к прошлой неделе. Разбери, какие креативы просели."
            )
        if (
            spend_now is not None and spend_prev is not None
            and starts_now is not None and starts_prev is not None
            and spend_prev > 0 and starts_now < starts_prev
            and spend_now > spend_prev * 1.3
        ):
            steps.append(
                f"{prefix}расход вырос ({_num(spend_prev)} → {_num(spend_now)}), "
                f"старты нет. Проверь бюджет на слабых связках."
            )
        checks = current.get("report_checks") or {}
        if checks.get("duplicate_rows"):
            steps.append(
                f"{prefix}в отчёте дубли: {checks['duplicate_rows']} строк. "
                "Их не суммировали — исправь в исходном файле."
            )
        if (checks.get("events_without_budget_starts") or 0) >= 20:
            steps.append(
                f"{prefix}старты без budget: {_num(checks['events_without_budget_starts'])}. "
                "Это долетевший трафик, не масштаб."
            )
        chatter = current.get("chatter") or {}
        if chatter and (chatter.get("ftd") or 0) < 5 and (chatter.get("regs") or 0) >= 15:
            steps.append(
                f"{prefix}в Chatter мало FTD ({_num(chatter.get('ftd'))}) при "
                f"{_num(chatter.get('regs'))} регистрациях. Выводов по конверсии не делай, "
                "посмотри качество чатов."
            )
    for label, pack in _funnel_parts(snapshot.get("creatives_by_starts") or {}):
        prefix = f"{label}: " if (snapshot.get("creatives_by_starts") or {}).get("funnel") == "both" else ""
        idle = [
            row for row in pack.get("rows") or []
            if (row.get("spend") or 0) > 0 and not (row.get("starts") or 0)
            and not row.get("spend_incomplete")
        ]
        for row in idle[:3]:
            steps.append(
                f"{prefix}«{row['creative_name']}»: расход {_num(row.get('spend'))} "
                "и 0 стартов за неделю. Кандидат на паузу, если это не лаг постбеков."
            )
    for label, pack in _funnel_parts(snapshot.get("creatives_by_cost") or {}):
        prefix = f"{label}: " if (snapshot.get("creatives_by_cost") or {}).get("funnel") == "both" else ""
        priced = [
            row for row in pack.get("rows") or []
            if row.get("cost_starts") is not None
            and (row.get("starts") or 0) >= 15
            and not row.get("spend_incomplete")
        ]
        if len(priced) >= 2:
            median = sorted(row["cost_starts"] for row in priced)[len(priced) // 2]
            for row in priced:
                if row["cost_starts"] >= median * 1.8:
                    steps.append(
                        f"{prefix}«{row['creative_name']}»: цена старта "
                        f"{_num(row['cost_starts'])} при {_num(row.get('starts'))} стартах "
                        "— заметно дороже остальных, приглуши или сузь."
                    )
                    break
    if not steps:
        if snapshot.get("has_data"):
            steps.append(
                "Резких красных флагов по правилам нет. "
                "Смотри топ креативов и держи расход на тех, кто держит старты."
            )
        else:
            steps.append("За эту неделю данных нет. Проверь, ехал ли трафик и заполнен ли отчёт.")
    return steps[:8]


def _metric_line(title: str, totals: dict, keys: tuple[str, ...]) -> str:
    parts = [f"{label} {_num(totals.get(key))}" for key, label in (
        ("spend", "расход"),
        ("starts", "старты"),
        ("subs", "подписки"),
        ("chats", "чаты"),
        ("regs", "реги"),
        ("ftd", "FTD"),
        ("cost_starts", "цена старта"),
    ) if key in keys and key in totals]
    return f"- **{title}:** " + ", ".join(parts) if parts else f"- **{title}:** нет данных"


def _change_line(current: dict, previous: dict, key: str, label: str) -> str | None:
    left = (previous.get("totals") or {}).get(key)
    right = (current.get("totals") or {}).get(key)
    if left is None and right is None:
        return None
    change = _pct(left, right)
    suffix = f" ({change})" if change else ""
    return f"- {label}: {_num(left)} → {_num(right)}{suffix}"


def _render_creatives(title: str, pack: dict) -> list[str]:
    lines = [f"**{title}**"]
    rows = pack.get("rows") or []
    if not rows:
        lines.append("- нет строк")
        return lines
    for row in rows[:8]:
        bits = [md_escape(row.get("creative_name") or "без имени")]
        if row.get("starts") is not None:
            bits.append(f"старты {_num(row.get('starts'))}")
        if row.get("spend") is not None:
            bits.append(f"расход {_num(row.get('spend'))}")
        if row.get("cost_starts") is not None:
            bits.append(f"цена старта {_num(row.get('cost_starts'))}")
        lines.append("- " + ", ".join(bits))
    return lines


def _render_anomalies(title: str, pack: dict) -> list[str]:
    lines = [f"**{title}**"]
    changes = pack.get("changes") or []
    if not changes:
        lines.append("- резких изменений с достаточным базисом нет")
        return lines
    for item in changes[:6]:
        lines.append(
            f"- {md_escape(item.get('creative_name'))}: {_num(item.get('before'))} → "
            f"{_num(item.get('after'))} ({_num(item.get('percent_change'))}%)"
        )
    return lines


def format_weekly_markdown(snapshot: dict, advice: list[str], groups: list[dict]) -> str:
    period = snapshot["period"]
    previous = snapshot["previous"]
    group_bits = []
    for group in groups:
        title = md_escape(group.get("title") or str(group.get("chat_id")))
        topic = md_escape(group.get("topic_title") or "")
        group_bits.append(f"{title}" + (f" / {topic}" if topic else ""))
    lines = [
        "**Недельный отчёт**",
        f"Байер: {md_escape(snapshot['buyer_name'])} (id {md_escape(snapshot['buyer_id'])})",
        f"Неделя: {period['from']} — {period['to']}",
        f"Сравнение: {previous['from']} — {previous['to']}",
    ]
    if group_bits:
        lines.append("Группы: " + "; ".join(group_bits))
    lines.append("")
    if not snapshot.get("has_data"):
        lines.append("За эту неделю статистики нет.")
        if advice:
            lines.append("")
            lines.append("**Что делать дальше**")
            lines.extend(f"- {md_escape(item)}" for item in advice)
        return "\n".join(lines)

    for label, current in _funnel_parts(snapshot.get("overview") or {}):
        previous_parts = dict(_funnel_parts(snapshot.get("previous_overview") or {}))
        prev = previous_parts.get(label) or {}
        titles = current.get("block_titles") or {}
        bots_title = titles.get("totals") or "Итог"
        lines.append(f"## {label}")
        lines.append("")
        lines.append("**Итог**")
        bots_keys = ("spend", "starts", "subs", "cost_starts")
        chatter = current.get("chatter")
        if chatter:
            lines.append(_metric_line(bots_title, current.get("totals") or {}, bots_keys))
            lines.append(_metric_line(
                titles.get("chatter_report") or "Chatter",
                chatter, ("chats", "regs", "ftd"),
            ))
        elif titles.get("totals") == "Chatter":
            lines.append(_metric_line(
                "Chatter", current.get("totals") or {},
                ("spend", "starts", "subs", "regs", "ftd", "cost_starts"),
            ))
        else:
            lines.append(_metric_line(
                bots_title, current.get("totals") or {},
                ("spend", "starts", "subs", "cost_starts"),
            ))
        lines.append("")
        lines.append("**К прошлой неделе**")
        for key, caption in (
            ("starts", "старты"), ("subs", "подписки"), ("spend", "расход"),
        ):
            item = _change_line(current, prev, key, caption)
            if item:
                lines.append(item)
        chatter_prev = prev.get("chatter") or {}
        if chatter:
            for key, caption in (("chats", "чаты"), ("regs", "реги"), ("ftd", "FTD")):
                left, right = chatter_prev.get(key), chatter.get(key)
                if left is None and right is None:
                    continue
                change = _pct(left, right)
                suffix = f" ({change})" if change else ""
                lines.append(f"- {caption}: {_num(left)} → {_num(right)}{suffix}")
        lines.append("")

    for label, pack in _funnel_parts(snapshot.get("creatives_by_starts") or {}):
        heading = "Креативы по стартам"
        if (snapshot.get("creatives_by_starts") or {}).get("funnel") == "both":
            heading = f"{label}: креативы по стартам"
        lines.extend(_render_creatives(heading, pack))
        lines.append("")
    for label, pack in _funnel_parts(snapshot.get("creatives_by_cost") or {}):
        heading = "Самые дорогие по цене старта"
        if (snapshot.get("creatives_by_cost") or {}).get("funnel") == "both":
            heading = f"{label}: дорогие по цене старта"
        lines.extend(_render_creatives(heading, pack))
        lines.append("")
    for label, pack in _funnel_parts(snapshot.get("anomalies_starts") or {}):
        heading = "Аномалии по стартам vs прошлая неделя"
        if (snapshot.get("anomalies_starts") or {}).get("funnel") == "both":
            heading = f"{label}: аномалии по стартам"
        lines.extend(_render_anomalies(heading, pack))
        lines.append("")

    checks_lines = []
    for label, current in _funnel_parts(snapshot.get("overview") or {}):
        checks = current.get("report_checks") or {}
        if not checks:
            continue
        prefix = f"{label}: " if (snapshot.get("overview") or {}).get("funnel") == "both" else ""
        if checks.get("duplicate_rows"):
            checks_lines.append(
                f"- {prefix}дубли {checks['duplicate_rows']} (в сумме одна строка на день)"
            )
            for example in checks.get("duplicate_examples") or []:
                checks_lines.append(
                    f"  — {md_escape(example.get('stat_date'))} "
                    f"{md_escape(example.get('creative_name'))} "
                    f"оставлен {_num(example.get('spend_kept'))}"
                )
        if checks.get("events_without_budget_rows"):
            checks_lines.append(
                f"- {prefix}старты без budget: {checks['events_without_budget_rows']} строк, "
                f"{_num(checks.get('events_without_budget_starts'))} стартов"
            )
        if checks.get("conflicting_budget_rows"):
            checks_lines.append(
                f"- {prefix}конфликт budget: {checks['conflicting_budget_rows']} строк"
            )
    lines.append("**Проверка отчёта**")
    if checks_lines:
        lines.extend(checks_lines)
    else:
        lines.append("- явных дублей и конфликтов budget нет")
    lines.append("")
    lines.append("**Что делать дальше**")
    lines.extend(f"- {md_escape(item)}" for item in advice)
    text = "\n".join(lines).strip()
    return text[:RICH_ANSWER_LIMIT]


def llm_advice(analyst: Analyst, snapshot: dict, steps: list[str]) -> list[str]:
    payload = {
        "buyer": snapshot.get("buyer_name"),
        "period": snapshot.get("period"),
        "previous": snapshot.get("previous"),
        "overview": snapshot.get("overview"),
        "creatives_by_starts": snapshot.get("creatives_by_starts"),
        "creatives_by_cost": snapshot.get("creatives_by_cost"),
        "anomalies_starts": snapshot.get("anomalies_starts"),
        "rule_hints": steps,
    }
    messages = [
        {"role": "system", "content": _ADVICE_PROMPT},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)[:20000]},
    ]
    response = analyst._request(messages, tools=False)
    text = (response.json()["choices"][0]["message"].get("content") or "").strip()
    bullets = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(("- ", "* ", "• ")):
            line = line[2:].strip()
        elif len(line) > 2 and line[0].isdigit() and line[1] in ".)":
            line = line[2:].strip()
        if line:
            bullets.append(line)
    return bullets[:8] or steps


def deliver_report(bot, chat_id: int, text: str,
                   thread_id: int | None = None) -> int | None:
    """Same rich markdown path as group answers: send a stub, then edit it."""
    text = (text or "")[:RICH_ANSWER_LIMIT]
    send_kwargs = {}
    if thread_id is not None and int(thread_id) > 1:
        send_kwargs["message_thread_id"] = int(thread_id)
    placeholder = None
    try:
        placeholder = bot.send_message(chat_id, "Формирую отчёт…", **send_kwargs)
        bot.edit_message_text(
            None, chat_id, placeholder.message_id,
            rich_message=types.InputRichMessage(markdown=text),
        )
        return placeholder.message_id
    except Exception:
        log.warning("Rich weekly report failed, trying HTML", exc_info=True)
    if placeholder is not None:
        try:
            bot.edit_message_text(
                _to_html(text), chat_id, placeholder.message_id, parse_mode="HTML",
            )
            return placeholder.message_id
        except Exception:
            log.warning("HTML weekly report edit failed, sending plain", exc_info=True)
            try:
                bot.edit_message_text(
                    text[:4090], chat_id, placeholder.message_id, parse_mode=None,
                )
                return placeholder.message_id
            except Exception:
                log.warning("Plain weekly report edit failed", exc_info=True)
    sent = bot.send_message(chat_id, text[:4090], parse_mode=None, **send_kwargs)
    return getattr(sent, "message_id", None)


def _record_report(chat_id: int, message_id: int | None,
                   thread_id: int | None, text: str) -> None:
    if not message_id:
        return
    with closing(open_db(DATABASE)) as conn:
        record_group_message(
            conn, chat_id, message_id, thread_id or 1,
            "assistant", "bot", text, content_limit=REPORT_CONTEXT_LIMIT,
        )


def _send_to_groups(bot, groups: list[dict], text: str) -> int:
    delivered = 0
    for group in unique_group_destinations(groups):
        chat_id = int(group["chat_id"])
        thread_id = group.get("topic_id")
        try:
            message_id = deliver_report(bot, chat_id, text, thread_id=thread_id)
            _record_report(chat_id, message_id, thread_id, text)
            delivered += 1
            log.info(
                "Weekly report posted chat_id=%s topic_id=%s message_id=%s",
                chat_id, thread_id, message_id,
            )
        except Exception:
            log.exception(
                "Weekly report delivery failed chat_id=%s topic_id=%s",
                chat_id, thread_id,
            )
    return delivered


def run_weekly(bot, force: bool = False, chat_id: int | None = None) -> int:
    first, last = last_complete_week()
    prev_first, prev_last = previous_week(first)
    preview_id = chat_id
    with closing(open_db(DATABASE)) as conn:
        init_db(conn)
        groups = list_all_groups(conn)
    targets = bound_report_targets(groups)
    sent = 0
    log.info(
        "Weekly report start targets=%s period=%s..%s preview=%s force=%s",
        len(targets), first, last, preview_id, force,
    )
    if not targets:
        dest = preview_id or SCHEDULED_REPORT_CHAT_ID
        deliver_report(
            bot, dest,
            "Недельный отчёт: нет привязанных групп, слать нечего.",
        )
        return 0
    for target in targets:
        buyer_id = target["buyer_id"]
        destinations = unique_group_destinations(target["groups"])
        with closing(open_db(DATABASE)) as conn:
            if not force and report_already_sent(
                conn, KIND_WEEKLY, buyer_id, str(first), str(last),
            ):
                log.info("Weekly report already sent buyer_id=%s period=%s", buyer_id, first)
                continue
        try:
            analyst = _make_analyst(buyer_id, target["buyer_name"])
            snapshot = build_weekly_snapshot(
                analyst, first, last, prev_first, prev_last,
            )
            snapshot["groups"] = [
                {
                    "title": group.get("title"),
                    "chat_id": group.get("chat_id"),
                    "topic_title": group.get("topic_title"),
                }
                for group in destinations
            ]
            steps = rule_advice(snapshot)
            try:
                advice = llm_advice(analyst, snapshot, steps)
            except Exception:
                log.exception("Weekly LLM advice failed buyer_id=%s", buyer_id)
                advice = steps
            text = format_weekly_markdown(snapshot, advice, destinations)
            posted = _send_to_groups(bot, destinations, text)
            if preview_id and all(int(group["chat_id"]) != int(preview_id)
                                  for group in destinations):
                try:
                    deliver_report(bot, preview_id, text)
                except Exception:
                    log.exception("Weekly preview delivery failed chat_id=%s", preview_id)
            with closing(open_db(DATABASE)) as conn:
                mark_report_sent(conn, KIND_WEEKLY, buyer_id, str(first), str(last))
            sent += posted
            log.info(
                "Weekly report ready buyer_id=%s chars=%s groups=%s",
                buyer_id, len(text), posted,
            )
        except Exception:
            log.exception("Weekly report failed buyer_id=%s", buyer_id)
            dest = preview_id or SCHEDULED_REPORT_CHAT_ID
            try:
                deliver_report(
                    bot, dest,
                    f"Недельный отчёт для {target['buyer_name']} (id {buyer_id}) "
                    f"за {first} — {last} не собрался. Смотри лог.",
                )
            except Exception:
                log.exception("Could not send weekly failure note")
    return sent


def start_weekly_scheduler(bot) -> None:
    thread = threading.Thread(
        target=_weekly_loop, args=(bot,), name="weekly-report", daemon=True,
    )
    thread.start()
    log.info("Weekly report scheduler started next=%s", next_weekly_run().isoformat())


def _weekly_loop(bot) -> None:
    while True:
        target = next_weekly_run()
        log.info("Weekly report sleeping until %s", target.isoformat())
        while datetime.now(TIMEZONE) < target:
            remaining = (target - datetime.now(TIMEZONE)).total_seconds()
            time.sleep(min(60.0, max(1.0, remaining)))
        try:
            run_weekly(bot, force=False)
        except Exception:
            log.exception("Weekly scheduler run failed")
        time.sleep(70)


def main() -> None:
    from settings import configure_logging
    import telebot

    configure_logging()
    bot = telebot.TeleBot(os.environ["TELEGRAM_BOT_TOKEN"], parse_mode=None)
    count = run_weekly(bot, force=True)
    log.info("Weekly report CLI done sent=%s", count)


if __name__ == "__main__":
    main()
