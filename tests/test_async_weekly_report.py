"""Business lifecycle tests on isolated SQLite; Broker is an explicit fake."""
from datetime import date
from unittest.mock import Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.ai import service
from app.extensions import db
from app.models import Habit, Record, ReportTask, User
from tests import test_http_method_csrf_security as security_fixtures

browser = security_fixtures.browser
sign_in = security_fixtures.sign_in
csrf_header = security_fixtures.csrf_header

REFERENCE = date(2026, 11, 19)


@pytest.fixture
def owner(app):
    user = User(username='async-owner', email='async@example.invalid')
    db.session.add(user)
    db.session.flush()
    habit = Habit(user_id=user.id, habit_name='<script>alert(1)</script> 阅读',
                  icon='fas fa-book')
    db.session.add(habit)
    db.session.flush()
    db.session.add(Record(habit_id=habit.id, checkin_date=date(2026, 11, 9)))
    db.session.commit()
    return user.id


class Broker:
    def __init__(self, engine):
        self.engine, self.calls = engine, []

    def send_task(self, name, **kwargs):
        # Record must already be independently readable before publication.
        with Session(self.engine) as session:
            task = session.get(ReportTask, kwargs['args'][0])
            assert task is not None and task.status == 'pending'
        self.calls.append((name, kwargs))


def submit(owner, broker, request_id=None, reference=REFERENCE):
    return service.submit_weekly_report_task(
        db.engine, owner, request_id or uuid4().hex, broker, reference)


def test_submit_commit_before_publish_and_repeat(owner):
    broker = Broker(db.engine)
    request_id = uuid4().hex
    first = submit(owner, broker, request_id)
    again = submit(owner, broker, request_id, date(2026, 11, 26))
    assert first['task_id'] == again['task_id']
    assert again['period_start'] == '2026-11-09'
    assert len(broker.calls) == 2  # pending replay is deliberately redelivered
    assert db.session.query(ReportTask).count() == 1
    assert broker.calls[0][0] == 'dailydot.weekly_report'
    assert broker.calls[0][1]['args'] == [first['task_id']]


def test_success_snapshot_period_and_duplicate_no_execution(
        owner, monkeypatch):
    broker = Broker(db.engine)
    task = submit(owner, broker)
    generate = Mock(wraps=service.generate_weekly_statistics_report)
    monkeypatch.setattr(service, 'generate_weekly_statistics_report', generate)
    service.execute_weekly_report_task(db.engine, task['task_id'])
    service.execute_weekly_report_task(db.engine, task['task_id'])
    result = service.read_weekly_report_task(db.engine, owner, task['task_id'])
    assert result['status'] == 'succeeded'
    assert result['stats']['start_date'] == '2026-11-09'
    assert result['stats']['total_records'] == 1
    assert result['source'] == 'statistics'
    assert '纯统计周报' in result['report_content']
    assert generate.call_count == 1
    with Session(db.engine) as session:
        saved = session.get(ReportTask, task['task_id'])
        assert saved.status == 'completed' and saved.execution_token
        assert saved.started_at and saved.finished_at


def test_generation_failure_is_fixed_and_no_retry(owner, monkeypatch):
    task = submit(owner, Broker(db.engine))
    generate = Mock(side_effect=RuntimeError(
        'secret mysql://private/internal'))
    monkeypatch.setattr(service, 'generate_weekly_statistics_report', generate)
    service.execute_weekly_report_task(db.engine, task['task_id'])
    service.execute_weekly_report_task(db.engine, task['task_id'])
    result = service.read_weekly_report_task(db.engine, owner, task['task_id'])
    assert result['status'] == 'failed'
    assert result['error_code'] == 'report_generation_failed'
    assert 'private' not in str(result)
    assert generate.call_count == 1


