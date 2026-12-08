"""Allowlist tests use fake transport functions: never open a MySQL socket."""

import os
from pathlib import Path
import socket
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pymysql
import pytest
import requests
from flask import Flask
from sqlalchemy.engine import Engine, make_url

from tests.mysql_ci import REQUIRED_PRIVILEGES, validate_grants
from tests.network_boundary import NetworkBoundary, mysql_ci_url, redact_credentials, redact_test_report


MYSQL = 'mysql+pymysql://dailydot_test:fake-ci-password@127.0.0.1:3306/dailydot_test'
ENV = dict(GITHUB_ACTIONS='true', TEST_DATABASE_PROFILE='github-runner-mysql',
           TEST_DATABASE_ALLOW_MYSQL='1', TEST_DATABASE_URL=MYSQL)
DATABASE_GRANT = (', '.join(sorted(REQUIRED_PRIVILEGES))
                  + r" ON `dailydot\_test`.* TO `dailydot_test`@`%`")


@pytest.mark.parametrize('change', [
    {'GITHUB_ACTIONS': ''}, {'GITHUB_ACTIONS': 'false'},
    {'TEST_DATABASE_PROFILE': 'sqlite-memory'},
    {'TEST_DATABASE_PROFILE': 'github-container-mysql'},
    {'TEST_DATABASE_ALLOW_MYSQL': ''}, {'TEST_DATABASE_URL': 'invalid'},
    *[{'TEST_DATABASE_URL': make_url(MYSQL).set(**change).render_as_string(hide_password=False)}
      for change in ({'host': 'remote.invalid'}, {'host': 'localhost'}, {'host': 'mysql'},
                     {'port': 3307}, {'database': 'other'}, {'username': 'root'},
                     {'drivername': 'mysql'}, {'password': ''}, {'query': {'host': 'other'}})],
])
def test_mysql_profile_rejects_self_authorization(change):
    with pytest.raises(RuntimeError):
        mysql_ci_url(dict(ENV, **change))


def test_fixed_runner_profile_and_generic_url_ignored():
    assert mysql_ci_url(dict(ENV, DATABASE_URL='mysql://root@remote/production')) == make_url(MYSQL)


@pytest.fixture
def guarded(monkeypatch):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    originals = {name: Mock(return_value=object()) for name in ('connect', 'create', 'ex', 'engine', 'raw', 'mysql', 'sqlite')}
    originals['ex'].return_value = 23  # Prove the actual result is preserved, not a fake success code.
    monkeypatch.setattr(socket.socket, 'connect', originals['connect'])
    monkeypatch.setattr(socket.socket, 'connect_ex', originals['ex'])
    monkeypatch.setattr(socket, 'create_connection', originals['create'])
    monkeypatch.setattr(Engine, 'connect', originals['engine'])
    monkeypatch.setattr(Engine, 'raw_connection', originals['raw'])
    monkeypatch.setattr(pymysql.connections.Connection, 'connect', originals['mysql'])
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', originals['sqlite'])
    boundary = NetworkBoundary()
    boundary.install(monkeypatch)
    return boundary, originals


def fake_socket(family=socket.AF_INET, kind=socket.SOCK_STREAM):
    return SimpleNamespace(family=family, type=kind, proto=0)


def test_only_exact_tcp_endpoint_calls_original(guarded):
    boundary, originals = guarded
    sock = fake_socket()
    target = ('127.0.0.1', 3306)
    socket.socket.connect(sock, target)
    assert socket.socket.connect_ex(sock, target) == 23
    socket.create_connection(target, timeout=1)
    originals['connect'].assert_called_once_with(sock, target)
    originals['ex'].assert_called_once_with(sock, target)
    originals['create'].assert_called_once_with(target, timeout=1)
    assert boundary.attempts == []


