"""AI service layer — route orchestration, prompt building, LLM calling, fallback.

DD-TASK-003: AI service boundary refactoring.
DD-TASK-006: privacy-safe fallback logging.
"""

import json
import logging
import math
import html
from dataclasses import dataclass
from datetime import date, timedelta

from app.extensions import db
from app.ai.prompt_templates import (
    recommendation_prompt,
    parse_habit_messages,
    PARSE_HABIT_TOOLS,
    report_prompt,
)
from app.models import Habit, Record
from app.services.statistics_service import get_habit_stats, get_todo_stats
from app.utils.constants import FREQUENCY_CHOICES, TIME_PERIOD_CHOICES, ICON_CHOICES

_log = logging.getLogger(__name__)


# ── Validation constants ─────────────────────────────────────────

_VALID_FREQUENCIES = frozenset(v for v, _ in FREQUENCY_CHOICES if v)
_VALID_TIME_PERIODS = frozenset(v for v, _ in TIME_PERIOD_CHOICES if v)
_VALID_ICONS = frozenset(v for v, _ in ICON_CHOICES)
_ALLOWED_FIELDS = frozenset(["habit_name", "frequency", "time_period", "icon", "note"])


class ToolValidationError(ValueError):
    """Tool arguments failed server-side validation."""


def validate_habit_fields(result: object) -> dict:
    """Validate and normalize an LLM-parsed habit dict.

    Returns a clean dict containing only whitelisted fields.
    Raises ``ToolValidationError`` for missing required fields,
    invalid enum values, or wrong types.
    """
    if not isinstance(result, dict):
        raise ToolValidationError("Tool result must be a dict")

    clean = {k: v for k, v in result.items() if k in _ALLOWED_FIELDS}

    if "habit_name" not in clean:
        raise ToolValidationError("habit_name is required")
    hn = clean["habit_name"]
    if not isinstance(hn, str):
        raise ToolValidationError("habit_name must be a string")
    hn = hn.strip()
    if not hn:
        raise ToolValidationError("habit_name is required")
    if len(hn) > 64:
        raise ToolValidationError("habit_name is too long (max 64)")
    clean["habit_name"] = hn

    if "frequency" not in clean:
        raise ToolValidationError("frequency is required")
    freq = clean["frequency"]
    if not isinstance(freq, str):
        raise ToolValidationError("frequency must be a string")
    if freq not in _VALID_FREQUENCIES:
        raise ToolValidationError(f"Invalid frequency: {freq}")
    clean["frequency"] = freq

    if "time_period" not in clean:
        raise ToolValidationError("time_period is required")
    tp = clean["time_period"]
    if not isinstance(tp, str):
        raise ToolValidationError("time_period must be a string")
    if tp not in _VALID_TIME_PERIODS:
        raise ToolValidationError(f"Invalid time_period: {tp}")
    clean["time_period"] = tp

    if "icon" in clean:
        ic = clean["icon"]
        if not isinstance(ic, str):
            raise ToolValidationError("icon must be a string")
        if len(ic) > 32:
            raise ToolValidationError("icon is too long (max 32)")
        if ic not in _VALID_ICONS:
            raise ToolValidationError(f"Invalid icon: {ic}")

    if "note" in clean:
        nt = clean["note"]
        if not isinstance(nt, str):
            raise ToolValidationError("note must be a string")
        if len(nt) > 1024:
            raise ToolValidationError("note is too long (max 1024)")

    return clean


# ── Private helpers ───────────────────────────────────────────────


def _parse_json_list(raw: str) -> list[object] | None:
    """Extract a JSON array from LLM output (handles markdown fences)."""
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        text = text.rsplit("```", 1)[0]
    text = text.strip()
    try:
        result = json.loads(text)
        if isinstance(result, list):
            return result
    except json.JSONDecodeError:
        pass
    return None


def _build_vector_fallback(goal: str, candidates: list[dict]) -> list[dict]:
    """Build the fallback suggestion list from vector-store candidates."""
    return [
        {"name": t["name"], "frequency": t["frequency"],
         "time_period": t["time_period"], "icon": t["icon"],
         "reason": f"Recommended based on your goal: {goal}"}
        for t in candidates
    ]


