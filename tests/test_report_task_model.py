"""ReportTask constraints on real, owned SQLite files upgraded by Alembic."""
import textwrap

import pytest

from tests.test_migration_validation import BOOT, child


SETUP = """
from contextlib import contextmanager
from datetime import date, datetime, timezone, timedelta
import json
import re
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app.extensions import db
from app.models import User, Habit, Record, ReportTask
from app.services.statistics_service import get_period_habit_stats

@contextmanager
def model_db():
    with v.create_temporary_sqlite_target() as target, v.SQLiteBoundary(target):
        app = v.create_minimal_migration_app(target)
        v.run_alembic_upgrade(target, app)
        with app.app_context():
            db.session.execute(sa.text('PRAGMA foreign_keys=ON'))
            db.session.add_all([User(id=1, username='one', email='one@example.invalid'),
                                User(id=2, username='two', email='two@example.invalid')])
            db.session.commit()
            try:
                yield db.session
            finally:
                db.session.remove()

def task(**overrides):
    fields = dict(user_id=1, request_id='a'*32, request_digest='b'*64,
                  period_start=date(2026,11,9), period_end=date(2026,11,15),
                  stats_snapshot={'start_date':'2026-11-09', 'end_date':'2026-11-15',
                                  'habits':[], 'total_records':0})
    fields.update(overrides)
    return ReportTask(**fields)
"""


def check(body):
    child(BOOT + SETUP + "\nwith model_db() as session:\n" + textwrap.indent(body, '    '))


def test_create_defaults_and_nullable_fields():
    check("""
item=task()
session.add(item)
session.commit()
session.expire_all()
assert re.fullmatch('[0-9a-f]{32}', item.id)
assert item.status=='pending' and item.created_at.tzinfo==timezone.utc
assert item.period_start==date(2026,11,9) and item.period_end==date(2026,11,15)
assert all(getattr(item, name) is None for name in
           ('report_content','source','error_code','execution_token','started_at','finished_at'))
""")


@pytest.mark.parametrize('field', ['id', 'request_id', 'request_digest', 'execution_token'])
@pytest.mark.parametrize('invalid', ['', 'A'*32, 'g'*64, 123, None])
def test_hex_identifiers(field, invalid):
    if field == 'execution_token' and invalid is None:
        check("assert task(execution_token=None).execution_token is None")
        return
    check(f"""
try:
    task(**{{{field!r}: {invalid!r}}})
except ValueError as error:
    assert str(error)=='report_invalid_hex_identifier'
else:
    raise AssertionError('invalid identifier accepted')
""")


def test_user_scoped_request_unique_and_same_week_new_request_allowed():
    check("""
session.add_all([task(), task(user_id=2), task(request_id='c'*32)])
session.commit()
assert session.query(ReportTask).count()==3
session.add(task())
try:
    session.commit()
except IntegrityError:
    session.rollback()
else:
    raise AssertionError('duplicate user request accepted')
assert session.query(ReportTask).filter_by(user_id=1).count()==2
assert session.query(ReportTask).filter_by(user_id=2).count()==1
""")


@pytest.mark.parametrize('status', ['pending', 'running', 'completed', 'failed', 'interrupted'])
def test_all_legal_statuses(status):
    check(f"item=task(status={status!r}); session.add(item); session.commit(); session.expire_all(); assert item.status=={status!r}")


@pytest.mark.parametrize('field,value', [
    ('status','unknown'), ('status','RUNNING'), ('status','pending '),
    ('source','unknown'), ('source','LLM'), ('source','statistics '),
])
def test_database_rejects_illegal_enums(field, value):
    check(f"""
item=task(); session.add(item); session.commit()
try:
    session.execute(sa.text('UPDATE report_tasks SET {field}=:value'), {{'value':{value!r}}})
    session.commit()
except IntegrityError:
    session.rollback()
else:
    raise AssertionError('invalid enum accepted')
""")