@pytest.mark.parametrize('method,address,sock', [
    ('connect', ('127.0.0.1', 3307), fake_socket()),
    ('connect_ex', ('remote.invalid', 3306), fake_socket()),
    ('connect', ('localhost', 3306), fake_socket()),
    ('connect', ('127.0.0.1', 3306), fake_socket(kind=socket.SOCK_DGRAM)),
    ('connect', ('127.0.0.1', 3306), fake_socket(family=socket.AF_INET6)),
    ('sendto', ('127.0.0.1', 3306), fake_socket(kind=socket.SOCK_DGRAM)),
])
def test_other_socket_operations_blocked_and_recorded(guarded, method, address, sock):
    boundary, originals = guarded
    with pytest.raises(AssertionError, match='external_io_forbidden'):
        if method == 'sendto':
            socket.socket.sendto(sock, b'x', address)
        else:
            getattr(socket.socket, method)(sock, address)
    assert boundary.attempts == ['forbidden_test_io']
    for original in originals.values():
        original.assert_not_called()


def test_sqlite_profile_blocks_mysql_even_on_loopback(guarded, monkeypatch):
    boundary, originals = guarded
    monkeypatch.setenv('TEST_DATABASE_PROFILE', 'sqlite-memory')
    for method in ('connect', 'connect_ex'):
        with pytest.raises(AssertionError):
            getattr(socket.socket, method)(fake_socket(), ('127.0.0.1', 3306))
    with pytest.raises(AssertionError):
        socket.create_connection(('127.0.0.1', 3306))
    assert len(boundary.attempts) == 3
    originals['connect'].assert_not_called()
    originals['ex'].assert_not_called()
    originals['create'].assert_not_called()


@pytest.mark.parametrize('url', [MYSQL, make_url(MYSQL).set(query={'charset': 'utf8mb4'}), 'sqlite:///:memory:'])
def test_engine_connect_and_raw_allow_validated_targets(guarded, url):
    boundary, originals = guarded
    engine = SimpleNamespace(url=make_url(url))
    Engine.connect(engine)
    Engine.raw_connection(engine)
    originals['engine'].assert_called_once_with(engine)
    originals['raw'].assert_called_once_with(engine)
    assert boundary.attempts == []


@pytest.mark.parametrize('url', [
    'sqlite:///never-open.db', 'sqlite:///:memory:?mode=memory',
    'mysql+pymysql://root:fake@127.0.0.1:3306/dailydot_test',
    *[make_url(MYSQL).set(**change) for change in (
        {'query': {'charset': 'utf8'}},
        {'query': {'charset': ('utf8mb4', 'utf8mb4')}},
        {'query': {'charset': 'utf8mb4', 'extra': 'value'}},
        {'query': {'unix_socket': '/tmp/mysql.sock'}},
        {'host': 'remote.invalid'}, {'port': 3307}, {'username': 'other'},
        {'password': 'different-fake-password'}, {'database': 'other'},
    )],
])
def test_engine_connect_and_raw_reject_untrusted_targets(guarded, url):
    boundary, originals = guarded
    engine = SimpleNamespace(url=make_url(url))
    for operation in (Engine.connect, Engine.raw_connection):
        with pytest.raises(AssertionError):
            operation(engine)
    assert len(boundary.attempts) == 2
    originals['engine'].assert_not_called()
    originals['raw'].assert_not_called()


def test_active_app_accepts_only_its_mysql_charset_variant(guarded):
    boundary, originals = guarded
    application = Flask(__name__)
    application.config.update(
        TESTING=True, TEST_DATABASE_PROFILE='github-runner-mysql',
        TEST_DATABASE_ALLOW_MYSQL='1', TEST_DATABASE_GITHUB_ACTIONS='true',
        SQLALCHEMY_DATABASE_URI=MYSQL,
    )
    engine = SimpleNamespace(url=make_url(MYSQL).set(query={'charset': 'utf8mb4'}))
    with application.app_context():
        Engine.connect(engine)
        application.config['SQLALCHEMY_DATABASE_URI'] = make_url(MYSQL).set(password='different-fake-password')
        with pytest.raises(AssertionError, match='external_io_forbidden'):
            Engine.raw_connection(engine)
    originals['engine'].assert_called_once_with(engine)
    originals['raw'].assert_not_called()
    assert boundary.attempts == ['forbidden_test_io']


