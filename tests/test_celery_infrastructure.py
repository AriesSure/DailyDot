"""Offline infrastructure contracts; never a real Redis consumption test."""

import runpy
from pathlib import Path
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from celery import Celery
from celery.backends.base import DisabledBackend
from flask import Flask, current_app, has_app_context, has_request_context
from kombu.exceptions import ContentDisallowed
from kombu.serialization import dumps, loads

from app import factory, logging_config
from app.config import CeleryConfigurationError, celery_configuration
from app.celery_extension import init_celery
from app.extensions import db, migrate


@pytest.fixture(autouse=True)
def configuration(monkeypatch):
    for name in ['CELERY_ENABLED', 'REDIS_URL', 'CELERY_PROBE_ENABLED']:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def factory_without_io(monkeypatch):
    monkeypatch.setenv('SECRET_KEY', 'test-only-valid-production-secret-key')
    monkeypatch.setattr(db, 'init_app', Mock())
    monkeypatch.setattr(migrate, 'init_app', Mock())
    monkeypatch.setattr(factory, '_ensure_dev_tables', Mock())
    monkeypatch.setattr(logging_config, 'setup_logging', Mock())
    monkeypatch.setattr(sa.engine.Engine, 'connect', Mock(
        side_effect=AssertionError('initialization_connected_database')))


def make_celery(monkeypatch, name='one', probe=True):
    monkeypatch.setenv('REDIS_URL', 'redis://broker:6379/0')
    monkeypatch.setenv('CELERY_PROBE_ENABLED', str(probe).lower())
    app = Flask(name)
    app.config.update(celery_configuration(True))
    return app, init_celery(app)


@pytest.mark.parametrize('mode', ['production', 'development', 'testing'])
@pytest.mark.parametrize('flag', [None, 'false'])
def test_disabled_factory_keeps_legacy_contract(
        monkeypatch, factory_without_io, mode, flag):
    if flag is not None:
        monkeypatch.setenv('CELERY_ENABLED', flag)
    application = factory.create_app(mode)
    assert application.config['CELERY_ENABLED'] is False
    assert 'celery' not in application.extensions


@pytest.mark.parametrize('url', [
    None, '', ' ', 'memory://', 'amqp://broker',
    'redis://', 'redis:///0', 'redis://broker:0/0', 'redis://broker:65536/0',
    'redis://broker:bad/0', 'redis://broker:/0', 'redis://broker/-1',
    'redis://broker/16', 'redis://broker/0?key=secret',
    'redis://broker/0#secret',
    'redis://broker/0\n', 'redis://bad_host/0', 'redis://-bad/0',
    'redis://one..two/0'])
def test_invalid_broker_fixed_error(monkeypatch, factory_without_io, url):
    monkeypatch.setenv('CELERY_ENABLED', 'true')
    if url is not None:
        monkeypatch.setenv('REDIS_URL', url)
    with pytest.raises(CeleryConfigurationError) as error:
        factory.create_app('production')
    assert str(error.value) == 'celery_broker_invalid'


@pytest.mark.parametrize('url', [
    'redis://broker:6379/0', 'redis://localhost/0',
    'redis://127.0.0.1:6380/1', 'redis://[::1]:6379/0',
    'redis://user:synthetic-password@broker/0', 'rediss://broker:6380/0'])
def test_valid_broker_initializes_without_io(
        monkeypatch, factory_without_io, url):
    monkeypatch.setenv('CELERY_ENABLED', 'true')
    monkeypatch.setenv('REDIS_URL', url)
    application = factory.create_app('production')
    celery = application.extensions['celery']
    assert celery.conf.broker_url == url
    assert celery.conf.result_backend is None
    assert isinstance(celery.backend, DisabledBackend)
    assert celery.conf.task_serializer == 'json'
    assert celery.conf.accept_content == ['json']
    assert celery.conf.result_accept_content == ['json']
    assert celery.conf.task_ignore_result is True
    assert celery.conf.task_store_errors_even_if_ignored is False
    assert celery.conf.timezone == 'Asia/Shanghai'
    assert celery.conf.enable_utc is True
    assert celery.conf.broker_connection_max_retries == 3
    assert not celery.conf.beat_schedule
    assert not any('generate_report' in n or 'generate_weekly' in n
                   for n in celery.tasks)
    if url.startswith('rediss:'):
        import ssl
        assert celery.conf.broker_use_ssl['ssl_cert_reqs'] == ssl.CERT_REQUIRED


@pytest.mark.parametrize('flag', ['yes', '1', '', 'falsee'])
def test_invalid_switch(monkeypatch, flag):
    monkeypatch.setenv('CELERY_ENABLED', flag)
    with pytest.raises(CeleryConfigurationError,
                       match='^celery_flag_invalid$'):
        celery_configuration()


@pytest.mark.parametrize('url', [None, '', 'memory://'])
def test_worker_missing_or_invalid_broker(
        monkeypatch, factory_without_io, url):
    monkeypatch.setenv('FLASK_ENV', 'testing')
    if url is not None:
        monkeypatch.setenv('REDIS_URL', url)
    with pytest.raises(CeleryConfigurationError,
                       match='^celery_broker_invalid$'):
        runpy.run_path(str(Path(__file__).parents[1] / 'celery_app.py'))


def test_worker_forces_enable_and_does_not_mutate_environment(
        monkeypatch, factory_without_io):
    monkeypatch.setenv('FLASK_ENV', 'testing')
    monkeypatch.setenv('CELERY_ENABLED', 'false')
    monkeypatch.setenv('REDIS_URL', 'redis://broker:6379/0')
    values = runpy.run_path(str(Path(__file__).parents[1] / 'celery_app.py'))
    assert values['celery'] is values['flask_app'].extensions['celery']
    assert values['flask_app'].config['CELERY_ENABLED'] is True
    import os
    assert os.environ['CELERY_ENABLED'] == 'false'
    assert os.environ['FLASK_ENV'] == 'testing'