def test_stale_execution_token_cannot_publish(owner, monkeypatch):
    task = submit(owner, Broker(db.engine))
    original = service.generate_weekly_statistics_report

    def changed_owner(stats):
        with Session(db.engine) as session, session.begin():
            session.execute(sa.update(ReportTask).where(
                ReportTask.id == task['task_id']).values(
                    execution_token='f' * 32))
        return original(stats)

    monkeypatch.setattr(
        service, 'generate_weekly_statistics_report', changed_owner)
    service.execute_weekly_report_task(db.engine, task['task_id'])
    result = service.read_weekly_report_task(db.engine, owner, task['task_id'])
    assert result['status'] == 'running' and result['report_content'] is None


def test_publish_failure_and_disabled(owner):
    bad = Mock()
    bad.send_task.side_effect = RuntimeError('secret redis://private')
    with pytest.raises(service.ReportTaskError,
                       match='^report_publish_failed$'):
        submit(owner, bad)
    task = db.session.query(ReportTask).one()
    assert task.status == 'failed'
    assert task.error_code == 'report_publish_failed'
    with pytest.raises(service.ReportTaskError,
                       match='^report_async_disabled$'):
        submit(owner, None)
    assert db.session.query(ReportTask).count() == 1


@pytest.mark.parametrize('value', [
    None, True, 5, [], {}, '', 'A' * 32, 'x' * 32])
def test_bad_request_id_creates_nothing(owner, value):
    broker = Broker(db.engine)
    with pytest.raises(service.ReportTaskError,
                       match='^request_id_invalid$'):
        service.submit_weekly_report_task(
            db.engine, owner, value, broker, REFERENCE)
    assert not broker.calls and db.session.query(ReportTask).count() == 0


def test_conflicting_digest_rejected(owner):
    request_id = uuid4().hex
    task = submit(owner, Broker(db.engine), request_id)
    with Session(db.engine) as session, session.begin():
        session.execute(sa.update(ReportTask).where(
            ReportTask.id == task['task_id']).values(
                request_digest='a' * 64))
    with pytest.raises(service.ReportTaskError, match='^request_conflict$'):
        submit(owner, Broker(db.engine), request_id)


def test_api_login_csrf_json_owner_and_safe_report(sign_in, app, monkeypatch):
    first, send, uid, token = sign_in('report-api-owner')
    second, other, other_uid, other_token = sign_in('report-api-other')
    monkeypatch.setitem(app.extensions, 'celery', Broker(db.engine))
    anonymous = app.test_client()
    assert anonymous.get('/ai/report/tasks/' + 'a' * 32).status_code == 302
    assert send('POST', '/ai/report/tasks',
                json={'request_id': uuid4().hex}).status_code == 400
    for value in [[], {}, {'request_id': 1},
                  {'request_id': uuid4().hex, 'user_id': other_uid}]:
        assert send('POST', '/ai/report/tasks', json=value,
                    headers=csrf_header(token)).status_code == 400
    assert send('POST', '/ai/report/tasks', data='{',
                content_type='application/json',
                headers=csrf_header(token)).status_code == 400
    response = send('POST', '/ai/report/tasks',
                    json={'request_id': uuid4().hex},
                    headers=csrf_header(token))
    assert response.status_code == 202
    task_id = response.json['task']['task_id']
    assert other('GET', '/ai/report/tasks/' + task_id).status_code == 404
    pending = send('GET', '/ai/report/tasks/' + task_id)
    assert pending.json['task']['status'] == 'pending'
    service.execute_weekly_report_task(db.engine, task_id)
    response = send('GET', '/ai/report/tasks/' + task_id)
    assert response.status_code == 200
    assert response.json['task']['status'] == 'succeeded'
    assert '<script>' not in response.json['task']['report_html']
    page = send('GET', '/ai/report/weekly')
    assert page.status_code == 200
    assert 'weekly-generate' in page.get_data(as_text=True)
    saved = service.read_weekly_report_task(db.engine, uid, task_id)
    assert saved['report_content']


def test_worker_task_is_explicitly_registered(app, monkeypatch):
    from app.celery_extension import init_celery
    from app.config import celery_configuration
    monkeypatch.setenv('REDIS_URL', 'redis://broker:6379/0')
    app.config.update(celery_configuration(True))
    celery = init_celery(app)
    assert celery.tasks['dailydot.weekly_report'].app is celery
    assert celery.conf.result_backend is None