@pytest.mark.parametrize('change', [
    {'SQLALCHEMY_BINDS': {'other': MYSQL}},
    {'SQLALCHEMY_ENGINE_OPTIONS': {'connect_args': {'host': 'remote.invalid'}}},
    {'SQLALCHEMY_DATABASE_URI': 'mysql+pymysql://root:fake@127.0.0.1:3306/other'},
])
def test_active_app_options_and_binds_cannot_authorize_mysql(guarded, change):
    boundary, originals = guarded
    application = Flask(__name__)
    application.config.update(
        TESTING=True, TEST_DATABASE_PROFILE='github-runner-mysql',
        TEST_DATABASE_ALLOW_MYSQL='1', TEST_DATABASE_GITHUB_ACTIONS='true',
        SQLALCHEMY_DATABASE_URI=MYSQL,
    )
    application.config.update(change)
    with application.app_context(), pytest.raises(AssertionError):
        Engine.connect(SimpleNamespace(url=make_url(MYSQL)))
    assert boundary.attempts == ['forbidden_test_io']
    originals['engine'].assert_not_called()


def fake_mysql(**change):
    values = dict(host='127.0.0.1', port=3306, user='dailydot_test', db='dailydot_test',
                  password=b'fake-ci-password', unix_socket=None, bind_address=None)
    return SimpleNamespace(**dict(values, **change))


def test_direct_dbapi_validated_mysql_only(guarded):
    boundary, originals = guarded
    connection = fake_mysql()
    pymysql.connections.Connection.connect(connection)
    originals['mysql'].assert_called_once_with(connection)
    assert boundary.attempts == []


@pytest.mark.parametrize('change', [
    {'host': 'remote.invalid'}, {'port': 3307}, {'user': 'root'}, {'db': 'other'},
    {'password': b'other'}, {'unix_socket': '/tmp/mysql.sock'}, {'bind_address': '127.0.0.1'},
])
def test_direct_dbapi_bypass_rejected(guarded, change):
    boundary, originals = guarded
    with pytest.raises(AssertionError):
        pymysql.connections.Connection.connect(fake_mysql(**change))
    assert len(boundary.attempts) == 1
    originals['mysql'].assert_not_called()


def test_explicit_dbapi_socket_and_sqlite_file_and_http_rejected(guarded):
    boundary, originals = guarded
    with pytest.raises(AssertionError):
        pymysql.connections.Connection.connect(fake_mysql(), sock=object())
    with pytest.raises(AssertionError):
        sqlite3.connect('never-open.db')
    with pytest.raises(AssertionError):
        requests.Session().request('GET', 'https://example.invalid')
    assert len(boundary.attempts) == 3
    originals['mysql'].assert_not_called()
    originals['sqlite'].assert_not_called()


@pytest.fixture
def coverage_guard(monkeypatch, tmp_path):
    """Model coverage's SQLite call sites without making it a test dependency."""
    path = tmp_path / '.coverage.local'
    config = SimpleNamespace(data_file=str(path))
    active = SimpleNamespace(config=config)

    class SqliteDb:
        def __init__(self, filename):
            self.filename = str(filename)

        def _connect(self, database=None):
            return sqlite3.connect(database or self.filename, check_same_thread=False, uri=True)

    def check_hot_journal(filename):
        return sqlite3.connect(Path(filename).as_uri() + '?mode=ro', uri=True)

    monkeypatch.setitem(sys.modules, 'coverage', SimpleNamespace(
        Coverage=SimpleNamespace(current=lambda: active),
    ))
    monkeypatch.setitem(sys.modules, 'coverage.sqlitedb', SimpleNamespace(
        SqliteDb=SqliteDb, check_hot_journal=check_hot_journal,
    ))
    original = Mock(return_value=object())
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', original)
    NetworkBoundary().install(monkeypatch)
    boundary = NetworkBoundary()
    boundary.install(monkeypatch)
    return SimpleNamespace(path=path, config=config, db=SqliteDb, probe=check_hot_journal,
                           original=original, boundary=boundary)