def _fallback_report(stats: dict) -> str:
    """Generate a plain statistical report when LLM is unavailable."""
    return (
        f"## Weekly Report\n\n"
        f"**Period:** {stats['period']}\n\n"
        f"### Summary\n"
        f"- Habits tracked: {stats['total_habits']}\n"
        f"- Total check-ins: {stats['total_checkins']}\n"
        f"- Completion rate: {stats['completion_rate']:.1f}%\n"
        f"- Best streak: {stats['streak']} days\n"
        f"- Missed days: {stats['missed_days']}\n"
        f"- Top habit: {stats['top_habit']}\n\n"
        "> \U0001f4a1 Configure `LLM_API_KEY` to get AI-powered analysis and suggestions."
    )


# ── RAG threshold ────────────────────────────────────────────────
_RAG_MIN_COSINE_SCORE = 0.25
# ─────────────────────────────────────────────────────────────────


# ── Public use-case functions ────────────────────────────────────


def recommend_habits(goal: str, llm, vector_store) -> tuple[list[object], str]:
    """RAG-powered habit recommendation."""
    if not isinstance(goal, str):
        raise ValueError("Goal must be a string")
    if not goal.strip():
        return [], "vector"

    candidates = vector_store.search(goal, k=5)

    if not candidates:
        _log.info("ai.recommend.fallback reason=no_candidates source=vector candidate_count=0")
        return [], "vector"

    top_score = candidates[0].get("score") if candidates else None

    if not isinstance(top_score, (int, float)):
        _log.info("ai.recommend.fallback reason=bad_score_type source=vector candidate_count=%d", len(candidates))
        return [], "vector"

    top_score = float(top_score)

    if not math.isfinite(top_score):
        _log.info("ai.recommend.fallback reason=bad_score_value source=vector candidate_count=%d", len(candidates))
        return [], "vector"

    if top_score < _RAG_MIN_COSINE_SCORE:
        _log.info("ai.recommend.fallback reason=below_threshold source=vector candidate_count=%d top_score=%.3f", len(candidates), top_score)
        return [], "vector"

    if not llm.available:
        _log.info("ai.recommend.fallback reason=llm_unavailable source=vector candidate_count=%d", len(candidates))
        return _build_vector_fallback(goal, candidates), "vector"

    try:
        messages = recommendation_prompt(goal, candidates)
        raw = llm.chat(messages, temperature=0.7)
        suggestions = _parse_json_list(raw)
        if suggestions:
            _log.info("ai.recommend.completed source=llm candidate_count=%d", len(candidates))
            return suggestions, "llm"
    except Exception as exc:
        _log.info("ai.recommend.fallback reason=llm_exception error_type=%s source=vector candidate_count=%d", type(exc).__name__, len(candidates))
        pass

    _log.info("ai.recommend.fallback reason=invalid_json source=vector candidate_count=%d", len(candidates))
    return _build_vector_fallback(goal, candidates), "vector"


def parse_habit_text(text: str, llm) -> dict | None:
    """Parse a natural-language habit description into structured fields.

    Returns ``None`` when the LLM is unavailable or makes no tool call.
    Raises ``ToolValidationError`` for invalid fields.
    Raises on LLM API errors (``RuntimeError`` for multi-tool-call, etc.).
    """
    if not llm.available:
        return None
    try:
        messages = parse_habit_messages(text)
        raw = llm.chat_with_tools(messages, PARSE_HABIT_TOOLS, temperature=0.3)
    except Exception:
        raise
    if raw is None:
        return None
    try:
        if raw["name"] != "create_habit":
            raise ToolValidationError(f"Unknown tool: {raw['name']}")
        result = raw["arguments"]
        if not result:
            return None
        clean = validate_habit_fields(result)
    except ToolValidationError:
        _log.info("ai.parse.rejected reason=tool_validation_error error_type=ToolValidationError")
        raise
    if not clean.get("icon"):
        clean["icon"] = "fas fa-star"
    return clean