@pytest.mark.parametrize('source', ['statistics', 'llm', None])
def test_sources_and_markdown_round_trip(source):
    check(f"""
markdown='# 周报\\n\\n**记录**：1\\n<script>原文</script>'
item=task(source={source!r}, report_content=markdown)
session.add(item); session.commit(); session.expire_all()
assert item.report_content==markdown and item.source=={source!r}
""")


def test_snapshot_exact_statistics_round_trip_and_detached_from_live_data():
    check("""
habit=Habit(user_id=1, habit_name='阅读', icon='book')
session.add(habit); session.flush()
session.add(Record(habit_id=habit.id, checkin_date=date(2026,11,9)))
session.commit()
stats=get_period_habit_stats(session,1,date(2026,11,9),date(2026,11,15))
frozen=json.loads(json.dumps(stats))
item=task(stats_snapshot=stats)
stats['habits'][0]['name']='caller mutation'
session.add(item); session.commit()
habit.habit_name='changed live habit'
session.query(Record).delete(); session.commit(); session.expire_all()
assert item.stats_snapshot==frozen
assert item.stats_snapshot['total_records']==1
assert json.loads(json.dumps(item.stats_snapshot))==frozen
""")


@pytest.mark.parametrize('snapshot', [None, [], {'bad': float('nan')}])
def test_snapshot_rejects_non_json_object(snapshot):
    expression = "{'bad': float('nan')}" if isinstance(snapshot,dict) else repr(snapshot)
    check(f"""
try:
    task(stats_snapshot={expression})
except ValueError as error:
    assert str(error)=='report_invalid_snapshot'
else:
    raise AssertionError('invalid snapshot accepted')
""")


def test_foreign_key_orphan_and_user_delete_restricted():
    check("""
session.add(task()); session.commit()
for statement in (ReportTask.__table__.insert().values(
        id='d'*32,user_id=999,request_id='e'*32,request_digest='b'*64,
        period_start=date(2026,11,9),period_end=date(2026,11,15),stats_snapshot={}),
        sa.delete(User).where(User.id==1)):
    try:
        session.execute(statement); session.commit()
    except IntegrityError:
        session.rollback()
    else:
        raise AssertionError('foreign key violation accepted')
assert session.query(ReportTask).count()==1
""")


def test_utc_timestamps_token_and_task_isolation():
    check("""
local=datetime(2026,11,16,8,30,tzinfo=timezone(timedelta(hours=8)))
item=task(created_at=local, started_at=local, finished_at=local,
          execution_token='e'*32, source='statistics', error_code='report_generation_failed')
other=task(user_id=2, stats_snapshot={'independent':True})
session.add_all([item,other]); session.commit(); session.expire_all()
assert all(getattr(item,name)==local.astimezone(timezone.utc)
           for name in ('created_at','started_at','finished_at'))
assert item.execution_token=='e'*32 and other.execution_token is None
assert other.stats_snapshot=={'independent':True}
assert item.error_code=='report_generation_failed'
""")


def test_query_indexes_and_period_constraint():
    check("""
inspector=sa.inspect(session.get_bind())
indexes={i['name']:i['column_names'] for i in inspector.get_indexes('report_tasks')}
assert indexes=={'ix_report_tasks_owner_created':['user_id','created_at','id'],
                 'ix_report_tasks_owner_period_status':['user_id','period_start','period_end','status']}
assert inspector.get_foreign_keys('report_tasks')[0]['options']['ondelete']=='RESTRICT'
assert inspector.get_unique_constraints('report_tasks')==[
    {'name':'uq_report_tasks_request','column_names':['user_id','request_id']}]
assert {c['name'] for c in inspector.get_check_constraints('report_tasks')}=={
    'ck_report_tasks_status','ck_report_tasks_source','ck_report_tasks_period'}
session.add(task(period_end=date(2026,11,8)))
try:
    session.commit()
except IntegrityError:
    session.rollback()
else:
    raise AssertionError('reversed period accepted')
""")