@pytest.mark.parametrize('kind', ['base', 'shard', 'combine', 'read-only', 'journal-probe'])
def test_coverage_storage_can_open_only_its_local_output(coverage_guard, kind):
    guard = coverage_guard
    path = guard.path
    if kind in ('shard', 'combine'):
        host = socket.gethostname().replace('.', '_')
        path = path.with_name(f'{path.name}.{host}.pid{os.getpid()}.Xabc123x')
        if kind == 'combine':
            path = path.with_name(path.name + '.combine')
    if kind == 'journal-probe':
        assert guard.probe(str(path)) is guard.original.return_value
        guard.original.assert_called_once_with(path.as_uri() + '?mode=ro', uri=True)
    else:
        database = path.as_uri() + '?mode=ro&immutable=1' if kind == 'read-only' else str(path)
        assert guard.db(path)._connect(database) is guard.original.return_value
        guard.original.assert_called_once_with(database, check_same_thread=False, uri=True)
    assert guard.boundary.attempts == []


@pytest.mark.parametrize('target', ['another.db', 'nested/.coverage.local', '.coverage.local.unknown',
                                    'file://remote.invalid/test.db?mode=ro'])
def test_coverage_storage_cannot_open_unapproved_paths(coverage_guard, target):
    guard = coverage_guard
    filename = target if target.startswith('file:') else guard.path.parent / target
    with pytest.raises(AssertionError, match='external_io_forbidden'):
        guard.db(filename)._connect()
    guard.original.assert_not_called()
    assert guard.boundary.attempts == ['forbidden_test_io']


def test_direct_sqlite_cannot_open_even_the_configured_coverage_file(coverage_guard):
    guard = coverage_guard
    for connect in (sqlite3.connect, sqlite3.dbapi2.connect):
        with pytest.raises(AssertionError, match='external_io_forbidden'):
            connect(str(guard.path), uri=True)
    with pytest.raises(AssertionError, match='external_io_forbidden'):
        guard.db(guard.path)._connect(guard.path.as_uri() + '?mode=rw')
    guard.original.assert_not_called()
    assert len(guard.boundary.attempts) == 3


def test_coverage_configuration_cannot_authorize_a_business_database(coverage_guard):
    guard = coverage_guard
    guard.config.data_file = str(guard.path.with_name('business.db'))
    with pytest.MonkeyPatch.context() as patch:
        boundary = NetworkBoundary()
        boundary.install(patch)
        with pytest.raises(AssertionError, match='external_io_forbidden'):
            guard.db(guard.config.data_file)._connect()
        assert boundary.attempts == ['forbidden_test_io']
    guard.original.assert_not_called()


def test_mysql_connection_failure_does_not_fallback_or_expose_password(guarded):
    _, originals = guarded
    originals['mysql'].side_effect = RuntimeError('fake-ci-password ' + MYSQL)
    with pytest.raises(RuntimeError, match='^mysql_ci_connection_failed$') as caught:
        pymysql.connections.Connection.connect(fake_mysql())
    assert caught.value.__suppress_context__


def test_failure_output_redacts_connection_credentials(monkeypatch):
    monkeypatch.setenv('TEST_DATABASE_URL', MYSQL)
    output = redact_credentials('failure: ' + MYSQL + ' fake-ci-password')
    assert MYSQL not in output
    assert 'fake-ci-password' not in output


def test_report_redaction_preserves_pytest_skip_tuple(monkeypatch):
    monkeypatch.setenv('TEST_DATABASE_URL', MYSQL)
    report = SimpleNamespace(longrepr=('test_module.py', 15, 'Skipped: fake-ci-password'),
                             sections=[('Captured stdout', MYSQL)])
    redact_test_report(report)
    assert isinstance(report.longrepr, tuple)
    assert report.longrepr[:2] == ('test_module.py', 15)
    assert 'fake-ci-password' not in report.longrepr[2]
    assert MYSQL not in report.sections[0][1]


def test_report_keeps_rich_traceback_when_no_credentials_are_present():
    original = SimpleNamespace(description='safe traceback')
    report = SimpleNamespace(longrepr=original, sections=[])
    redact_test_report(report)
    assert report.longrepr is original


def test_expected_database_grants_are_accepted():
    assert len(validate_grants(['GRANT USAGE ON *.* TO `dailydot_test`@`%`', 'GRANT ' + DATABASE_GRANT])) == 2