def generate_report_data(user_id: int, report_type: str) -> dict:
    """Gather all statistics for an AI report."""
    period_days = 7 if report_type == "weekly" else 30
    end = date.today()
    start = end - timedelta(days=period_days)

    habits = db.session.query(Habit).filter_by(user_id=user_id).all()
    total_checkins = db.session.query(Record).join(Habit).filter(
        Habit.user_id == user_id,
        Record.checkin_date >= start,
    ).count()
    total_todos, completed_todos, todo_rate = get_todo_stats(user_id)

    streak = 0
    top_habit = "N/A"
    habit_stats = get_habit_stats(user_id)
    if habit_stats:
        top_habit = habit_stats[0]["name"]
        all_dates = (
            db.session.query(Record.checkin_date)
            .join(Habit)
            .filter(Habit.user_id == user_id, Record.checkin_date >= start)
            .distinct()
            .order_by(Record.checkin_date.desc())
            .all()
        )
        if all_dates:
            streak = 1
            for i in range(len(all_dates) - 1):
                diff = (all_dates[i][0] - all_dates[i + 1][0]).days
                if diff == 1:
                    streak += 1
                else:
                    break

    if habits:
        checkin_dates = {
            r.checkin_date for r in
            db.session.query(Record).join(Habit).filter(
                Habit.user_id == user_id,
                Record.checkin_date >= start,
            ).all()
        }
        missed = period_days - len(checkin_dates)
    else:
        missed = period_days

    completion_rate = (total_checkins / (period_days * len(habits)) * 100) if habits and period_days else 0

    return {
        "period": f"{start.isoformat()} to {end.isoformat()}",
        "total_habits": len(habits),
        "total_checkins": total_checkins,
        "completion_rate": completion_rate,
        "streak": streak,
        "missed_days": missed,
        "top_habit": top_habit,
    }


def generate_report_text(stats: dict, report_type: str, tone: str, llm) -> str:
    """Generate an AI report narrative from pre-computed statistics.

    Returns a markdown string.  Falls back to ``_fallback_report(stats)``
    when the LLM is unavailable or the API call fails, or when the LLM
    returns an empty/whitespace response.
    """
    if not llm.available:
        _log.info("ai.report.fallback reason=llm_unavailable")
        return _fallback_report(stats)
    try:
        messages = report_prompt(stats, period=report_type, tone=tone)
        raw = llm.chat(messages, temperature=0.7)
        if not raw or not raw.strip():
            _log.info("ai.report.fallback reason=empty_response")
            return _fallback_report(stats)
        return raw
    except Exception as exc:
        _log.info("ai.report.fallback reason=llm_exception error_type=%s", type(exc).__name__)
        return _fallback_report(stats)


@dataclass(frozen=True)
class ReportResult:
    """Plain generation outcome; no ORM or SDK objects cross this boundary."""
    content: str | None
    source: str | None
    error_code: str | None


def _valid_weekly_statistics(stats):
    if type(stats) is not dict or "top_habit" not in stats:
        return False
    integer_keys = ("period_days", "habit_count", "total_records", "recorded_days",
                    "unrecorded_days", "longest_recorded_streak")
    if any(type(stats.get(key)) is not int or stats[key] < 0 for key in integer_keys):
        return False
    try:
        start = date.fromisoformat(stats.get("start_date", ""))
        end = date.fromisoformat(stats.get("end_date", ""))
    except (TypeError, ValueError):
        return False
    if (start.weekday() != 0 or (end - start).days != 6 or stats["period_days"] != 7
            or stats.get("timezone") != "Asia/Shanghai"
            or stats["recorded_days"] + stats["unrecorded_days"] != 7
            or not 0 <= stats["longest_recorded_streak"] <= stats["recorded_days"] <= 7):
        return False
    habits = stats.get("habits")
    if type(habits) is not list or len(habits) != stats["habit_count"]:
        return False
    ids = set()
    for item in habits:
        if (type(item) is not dict or type(item.get("habit_id")) is not int or item["habit_id"] <= 0
                or item["habit_id"] in ids or type(item.get("name")) is not str
                or type(item.get("record_count")) is not int or not 0 <= item["record_count"] <= 7):
            return False
        ids.add(item["habit_id"])
    total = sum(item["record_count"] for item in habits)
    if (total != stats["total_records"] or not stats["recorded_days"] <= total
            or (total == 0) != (stats["recorded_days"] == 0)
            or (total > 0 and stats["longest_recorded_streak"] == 0)
            or any(item["record_count"] > stats["recorded_days"] for item in habits)):
        return False
    ranked = sorted(habits, key=lambda item: (-item["record_count"], item["habit_id"]))
    expected_top = ranked[0] if total else None
    return stats.get("top_habit") == expected_top