def test_apps_have_separate_tasks_config_context_and_default(monkeypatch):
    from celery import _state
    prior_current = getattr(_state._tls, 'current_app', None)
    sentinel = Celery('sentinel')
    prior_default = _state.default_app
    try:
        app_a, a = make_celery(monkeypatch, 'one')
        monkeypatch.setenv('REDIS_URL', 'redis://different:6380/1')
        app_b = Flask('two')
        app_b.config.update(celery_configuration(True))
        b = init_celery(app_b)
        assert _state._tls.current_app is sentinel
        assert _state.default_app is prior_default
        assert a.conf.broker_url != b.conf.broker_url
        ta = a.tasks['dailydot.infrastructure_probe']
        tb = b.tasks['dailydot.infrastructure_probe']
        assert ta is not tb and ta.app is a and tb.app is b

        def exclusive_test_task():
            return None

        a.task(name='exclusive_to_a', shared=False, lazy=False)(
            exclusive_test_task)
        assert 'exclusive_to_a' not in b.tasks
        calls = []

        def record_context_task():
            calls.append(current_app._get_current_object())

        for app, celery in [(app_a, a), (app_b, b)]:
            task = celery.task(name='context', shared=False, lazy=False)(
                record_context_task)
            task()
            assert not has_app_context()
        assert calls == [app_a, app_b]
        assert init_celery(app_a) is a
    finally:
        sentinel.close()
        _state.set_default_app(prior_default)
        _state._set_current_app(prior_current)


def test_context_exits_on_exception_without_request(monkeypatch):
    app, celery = make_celery(monkeypatch)
    events = []
    app.teardown_appcontext(lambda exc: events.append(exc))

    @celery.task(name='failing_context', shared=False, lazy=False)
    def task():
        assert current_app._get_current_object() is app
        assert not has_request_context()
        raise RuntimeError('deliberate')

    with pytest.raises(RuntimeError, match='deliberate'):
        task()
    assert not has_app_context()
    assert len(events) == 1 and isinstance(events[0], RuntimeError)


def test_probe_real_sqlite_select_and_session_teardown(app, monkeypatch):
    monkeypatch.setenv('REDIS_URL', 'redis://broker:6379/0')
    monkeypatch.setenv('CELERY_PROBE_ENABLED', 'true')
    app.config.update(celery_configuration(True))
    celery = init_celery(app)
    statements = []
    outer_app = current_app._get_current_object()
    with app.app_context():
        engine = db.engine

    def record_statement(c, cursor, statement, params, ctx, many):
        statements.append(statement)

    sa.event.listen(engine, 'before_cursor_execute', record_statement)
    removed = Mock(wraps=db.session.remove)
    monkeypatch.setattr(db.session, 'remove', removed)
    task = celery.tasks['dailydot.infrastructure_probe']
    task('a' * 32)
    assert statements == ['SELECT 1']
    assert removed.call_count == 1
    assert current_app._get_current_object() is outer_app


@pytest.mark.parametrize('value', [
    None, 1, True, [], {}, '', 'a' * 31, 'a' * 33, 'A' * 32, '<script>',
    'a' * 31 + '\n'])
def test_probe_invalid_input_never_connects(monkeypatch, value):
    app, celery = make_celery(monkeypatch)
    connect = Mock(side_effect=AssertionError('invalid_input_connected'))
    fake_db = Mock(engine=Mock(connect=connect))
    monkeypatch.setattr('app.tasks.db', fake_db)
    with pytest.raises(ValueError,
                       match='^infrastructure_correlation_invalid$'):
        celery.tasks['dailydot.infrastructure_probe'](value)
    connect.assert_not_called()


def test_probe_disabled_by_default(monkeypatch):
    app, celery = make_celery(monkeypatch, probe=False)
    with pytest.raises(ValueError,
                       match='^infrastructure_probe_disabled$'):
        celery.tasks['dailydot.infrastructure_probe']('a' * 32)


@pytest.mark.parametrize('failure', [False, True])
def test_probe_fake_connection_close_and_redaction(
        monkeypatch, caplog, failure):
    app, celery = make_celery(monkeypatch)
    connection = Mock()
    connection.execute.return_value.scalar_one.return_value = 1
    if failure:
        connection.execute.side_effect = RuntimeError(
            'mysql://secret:password@private')
    context = Mock()
    context.__enter__ = Mock(return_value=connection)
    context.__exit__ = Mock(return_value=False)
    engine = Mock()
    engine.connect.return_value = context
    fake_db = Mock(engine=engine)
    monkeypatch.setattr('app.tasks.db', fake_db)
    task = celery.tasks['dailydot.infrastructure_probe']
    if failure:
        with pytest.raises(RuntimeError,
                           match='^infrastructure_probe_failed$'):
            task('b' * 32)
    else:
        task('b' * 32)
    assert engine.connect.call_count == 1
    assert str(connection.execute.call_args.args[0]) == 'SELECT 1'
    context.__exit__.assert_called_once()
    assert 'password' not in caplog.text and 'private' not in caplog.text
    assert not has_app_context()


def test_json_allowed_pickle_rejected(monkeypatch):
    app, celery = make_celery(monkeypatch)
    for serializer in ['json', 'pickle']:
        content_type, encoding, payload = dumps(
            {'x': 1}, serializer=serializer)
        if serializer == 'json':
            assert loads(payload, content_type, encoding,
                         accept={'application/json'}) == {'x': 1}
        else:
            with pytest.raises(ContentDisallowed):
                loads(payload, content_type, encoding,
                      accept={'application/json'})