@pytest.mark.parametrize('grants', [
    [], ['GRANT ALL PRIVILEGES ON *.* TO `dailydot_test`@`%`'],
    ['GRANT ' + DATABASE_GRANT + ' WITH GRANT OPTION'],
    ['GRANT SELECT ON `other`.* TO `dailydot_test`@`%`'],
    ['GRANT ' + DATABASE_GRANT.replace(r'\_', '_')],
    ['GRANT ' + DATABASE_GRANT.replace(r'\_', '%')],
    ['GRANT `admin_role` TO `dailydot_test`@`%`'],
    ['GRANT ALL PRIVILEGES ON `dailydot\\_test`.* TO `dailydot_test`@`%`'],
])
def test_excessive_or_ambiguous_grants_rejected(grants):
    with pytest.raises(RuntimeError):
        validate_grants(grants)


# Container cases below never call a real resolver, socket, or database.
CONTAINER = dict(ENV, TEST_DATABASE_PROFILE='github-container-mysql',
                 TEST_DATABASE_URL=MYSQL.replace('127.0.0.1', 'mysql'))
PEER = ('172.23.0.2', 3306)


def dns_row(address=PEER, family=socket.AF_INET):
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', address)


@pytest.mark.parametrize('profile,host', [
    ('github-runner-mysql', '127.0.0.1'),
    ('github-container-mysql', 'mysql'),
])
def test_explicit_profiles_use_shared_exact_configuration(profile, host):
    env = dict(CONTAINER, TEST_DATABASE_PROFILE=profile,
               TEST_DATABASE_URL=make_url(MYSQL).set(host=host))
    assert mysql_ci_url(env).host == host


@pytest.mark.parametrize('change', [
    {'TEST_DATABASE_PROFILE': ''}, {'TEST_DATABASE_PROFILE': 'unknown'},
    {'TEST_DATABASE_PROFILE': 'github-runner-mysql'},
    {'GITHUB_ACTIONS': ''}, {'GITHUB_ACTIONS': 'false'},
    {'TEST_DATABASE_ALLOW_MYSQL': ''},
    *[{'TEST_DATABASE_URL': make_url(CONTAINER['TEST_DATABASE_URL']).set(**value)}
      for value in ({'host': '127.0.0.1'}, {'host': 'remote.invalid'},
                    {'host': '8.8.8.8'}, {'host': '172.23.0.2'},
                    {'port': 3307}, {'database': 'production'},
                    {'username': 'root'}, {'drivername': 'mysql'},
                    {'password': ''}, {'query': {'charset': 'utf8mb4'}},
                    {'query': {'unix_socket': '/fake'}},
                    {'query': {'host': 'remote.invalid'}},
                    {'query': {'charset': ('utf8mb4', 'utf8mb4')}})],
])
def test_container_bad_configuration_precedes_any_io(monkeypatch, change):
    resolver = Mock(side_effect=AssertionError('resolver forbidden'))
    engine = Mock(side_effect=AssertionError('engine forbidden'))
    driver = Mock(side_effect=AssertionError('driver forbidden'))
    monkeypatch.setattr(socket, 'getaddrinfo', resolver)
    monkeypatch.setattr('sqlalchemy.create_engine', engine)
    monkeypatch.setattr(pymysql.connections.Connection, 'connect', driver)
    with pytest.raises(RuntimeError) as exc:
        mysql_ci_url(dict(CONTAINER, **change))
    assert 'fake-ci-password' not in str(exc.value)
    resolver.assert_not_called()
    engine.assert_not_called()
    driver.assert_not_called()


def test_container_missing_profile_and_generic_url_cannot_select_target():
    env = dict(CONTAINER)
    del env['TEST_DATABASE_PROFILE']
    with pytest.raises(RuntimeError):
        mysql_ci_url(env)
    assert mysql_ci_url(dict(CONTAINER, DATABASE_URL='unapproved')).host == 'mysql'