def _report_literal(text):
    """Keep habit names as one escaped text line, not Markdown instructions."""
    text = " ".join(text.split())
    escaped = "".join("\\" + char if char in "\\`*_{}[]()#+-.!|>~" else char for char in text)
    return html.escape(escaped, quote=True)


def generate_weekly_statistics_report(stats: dict) -> ReportResult:
    """Generate factual Markdown only; never query a database or invoke a model."""
    if not _valid_weekly_statistics(stats):
        return ReportResult(None, None, "report_stats_invalid")
    lines = [
        "# 纯统计周报", "",
        f"统计期间：{stats['start_date']} 至 {stats['end_date']}（Asia/Shanghai，含起止日）", "",
        "本报告由数据库统计直接生成，未使用 LLM 分析。",
        "统计基于采集时仍存在的习惯及其打卡记录，不是提交时的完整历史快照。", "",
        f"- 当前习惯数量：{stats['habit_count']}",
        f"- 期间打卡记录总数：{stats['total_records']}",
        f"- 有打卡记录日期：{stats['recorded_days']} 天",
        f"- 无打卡记录日期：{stats['unrecorded_days']} 天",
        f"- 最长连续有记录天数：{stats['longest_recorded_streak']} 天（用户整体，跨习惯去重）", "",
        "## 各习惯记录",
    ]
    for item in sorted(stats["habits"], key=lambda item: item["habit_id"]):
        lines.append(f"- {_report_literal(item['name'])}：{item['record_count']} 条打卡记录")
    if not stats["habits"]:
        lines.append("暂无当前习惯。")
    top = stats["top_habit"]
    if top is None:
        lines.extend(["", "期间没有打卡记录，暂无记录最多的习惯。"])
    else:
        lines.extend(["", f"期间记录最多的习惯：{_report_literal(top['name'])}（{top['record_count']} 条）。",
                      "并列时按习惯 ID 升序选择。"])
    lines.extend(["", "无记录仅表示数据库未记录，不表示用户未完成现实活动。",
                  "打卡记录数不代表现实活动次数，也不衡量各习惯的目标达成情况。"])
    return ReportResult("\n".join(lines), "statistics", None)


# Async statistics-only reporting. Each database phase owns its short Session.
class ReportTaskError(ValueError):
    """Public fixed error code and HTTP status, never an internal exception."""

    def __init__(self, code, status=400):
        self.code = code
        self.status = status
        super().__init__(code)


def _report_identifier(value):
    return (type(value) is str and len(value) == 32
            and all(char in '0123456789abcdef' for char in value))


def _weekly_request_digest(user_id):
    import hashlib
    payload = {'owner': user_id, 'kind': 'weekly_statistics', 'version': 1}
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True,
        separators=(',', ':')).encode('utf-8')).hexdigest()


def _report_task_data(task):
    def stamp(value):
        return value.isoformat() if value is not None else None

    success = task.status == 'completed'
    return dict(
        task_id=task.id,
        status='succeeded' if success else task.status,
        period_start=task.period_start.isoformat(),
        period_end=task.period_end.isoformat(),
        created_at=stamp(task.created_at), started_at=stamp(task.started_at),
        finished_at=stamp(task.finished_at),
        report_content=task.report_content if success else None,
        stats=task.stats_snapshot if success else None,
        source=task.source if success else None,
        error_code=('report_failed' if task.error_code not in {
            None, 'report_publish_failed', 'report_generation_failed'}
            else task.error_code),
    )


def read_weekly_report_task(engine, user_id, task_id):
    import sqlalchemy as sa
    from sqlalchemy.orm import Session
    from app.models import ReportTask

    if not _report_identifier(task_id):
        raise ReportTaskError('report_not_found', 404)
    with Session(engine) as session:
        task = session.scalar(sa.select(ReportTask).where(
            ReportTask.id == task_id, ReportTask.user_id == user_id))
        if task is None:
            raise ReportTaskError('report_not_found', 404)
        return _report_task_data(task)


