"""Statistics business logic."""

from datetime import date, timedelta

import sqlalchemy as sa

from app.extensions import db
from app.models import Habit, Record, Todo


def get_habit_stats(user_id):
    """Return list of ``{name, total_checkins, icon}`` sorted by check-in count desc."""
    habits = db.session.query(Habit).filter_by(user_id=user_id).all()
    stats = []
    for habit in habits:
        stats.append({
            'name': habit.habit_name,
            'total_checkins': habit.completed_count(),
            'icon': habit.icon,
        })
    stats.sort(key=lambda x: x['total_checkins'], reverse=True)
    return stats


def get_daily_checkin_data(user_id, days=14):
    """Return list of ``{date, count}`` for the last *days* days."""
    start = date.today() - timedelta(days=days)
    records = db.session.query(Record).join(Habit).filter(
        Habit.user_id == user_id,
        Record.checkin_date >= start,
    ).all()

    data = []
    for i in range(days - 1, -1, -1):
        day = date.today() - timedelta(days=i)
        count = sum(1 for r in records if r.checkin_date == day)
        data.append({'date': day.strftime('%m/%d'), 'count': count})
    return data


def get_todo_stats(user_id):
    """Return ``(total, completed, rate)``."""
    todos = db.session.query(Todo).filter_by(user_id=user_id).all()
    total = len(todos)
    completed = sum(1 for t in todos if t.completed)
    rate = (completed / total * 100) if total else 0
    return total, completed, rate


def get_annual_data(habit_id, year):
    """Build monthly calendar data for a habit in a given year.

    Returns a list of monthly dicts:
    ``{month_name, year, first_day_of_week, days_in_month, daily_status}``
    """
    start_date = date(year, 1, 1)
    end_date = date(year, 12, 31)

    records = db.session.query(Record).filter(
        Record.habit_id == habit_id,
        Record.checkin_date >= start_date,
        Record.checkin_date <= end_date,
    ).all()

    checkin_dates = {r.checkin_date.strftime('%Y-%m-%d') for r in records}

    monthly_data = []
    for month in range(1, 13):
        month_start = date(year, month, 1)
        month_end = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
        days_in_month = (month_end - month_start).days + 1

        daily_status = []
        for day in range(1, days_in_month + 1):
            d = date(year, month, day)
            daily_status.append(d.strftime('%Y-%m-%d') in checkin_dates)

        monthly_data.append({
            'month_name': month_start.strftime('%B'),
            'year': year,
            'first_day_of_week': month_start.weekday(),
            'days_in_month': days_in_month,
            'daily_status': daily_status,
        })
    return monthly_data


def get_previous_complete_week(reference_date: date) -> tuple[date, date]:
    """Resolve the previous Monday-Sunday using an explicit Shanghai calendar date."""
    if type(reference_date) is not date:
        raise ValueError("reference_date must be a date without time")
    try:
        this_monday = reference_date - timedelta(days=reference_date.weekday())
        end = this_monday - timedelta(days=1)
        return end - timedelta(days=6), end
    except OverflowError:
        raise ValueError("reference_date has no representable previous week") from None


def get_period_habit_stats(session, user_id: int, start_date: date, end_date: date) -> dict:
    """Read one complete calendar week; caller owns the Session and transaction.

    Dates are Shanghai calendar dates, matching Record.checkin_date (a SQL DATE).
    The snapshot describes habits still present when queried, not historic ownership.
    Suppress autoflush for these SELECTs; this is not a database read-only permission.
    """
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("user_id must be a positive integer")
    if type(start_date) is not date or type(end_date) is not date:
        raise ValueError("period boundaries must be dates without time")
    if start_date.weekday() != 0 or (end_date - start_date).days != 6:
        raise ValueError("period must be one complete Monday-Sunday week")

    with session.no_autoflush:
        habits = session.execute(sa.select(Habit.id, Habit.habit_name).where(
            Habit.user_id == user_id).order_by(Habit.id)).all()
        records = session.execute(sa.select(Record.habit_id, Record.checkin_date).join(
            Habit, Habit.id == Record.habit_id).where(
                Habit.user_id == user_id,
                Record.checkin_date >= start_date,
                Record.checkin_date <= end_date)).all()

    counts = {habit.id: 0 for habit in habits}
    days = set()
    for record in records:
        counts[record.habit_id] += 1
        days.add(record.checkin_date)
    items = [{"habit_id": habit.id, "name": habit.habit_name,
              "record_count": counts[habit.id]} for habit in habits]
    longest = current = 0
    previous = None
    for day in sorted(days):
        current = current + 1 if previous is not None and (day - previous).days == 1 else 1
        longest = max(longest, current)
        previous = day
    # items are already ordered by id; max keeps the first item on a tie.
    top = max(items, key=lambda item: item["record_count"], default=None)
    if top is not None and top["record_count"] == 0:
        top = None
    return {
        "timezone": "Asia/Shanghai", "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(), "period_days": 7,
        "habit_count": len(items), "habits": items,
        "total_records": len(records), "recorded_days": len(days),
        "unrecorded_days": 7 - len(days), "longest_recorded_streak": longest,
        "top_habit": dict(top) if top is not None else None,
    }