@pytest.fixture
def container_guard(monkeypatch):
    for key, value in CONTAINER.items():
        monkeypatch.setenv(key, value)
    backend = SimpleNamespace(dns=[], tcp=[], drivers=[], engines=[],
                              rows=[dns_row()], failure=None, action=None)

    class FakeEngine:
        url = make_url(CONTAINER['TEST_DATABASE_URL'])

        def __init__(self):
            self.pool = object()

    engine = FakeEngine()
    connection = fake_mysql(host='mysql')

    def resolver(*args):
        backend.dns.append(args)
        if isinstance(backend.rows, Exception):
            raise backend.rows
        return backend.rows

    def tcp(sock, address):
        backend.tcp.append(address)

    def create(address, *args, **kwargs):
        info = socket.getaddrinfo(*address, 0, socket.SOCK_STREAM)[0]
        socket.socket.connect(fake_socket(info[0], info[1]), info[4])
        return 'fake-connected'

    def driver(conn):
        backend.drivers.append(conn)
        if backend.action is not None:
            backend.action()
        result = socket.create_connection((conn.host, conn.port), 1)
        if backend.failure:
            raise backend.failure
        return result

    def engine_connect(instance):
        backend.engines.append(instance)
        return pymysql.connections.Connection.connect(connection)

    monkeypatch.setattr(socket, 'getaddrinfo', resolver)
    monkeypatch.setattr(socket.socket, 'connect', tcp)
    monkeypatch.setattr(socket.socket, 'connect_ex', tcp)
    monkeypatch.setattr(socket, 'create_connection', create)
    monkeypatch.setattr(Engine, 'connect', engine_connect)
    monkeypatch.setattr(Engine, 'raw_connection', engine_connect)
    monkeypatch.setattr(pymysql.connections.Connection, 'connect', driver)
    boundary = NetworkBoundary()
    boundary.install(monkeypatch)
    return SimpleNamespace(boundary=boundary, backend=backend, engine=engine,
                           connection=connection, resolver=resolver)


def assert_no_container_lease(boundary):
    assert boundary._engine_scope.get() is None
    assert boundary._driver_scope.get() is None


def test_container_driver_dns_numeric_tcp_and_pinning(container_guard):
    c = container_guard
    assert Engine.connect(c.engine) == 'fake-connected'
    c.backend.rows = [dns_row(('172.23.0.99', 3306))]
    assert Engine.raw_connection(c.engine) == 'fake-connected'
    assert c.backend.tcp == [PEER, PEER]
    assert len(c.backend.drivers) == len(c.backend.engines) == 2
    assert c.backend.dns == [('mysql', 3306, socket.AF_INET,
                              socket.SOCK_STREAM, socket.IPPROTO_TCP, 0)]
    assert_no_container_lease(c.boundary)
    with pytest.raises(AssertionError):
        socket.socket.connect(fake_socket(), PEER)


@pytest.mark.parametrize('rows', [
    [], [dns_row(), dns_row(('172.23.0.3', 3306))],
    [dns_row(('::1', 3306), socket.AF_INET6)],
    *[[dns_row((ip, 3306))] for ip in
      ('8.8.8.8', '127.0.0.1', '0.0.0.0', '224.0.0.1',
       '240.0.0.1', '100.64.0.1', '169.254.1.2', '192.0.2.1')],
    [dns_row(('172.23.0.2', 3307))],
    [(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, '', PEER)],
    RuntimeError('SYNTHETIC_SECRET_DNS_MESSAGE'),
])
def test_container_dns_rejection_is_safe_and_releases_scopes(container_guard, rows):
    c = container_guard
    c.backend.rows = rows
    with pytest.raises(RuntimeError, match='^mysql_ci_connection_failed$') as exc:
        Engine.connect(c.engine)
    assert 'SYNTHETIC_SECRET' not in str(exc.value)
    assert c.backend.tcp == []
    assert len(c.backend.dns) == len(c.backend.drivers) == 1
    assert_no_container_lease(c.boundary)


def test_container_duplicate_identical_dns_rows_are_one_peer(container_guard):
    c = container_guard
    c.backend.rows = [dns_row(), dns_row()]
    assert Engine.connect(c.engine) == 'fake-connected'
    assert c.backend.tcp == [PEER]


@pytest.mark.parametrize('action', [
    lambda: socket.socket.connect(fake_socket(), ('172.23.0.99', 3306)),
    lambda: socket.getaddrinfo('remote.invalid', 3306),
    lambda: socket.getaddrinfo('mysql', 3307),
    lambda: socket.getaddrinfo('mysql', 3306, socket.AF_INET6),
    lambda: socket.gethostbyname('mysql'),
])
def test_container_other_socket_or_dns_is_not_authorized(container_guard, action):
    c = container_guard
    c.backend.action = action
    with pytest.raises(RuntimeError, match='mysql_ci_connection_failed'):
        Engine.connect(c.engine)
    assert c.backend.tcp == [] and c.backend.dns == []
    assert_no_container_lease(c.boundary)