def submit_weekly_report_task(engine, user_id, request_id, celery,
                              reference_date):
    import sqlalchemy as sa
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session
    from app.models import ReportTask, chat_utcnow
    from app.services.statistics_service import get_previous_complete_week

    if not _report_identifier(request_id):
        raise ReportTaskError('request_id_invalid')
    if celery is None:
        raise ReportTaskError('report_async_disabled', 503)
    start, end = get_previous_complete_week(reference_date)
    digest = _weekly_request_digest(user_id)
    with Session(engine) as session:
        task = session.scalar(sa.select(ReportTask).where(
            ReportTask.user_id == user_id,
            ReportTask.request_id == request_id))
        if task is None:
            task = ReportTask(
                user_id=user_id, request_id=request_id,
                request_digest=digest, period_start=start, period_end=end,
                status='pending', stats_snapshot={},
            )
            session.add(task)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                task = session.scalar(sa.select(ReportTask).where(
                    ReportTask.user_id == user_id,
                    ReportTask.request_id == request_id))
                if task is None:
                    raise ReportTaskError(
                        'report_storage_failed', 503) from None
        if task.request_digest != digest:
            raise ReportTaskError('request_conflict', 409)
        task_id, pending = task.id, task.status == 'pending'
    # No SQL transaction or Session is held while communicating with Redis.
    if pending:
        try:
            celery.send_task('dailydot.weekly_report', args=[task_id],
                             task_id=task_id, ignore_result=True, retry=False)
        except Exception:
            with Session(engine) as session, session.begin():
                session.execute(sa.update(ReportTask).where(
                    ReportTask.id == task_id, ReportTask.status == 'pending'
                ).values(status='failed', error_code='report_publish_failed',
                         finished_at=chat_utcnow()))
            # A racing Worker may already own or have finished the task;
            # the failed publication response never overwrites its state.
            raise ReportTaskError('report_publish_failed', 503) from None
    return read_weekly_report_task(engine, user_id, task_id)


def execute_weekly_report_task(engine, task_id):
    import sqlalchemy as sa
    from sqlalchemy.orm import Session
    from uuid import uuid4
    from app.models import ReportTask, User, chat_utcnow
    from app.services.statistics_service import get_period_habit_stats

    if not _report_identifier(task_id):
        raise ReportTaskError('report_task_invalid')
    token = uuid4().hex
    with Session(engine) as session, session.begin():
        claimed = session.execute(sa.update(ReportTask).where(
            ReportTask.id == task_id, ReportTask.status == 'pending'
        ).values(status='running', execution_token=token,
                 started_at=chat_utcnow(), error_code=None)).rowcount
        if claimed != 1:
            return
        task = session.get(ReportTask, task_id)
        owner, start, end = task.user_id, task.period_start, task.period_end
    try:
        with Session(engine) as session:
            if session.get(User, owner) is None:
                raise ValueError('report_owner_missing')
            stats = get_period_habit_stats(session, owner, start, end)
        # Query transaction is closed before deterministic Markdown generation.
        result = generate_weekly_statistics_report(stats)
        if (result.error_code or not result.content
                or result.source != 'statistics'):
            raise ValueError('report_generation_failed')
        with Session(engine) as session, session.begin():
            session.execute(sa.update(ReportTask).where(
                ReportTask.id == task_id, ReportTask.status == 'running',
                ReportTask.execution_token == token,
            ).values(status='completed', stats_snapshot=stats,
                     report_content=result.content, source=result.source,
                     error_code=None, finished_at=chat_utcnow()))
    except Exception:
        # Fenced failure preserves a newer execution or committed success.
        with Session(engine) as session, session.begin():
            session.execute(sa.update(ReportTask).where(
                ReportTask.id == task_id, ReportTask.status == 'running',
                ReportTask.execution_token == token,
            ).values(status='failed', error_code='report_generation_failed',
                     finished_at=chat_utcnow()))
        _log.warning('weekly_report_failed task_id=%s', task_id)
