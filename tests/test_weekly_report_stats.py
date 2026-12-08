"""Explicit calendar-week facts, Session ownership and model-free reporting."""
import copy
import json
from dataclasses import asdict
from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import Habit, Record, User
from app.services.statistics_service import get_period_habit_stats, get_previous_complete_week
from app.ai.service import generate_weekly_statistics_report
from app.ai.report_rendering import render_report_markdown

START = date(2026, 11, 9)
END = date(2026, 11, 15)


@pytest.fixture
def sample(db):
    a = User(username="weekly-a", email="weekly-a@example.test")
    b = User(username="weekly-b", email="weekly-b@example.test")
    db.session.add_all([a, b])
    db.session.flush()
    habits = [Habit(user_id=a.id, habit_name="跑步", icon="fas fa-running", frequency="3 times a week"),
              Habit(user_id=a.id, habit_name="阅读", icon="fas fa-book", frequency="Every day this week"),
              Habit(user_id=a.id, habit_name="喝水", icon="fas fa-tint"),
              Habit(user_id=b.id, habit_name="别人的习惯", icon="fas fa-star")]
    db.session.add_all(habits)
    db.session.flush()
    # Mon: A+B; Tue: A; Thu: B; Sun: A. User B must never contribute.
    for index, offsets in [(0, [-1, 0, 1, 6, 7, 100]), (1, [0, 3]), (3, [0, 1, 2, 3, 4, 5, 6])]:
        db.session.add_all(Record(habit_id=habits[index].id, checkin_date=START + timedelta(days=d))
                           for d in offsets)
    db.session.commit()
    return a.id, b.id, [habit.id for habit in habits]


def test_closed_week_facts_and_isolation(db, sample):
    user, other, ids = sample
    with Session(db.engine) as session:
        stats = get_period_habit_stats(session, user, START, END)
        theirs = get_period_habit_stats(session, other, START, END)
    assert stats["habit_count"] == 3
    assert [item["record_count"] for item in stats["habits"]] == [3, 2, 0]
    assert stats["total_records"] == 5
    assert stats["recorded_days"] == 4
    assert stats["unrecorded_days"] == 3
    assert stats["longest_recorded_streak"] == 2
    assert stats["top_habit"] == {"habit_id": ids[0], "name": "跑步", "record_count": 3}
    assert stats["start_date"] == "2026-11-09" and stats["end_date"] == "2026-11-15"
    assert stats["timezone"] == "Asia/Shanghai"
    assert theirs["total_records"] == 7
    assert theirs["longest_recorded_streak"] == 7
    assert "completion_rate" not in stats and "todos" not in stats
    json.dumps(stats, ensure_ascii=False, allow_nan=False)


@pytest.mark.parametrize(("reference", "start", "end"), [
    (date(2026, 11, 18), START, END),
    (date(2026, 11, 16), START, END),
    (date(2026, 11, 22), START, END),
    (date(2026, 3, 2), date(2026, 2, 23), date(2026, 3, 1)),
    (date(2026, 1, 5), date(2025, 12, 29), date(2026, 1, 4)),
    (date(2026, 1, 1), date(2025, 12, 22), date(2025, 12, 28)),
])
def test_previous_week_is_explicit(reference, start, end):
    assert get_previous_complete_week(reference) == (start, end)


@pytest.mark.parametrize("reference", [None, "2026-11-18", datetime(2026, 11, 18), date.min])
def test_previous_week_invalid(reference):
    with pytest.raises(ValueError):
        get_previous_complete_week(reference)


@pytest.mark.parametrize("start", [date(2026, 2, 23), date(2025, 12, 29)])
def test_cross_month_year_queries(db, sample, start):
    user, _, ids = sample
    end = start + timedelta(days=6)
    db.session.add_all([Record(habit_id=ids[0], checkin_date=start),
                        Record(habit_id=ids[0], checkin_date=end)])
    db.session.commit()
    with Session(db.engine) as session:
        stats = get_period_habit_stats(session, user, start, end)
    assert stats["total_records"] == 2 and stats["recorded_days"] == 2
    assert stats["unrecorded_days"] == 5


@pytest.mark.parametrize(("user", "start", "end"), [
    (True, START, END), (0, START, END), (-1, START, END), ("1", START, END),
    (1, datetime(2026, 11, 9), END), (1, START, datetime(2026, 11, 15)),
    (1, None, END), (1, START, "2026-11-15"),
    (1, END, START), (1, START, START + timedelta(days=7)),
    (1, START + timedelta(days=1), END + timedelta(days=1)),
])
def test_invalid_input_before_sql(user, start, end):
    session = Mock()
    with pytest.raises(ValueError):
        get_period_habit_stats(session, user, start, end)
    session.execute.assert_not_called()