def test_container_raw_driver_and_dns_have_no_ambient_authority(container_guard):
    c = container_guard
    for action in (
        lambda: socket.getaddrinfo('mysql', 3306),
        lambda: pymysql.connections.Connection.connect(c.connection),
        lambda: socket.create_connection(('mysql', 3306)),
    ):
        with pytest.raises(AssertionError):
            action()
    assert c.backend.drivers == c.backend.dns == c.backend.tcp == []


@pytest.mark.parametrize('mutation', ['pool', 'engine_url', 'profile'])
def test_container_binding_cannot_change(container_guard, monkeypatch, mutation):
    c = container_guard
    Engine.connect(c.engine)
    if mutation == 'pool':
        c.engine.pool = object()
    elif mutation == 'engine_url':
        c.engine.url = c.engine.url.set(host='127.0.0.1')
    else:
        monkeypatch.setenv('TEST_DATABASE_PROFILE', 'github-runner-mysql')
    with pytest.raises(AssertionError):
        Engine.connect(c.engine)
    assert len(c.backend.drivers) == 1 and c.backend.tcp == [PEER]
    assert_no_container_lease(c.boundary)


def test_container_nested_boundaries_restore_on_success_and_exception(container_guard):
    c = container_guard
    outer_connect = Engine.connect
    inner = NetworkBoundary()
    with pytest.MonkeyPatch.context() as patch:
        inner.install(patch)
        assert Engine.connect(c.engine) == 'fake-connected'
        c.backend.failure = RuntimeError('SYNTHETIC_DRIVER_SECRET')
        with pytest.raises(RuntimeError, match='^mysql_ci_connection_failed$'):
            Engine.connect(c.engine)
        assert_no_container_lease(inner)
        assert_no_container_lease(c.boundary)
        with pytest.raises(AssertionError):
            socket.socket.connect(fake_socket(), PEER)
    assert Engine.connect is outer_connect
    c.backend.failure = None
    assert Engine.connect(c.engine) == 'fake-connected'
    assert c.backend.tcp == [PEER] * 3
    assert len(c.backend.dns) == 1


def test_container_guard_cannot_borrow_another_guard_lease(container_guard):
    c = container_guard
    other = NetworkBoundary()

    def unleased():
        with pytest.MonkeyPatch.context() as patch:
            other.install(patch)
            socket.socket.connect(fake_socket(), PEER)

    c.backend.action = unleased
    with pytest.raises(RuntimeError, match='mysql_ci_connection_failed'):
        Engine.connect(c.engine)
    assert c.backend.tcp == []
    assert_no_container_lease(other)
    assert_no_container_lease(c.boundary)


def test_container_first_resolution_is_serialized_without_sleep(container_guard, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event
    c = container_guard
    entered, release = Event(), Event()
    together = Barrier(2)
    c.backend.action = lambda: together.wait(timeout=5)
    original = c.resolver

    def paused(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)

    # The resolver is captured on install. Add a fresh outer wrapper with this
    # fake resolver while preserving the same fake driver/Engine/socket path.
    peer = c.boundary._binding(c.engine, c.engine.url)[2]
    original_resolve = peer.resolve
    monkeypatch.setattr(peer, 'resolve', lambda resolver: original_resolve(paused))

    def run():
        try:
            return Engine.connect(c.engine)
        finally:
            assert_no_container_lease(c.boundary)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        try:
            assert entered.wait(5)
        finally:
            release.set()
        assert [f.result(timeout=5) for f in futures] == ['fake-connected'] * 2
    assert len(c.backend.dns) == 1 and c.backend.tcp == [PEER] * 2


def test_runner_getaddrinfo_remains_numeric_without_resolver(guarded, monkeypatch):
    boundary, originals = guarded
    # A literal runner endpoint is synthesized by the boundary itself.
    assert socket.getaddrinfo('127.0.0.1', 3306, 0, socket.SOCK_STREAM) == [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('127.0.0.1', 3306))]
    assert boundary.attempts == []


