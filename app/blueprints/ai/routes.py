"""AI blueprint — HTTP layer only: auth, request parsing, response rendering."""

from flask import Blueprint, render_template, jsonify, request
from flask_login import current_user, login_required

from app.ai.vector_store import HabitVectorStore
from app.ai.llm_client import get_llm
from app.ai.report_rendering import render_report_markdown
from app.ai.service import (
    recommend_habits,
    parse_habit_text,
    generate_report_data,
    generate_report_text,
    ToolValidationError,
)
ai_bp = Blueprint("ai", __name__, url_prefix="/ai")


# ── Feature 1: RAG Habit Recommendation ──────────────────────


@ai_bp.route("/recommend", methods=["POST"])
@login_required
def recommend():
    """Accept a user goal → RAG search → LLM → structured suggestions."""
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "Please provide a JSON object."})
    goal = data.get("goal")
    if goal is None:
        goal = ""
    if not isinstance(goal, str):
        return jsonify({"success": False, "message": "Goal must be a string."})
    goal = goal.strip()
    if not goal:
        return jsonify({"success": False, "message": "Please describe your goal."})

    store = HabitVectorStore()
    llm = get_llm()
    suggestions, source = recommend_habits(goal, llm, store)
    return jsonify({"success": True, "suggestions": suggestions, "source": source})


# ── Feature 2: Natural-Language Habit Parsing ────────────────


@ai_bp.route("/parse-habit", methods=["POST"])
@login_required
def parse_habit():
    """Parse natural-language text → structured habit fields (Function Calling)."""
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"success": False, "message": "Please enter a habit description."})

    llm = get_llm()
    try:
        result = parse_habit_text(text, llm)
    except ToolValidationError as exc:
        return jsonify({"success": False, "message": str(exc)})
    except Exception as exc:
        return jsonify({"success": False, "message": f"LLM error: {exc}"})
    if result is None:
        if not llm.available:
            return jsonify({"success": False, "message": "LLM not configured (set LLM_API_KEY)."})
        return jsonify({"success": False, "message": "Could not parse habit description."})
    return jsonify({"success": True, "habit": result})


# ── Feature 3: AI Report ─────────────────────────────────────


@ai_bp.route("/report")
@login_required
def ai_report():
    """Generate an AI-powered weekly/monthly report."""
    report_type = request.args.get("type", "weekly")
    tone = request.args.get("tone", "coach")

    stats = generate_report_data(current_user.id, report_type)
    llm = get_llm()
    report_md = generate_report_text(stats, report_type, tone, llm)

    return render_template(
        "ai_report.html",
        title=f"AI {report_type.capitalize()} Report",
        report=render_report_markdown(report_md),
        report_type=report_type,
        tone=tone,
        stats=stats,
    )


@ai_bp.route('/report/weekly')
@login_required
def weekly_report_page():
    """Statistics-only async page; entering it never invokes an LLM."""
    return render_template('ai_report.html', title='统计周报', async_mode=True)


@ai_bp.route('/report/tasks', methods=['POST'])
@login_required
def submit_report_task():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from flask import current_app
    from app.extensions import db
    from app.ai.service import submit_weekly_report_task, ReportTaskError

    data = request.get_json()
    if type(data) is not dict or set(data) != {'request_id'}:
        return jsonify(success=False, error_code='report_request_invalid'), 400
    try:
        task = submit_weekly_report_task(
            db.engine, current_user.id, data['request_id'],
            current_app.extensions.get('celery'),
            datetime.now(ZoneInfo('Asia/Shanghai')).date(),
        )
    except ReportTaskError as exc:
        return jsonify(success=False, error_code=exc.code), exc.status
    except Exception:
        return jsonify(success=False, error_code='report_storage_failed'), 503
    return jsonify(success=True, task=task), 202


@ai_bp.route('/report/tasks/<task_id>')
@login_required
def report_task_status(task_id):
    from app.extensions import db
    from app.ai.service import read_weekly_report_task, ReportTaskError

    try:
        task = read_weekly_report_task(db.engine, current_user.id, task_id)
    except ReportTaskError as exc:
        return jsonify(success=False, error_code=exc.code), exc.status
    except Exception:
        return jsonify(success=False, error_code='report_storage_failed'), 503
    if task['status'] == 'succeeded':
        task['report_html'] = str(
            render_report_markdown(task['report_content']))
    return jsonify(success=True, task=task)