def test_no_habits_and_no_records(db, sample):
    user, _, ids = sample
    db.session.query(Record).filter(Record.habit_id.in_(ids)).delete(synchronize_session=False)
    db.session.commit()
    empty_user = User(username="weekly-empty", email="weekly-empty@example.test")
    db.session.add(empty_user)
    db.session.commit()
    empty_id = empty_user.id
    with Session(db.engine) as session:
        empty_records = get_period_habit_stats(session, user, START, END)
        no_habits = get_period_habit_stats(session, empty_id, START, END)
    for stats in [empty_records, no_habits]:
        assert stats["total_records"] == stats["recorded_days"] == stats["longest_recorded_streak"] == 0
        assert stats["unrecorded_days"] == 7 and stats["top_habit"] is None
        result = generate_weekly_statistics_report(stats)
        assert result.source == "statistics" and result.error_code is None
        assert "暂无记录最多的习惯" in result.content
    assert no_habits["habit_count"] == 0 and no_habits["habits"] == []
    assert len(empty_records["habits"]) == 3


def test_top_tie_by_id_and_global_longest_streak(db, sample):
    user, _, ids = sample
    db.session.add(Record(habit_id=ids[1], checkin_date=START + timedelta(days=2)))
    db.session.commit()
    with Session(db.engine) as session:
        stats = get_period_habit_stats(session, user, START, END)
    assert [item["record_count"] for item in stats["habits"]] == [3, 3, 0]
    assert stats["top_habit"]["habit_id"] == ids[0]
    # Mon/Tue by running, Wed/Thu by reading: global streak is four, neither habit has four.
    assert stats["longest_recorded_streak"] == 4


def test_two_selects_no_flush_or_session_lifecycle(db, sample, monkeypatch):
    user, _, _ = sample
    with Session(db.engine) as session:
        pending = Habit(user_id=user, habit_name="pending", icon="fas fa-star")
        session.add(pending)
        statements = []

        def capture(conn, cursor, statement, parameters, context, many):
            statements.append(statement)

        sa.event.listen(db.engine, "before_cursor_execute", capture)
        try:
            with monkeypatch.context() as scoped:
                for name in ["commit", "rollback", "close", "flush"]:
                    scoped.setattr(session, name, Mock(side_effect=AssertionError(name)))
                stats = get_period_habit_stats(session, user, START, END)
                for name in ["commit", "rollback", "close", "flush"]:
                    getattr(session, name).assert_not_called()
            assert pending in session.new and pending.id is None
            assert stats["habit_count"] == 3
            assert len(statements) == 2 and all(s.lstrip().upper().startswith("SELECT") for s in statements)
        finally:
            sa.event.remove(db.engine, "before_cursor_execute", capture)
        session.rollback()  # The caller, not the statistics function, owns this decision.


def test_report_is_model_free_factual_and_safe(db, sample, monkeypatch):
    user, _, ids = sample
    name = '# 标题 [链](javascript:x)\n<img src=x onerror=1> **强调**'
    db.session.get(Habit, ids[0]).habit_name = name
    db.session.commit()
    with Session(db.engine) as session:
        stats = get_period_habit_stats(session, user, START, END)
    # These entry points must not be reached even when a real key might otherwise be configured.
    llm = Mock(side_effect=AssertionError("LLM forbidden"))
    model = Mock(side_effect=AssertionError("model forbidden"))
    monkeypatch.setattr("app.ai.llm_client.get_llm", llm)
    monkeypatch.setattr("app.ai.vector_store.SentenceTransformer", model)
    result = generate_weekly_statistics_report(stats)
    assert result == generate_weekly_statistics_report(stats)
    assert result.source == "statistics" and result.error_code is None
    assert "2026-11-09 至 2026-11-15" in result.content
    assert "期间打卡记录总数：5" in result.content
    assert "无打卡记录日期：3 天" in result.content
    assert "用户整体，跨习惯去重" in result.content
    assert "不表示用户未完成现实活动" in result.content
    assert "Completion rate" not in result.content and "Todo" not in result.content
    rendered = str(render_report_markdown(result.content))
    assert "<img" not in rendered and "<script" not in rendered
    assert 'href="javascript:' not in rendered and "<strong>强调" not in rendered
    assert "&lt;img" in rendered
    json.dumps(asdict(result), ensure_ascii=False)
    llm.assert_not_called()
    model.assert_not_called()


@pytest.mark.parametrize("change", ["missing_top", "bad_period", "bool_count", "wrong_total", "wrong_top", "not_dict"])
def test_invalid_statistics_returns_explicit_failure(db, sample, change):
    user, _, _ = sample
    with Session(db.engine) as session:
        stats = get_period_habit_stats(session, user, START, END)
    stats = copy.deepcopy(stats)
    if change == "missing_top":
        stats.pop("top_habit")
    elif change == "bad_period":
        stats["end_date"] = "2026-11-16"
    elif change == "bool_count":
        stats["total_records"] = True
    elif change == "wrong_total":
        stats["total_records"] += 1
    elif change == "wrong_top":
        stats["top_habit"] = stats["habits"][1]
    else:
        stats = None
    result = generate_weekly_statistics_report(stats)
    assert result.content is None and result.source is None
    assert result.error_code == "report_stats_invalid"


def test_frequency_is_not_a_target_denominator(db, sample):
    user, _, ids = sample
    with Session(db.engine) as session:
        before = get_period_habit_stats(session, user, START, END)
    db.session.get(Habit, ids[0]).frequency = "Every day this week"
    db.session.get(Habit, ids[1]).frequency = "Once a week"
    db.session.commit()
    with Session(db.engine) as session:
        after = get_period_habit_stats(session, user, START, END)
    assert before == after
    assert "completion_rate" not in after