@pytest.mark.parametrize('profile', [None, [], {}, 1, True])
def test_container_profile_non_string_rejected_before_resolver(monkeypatch, profile):
    resolver = Mock(side_effect=AssertionError('must not resolve'))
    monkeypatch.setattr(socket, 'getaddrinfo', resolver)
    with pytest.raises(RuntimeError, match='mysql_ci_requires_runner_profile'):
        mysql_ci_url(dict(CONTAINER, TEST_DATABASE_PROFILE=profile))
    resolver.assert_not_called()


def test_container_sqlite_engine_cannot_issue_mysql_lease(container_guard):
    c = container_guard
    c.engine.url = make_url('sqlite:///:memory:')
    with pytest.raises(AssertionError):
        Engine.connect(c.engine)
    assert c.backend.drivers == c.backend.dns == c.backend.tcp == []
    assert_no_container_lease(c.boundary)


@pytest.mark.parametrize('changed_layer', ['inner', 'outer'])
def test_container_either_nested_binding_change_is_rejected(container_guard, changed_layer):
    c = container_guard
    inner = NetworkBoundary()
    with pytest.MonkeyPatch.context() as patch:
        inner.install(patch)
        assert Engine.connect(c.engine) == 'fake-connected'
        assert inner._bindings[c.engine][2].address == c.boundary._bindings[c.engine][2].address == PEER
        layer = inner if changed_layer == 'inner' else c.boundary
        original = layer._bindings[c.engine]
        layer._bindings[c.engine] = (original[0], object(), original[2])
        try:
            with pytest.raises(AssertionError):
                Engine.connect(c.engine)
        finally:
            layer._bindings[c.engine] = original
        assert_no_container_lease(inner)
        assert_no_container_lease(c.boundary)
        assert len(c.backend.drivers) == 1
    assert Engine.connect(c.engine) == 'fake-connected'


def test_container_all_nested_function_patches_restore_after_error(container_guard):
    originals = (Engine.connect, socket.getaddrinfo,
                 socket.socket.connect, pymysql.connections.Connection.connect)
    outer, inner = NetworkBoundary(), NetworkBoundary()
    with pytest.raises(RuntimeError, match='synthetic_exit'):
        with pytest.MonkeyPatch.context() as first:
            outer.install(first)
            with pytest.MonkeyPatch.context() as second:
                inner.install(second)
                assert Engine.connect(container_guard.engine) == 'fake-connected'
                raise RuntimeError('synthetic_exit')
    assert (Engine.connect, socket.getaddrinfo,
            socket.socket.connect, pymysql.connections.Connection.connect) == originals
    assert_no_container_lease(inner)
    assert_no_container_lease(outer)


@pytest.mark.parametrize('change', [
    {'host': '127.0.0.1'}, {'password': b'SYNTHETIC_WRONG_PASSWORD'},
    {'user': 'root'}, {'db': 'production'},
    {'unix_socket': '/fake'}, {'bind_address': '127.0.0.1'},
])
def test_container_driver_target_mismatch_cannot_resolve(container_guard, change):
    c = container_guard
    for key, value in change.items():
        setattr(c.connection, key, value)
    with pytest.raises(AssertionError, match='external_io_forbidden'):
        Engine.connect(c.engine)
    assert c.backend.drivers == c.backend.dns == c.backend.tcp == []
    assert_no_container_lease(c.boundary)


def test_container_authentication_failure_has_no_fallback_or_credentials(container_guard):
    c = container_guard
    c.backend.failure = pymysql.err.OperationalError(
        1045, 'SYNTHETIC_AUTH_SECRET fake-ci-password')
    with pytest.raises(RuntimeError, match='^mysql_ci_connection_failed$') as exc:
        Engine.connect(c.engine)
    assert 'SYNTHETIC_AUTH_SECRET' not in str(exc.value)
    assert 'fake-ci-password' not in str(exc.value)
    assert len(c.backend.engines) == len(c.backend.drivers) == len(c.backend.dns) == 1
    assert c.backend.tcp == [PEER]
    assert_no_container_lease(c.boundary)
