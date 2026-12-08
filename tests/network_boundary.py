"""Python-level test I/O guards; not an OS sandbox or CI authentication."""

from contextvars import ContextVar
from ipaddress import IPv4Address, IPv4Network
import os
from pathlib import Path
import re
import socket
import sqlite3
import sqlite3.dbapi2
import sys
from threading import Lock
from weakref import WeakKeyDictionary

import pymysql
import requests
from flask import current_app, has_app_context
from sqlalchemy.engine import Engine, make_url

from app.testing_database import (
    _MYSQL_TARGETS,
    configure_testing_database,
    engine_url_matches_test_database_url,
    validate_testing_database_config,
)


def mysql_ci_url(environ=None):
    """Require an explicit code-owned profile before validating its exact URL."""
    environ = os.environ if environ is None else environ
    profile = environ.get('TEST_DATABASE_PROFILE')
    if not isinstance(profile, str) or profile not in _MYSQL_TARGETS:
        raise RuntimeError('mysql_ci_requires_runner_profile')
    config = {'TESTING': True}
    configure_testing_database(config, environ)
    return validate_testing_database_config(config)


class _ContainerPeer:
    """A cached endpoint is data, never authority to open a socket.

    Owners must check their current DBAPI/Engine lease before every use.
    Docker topology and network isolation are checked by the outer test runner.
    """
    def __init__(self, url):
        self._url = url
        self._address = None
        self._lock = Lock()

    @property
    def url(self):
        return self._url

    @property
    def address(self):
        return self._address

    def resolve(self, resolver):
        with self._lock:
            if self._address is None:
                try:
                    rows = resolver(self.url.host, self.url.port, socket.AF_INET,
                                    socket.SOCK_STREAM, socket.IPPROTO_TCP, 0)
                    addresses = set()
                    for family, kind, proto, _, address in rows:
                        if (family != socket.AF_INET or kind != socket.SOCK_STREAM
                                or proto != socket.IPPROTO_TCP
                                or type(address) is not tuple or len(address) != 2
                                or address[1] != self.url.port):
                            raise ValueError()
                        ip = IPv4Address(address[0])
                        private = any(ip in IPv4Network(net) for net in
                                      ('10.0.0.0/8', '172.16.0.0/12',
                                       '192.168.0.0/16'))
                        if (not private or ip.is_loopback or ip.is_unspecified
                                or ip.is_multicast or ip.is_reserved
                                or str(ip) != address[0]):
                            raise ValueError()
                        addresses.add((str(ip), address[1]))
                    if len(addresses) != 1:
                        raise ValueError()
                    self._address = addresses.pop()
                except Exception:
                    raise RuntimeError('mysql_ci_connection_failed') from None
            return self._address


def _local_file(filename):
    """Resolve a plain local path without accepting links or SQLite URIs."""
    try:
        path = Path(filename).absolute()
        if (path.anchor.startswith(('\\\\', '//'))
                or any(':' in part for part in path.parts[1:])
                or path.resolve() != path):
            return None
        if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
            return None
        return path
    except (OSError, RuntimeError, ValueError):
        return None


def _coverage_data_file():
    coverage = sys.modules.get('coverage')
    active = coverage.Coverage.current() if coverage else None
    if active is None:
        return None
    path = _local_file(active.config.data_file)
    # Reserve coverage names. An override pointing at a business DB is not
    # authorization to open it through the test boundary.
    if path and re.fullmatch(r'\.coverage(?:\.[a-zA-Z0-9_-]+)?', path.name):
        return path
    return None


def _coverage_sqlite_allowed(database, base, caller, uri):
    storage = sys.modules.get('coverage.sqlitedb')
    if base is None or storage is None:
        return False
    journal_probe = getattr(storage, 'check_hot_journal', None)
    if caller.f_code is storage.SqliteDb._connect.__code__:
        filename = caller.f_locals['self'].filename
    elif journal_probe and caller.f_code is journal_probe.__code__:
        filename = caller.f_locals['filename']
    else:
        return False
    path = _local_file(filename)
    if path is None or path.parent != base.parent:
        return False
    if path != base:
        # pytest-cov saves a process-specific shard and a combine file.
        host = re.escape(socket.gethostname().replace('.', '_'))
        suffix = rf'\.{host}\.pid{os.getpid()}\.X[a-zA-Z0-9]+x(?:\.H[a-zA-Z0-9]+h)?(?:\.combine)?'
        if not re.fullmatch(re.escape(base.name) + suffix, path.name):
            return False
    if database == filename:
        return True
    return uri and database in (
        path.as_uri() + '?mode=ro', path.as_uri() + '?mode=ro&immutable=1',
    )


class NetworkBoundary:
    def __init__(self):
        self.attempts = []
        self._engine_scope = ContextVar('network_engine_scope', default=None)
        self._driver_scope = ContextVar('network_driver_scope', default=None)
        self._bindings = WeakKeyDictionary()
        self._bindings_lock = Lock()

    def deny(self, *args, **kwargs):
        self.attempts.append('forbidden_test_io')
        raise AssertionError('external_io_forbidden')

    def mysql_url(self):
        try:
            return mysql_ci_url()
        except RuntimeError:
            return None

    def _binding(self, engine, url):
        with self._bindings_lock:
            entry = self._bindings.get(engine)
            if entry is None:
                entry = (url, engine.pool, _ContainerPeer(url))
                self._bindings[engine] = entry
            if entry[0] != url or entry[1] is not engine.pool:
                return self.deny()
            return entry

    def _container_state(self, url):
        scope = self._driver_scope.get()
        if (scope is None or scope != self._engine_scope.get()
                or scope[1] != url or not self.engine_allowed(scope[0])):
            return self.deny()
        return self._binding(scope[0], url)[2]

    def tcp_allowed(self, address, sock=None):
        url = self.mysql_url()
        scope = self._driver_scope.get()
        if scope is not None and scope[1] != url:
            return False
        if url is not None and url.host == 'mysql':
            peer = self._container_state(url)
            target = peer.address if sock is not None else (url.host, url.port)
            return (target is not None and address == target
                    and (sock is None or (
                        sock.family == socket.AF_INET
                        and sock.type == socket.SOCK_STREAM
                        and sock.proto in (0, socket.IPPROTO_TCP))))
        return (
            url is not None and isinstance(address, tuple) and len(address) == 2
            and address == (url.host, url.port)
            and (sock is None or (
                sock.family == socket.AF_INET and sock.type == socket.SOCK_STREAM
                and sock.proto in (0, socket.IPPROTO_TCP)
            ))
        )

    def engine_allowed(self, engine):
        if engine.url == make_url('sqlite:///:memory:'):
            return True
        url = self.mysql_url()
        if url is None or not engine_url_matches_test_database_url(engine.url, url):
            return False
        if has_app_context():
            try:
                return validate_testing_database_config(current_app.config) == url
            except RuntimeError:
                return False
        return True

    def install(self, patch):
        """Install before collection or per test using pytest.MonkeyPatch."""
        original_connect = socket.socket.connect
        original_connect_ex = socket.socket.connect_ex
        original_create = socket.create_connection
        original_dns = socket.getaddrinfo
        original_engine_connect = Engine.connect
        original_raw = Engine.raw_connection
        original_sqlite = sqlite3.dbapi2.connect
        original_mysql = pymysql.connections.Connection.connect
        coverage_data_file = _coverage_data_file()

        def connect(sock, address):
            if not self.tcp_allowed(address, sock):
                return self.deny()
            return original_connect(sock, address)

        def connect_ex(sock, address):
            if not self.tcp_allowed(address, sock):
                return self.deny()
            return original_connect_ex(sock, address)

        def create_connection(address, *args, **kwargs):
            if not self.tcp_allowed(address) or kwargs.get('source_address') is not None:
                return self.deny()
            if len(args) > 1 and args[1] is not None:
                return self.deny()
            return original_create(address, *args, **kwargs)

        def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
            url = self.mysql_url()
            scope = self._driver_scope.get()
            if (url is None or (scope is not None and scope[1] != url)
                    or (host, port) != (url.host, url.port)
                    or family not in (0, socket.AF_INET)
                    or type not in (0, socket.SOCK_STREAM)
                    or proto not in (0, socket.IPPROTO_TCP) or flags != 0):
                return self.deny()
            address = (host, port)
            if url.host == 'mysql':
                address = self._container_state(url).resolve(original_dns)
            return [(socket.AF_INET, socket.SOCK_STREAM,
                     socket.IPPROTO_TCP, '', address)]

        def with_engine(operation, engine, args, kwargs):
            if not self.engine_allowed(engine):
                return self.deny()
            url = self.mysql_url()
            if (url is None or url.host != 'mysql'
                    or engine.url == make_url('sqlite:///:memory:')):
                return operation(engine, *args, **kwargs)
            scope = self._engine_scope.get()
            if scope is not None and scope != (engine, url):
                return self.deny()
            self._binding(engine, url)
            token = self._engine_scope.set((engine, url))
            try:
                return operation(engine, *args, **kwargs)
            finally:
                self._engine_scope.reset(token)

        def engine_connect(engine, *args, **kwargs):
            return with_engine(original_engine_connect, engine, args, kwargs)

        def raw_connection(engine, *args, **kwargs):
            return with_engine(original_raw, engine, args, kwargs)

        def sqlite_connect(database, *args, **kwargs):
            if database != ':memory:':
                caller = sys._getframe(1)
                # Per-test guards can wrap the session guard. Both check the
                # original caller and their own captured coverage target.
                while caller.f_code is sqlite_connect.__code__:
                    caller = caller.f_back
                if not _coverage_sqlite_allowed(database, coverage_data_file, caller, kwargs.get('uri') is True):
                    return self.deny()
            return original_sqlite(database, *args, **kwargs)

        def mysql_connect(connection, sock=None):
            url = self.mysql_url()
            expected_password = url.password.encode('latin1') if url else None
            if (url is None or sock is not None
                    or connection.host != url.host or connection.port != url.port
                    or connection.user != url.username or connection.db != url.database
                    or connection.password != expected_password
                    or connection.unix_socket or connection.bind_address):
                return self.deny()
            # Never include a driver's connection exception (or its credentials)
            # in the pytest traceback. A failed connection must still fail.
            token = None
            if url.host == 'mysql':
                scope = self._engine_scope.get()
                if scope is None or scope[1] != url:
                    return self.deny()
                token = self._driver_scope.set(scope)
            try:
                return original_mysql(connection)
            except Exception:
                raise RuntimeError('mysql_ci_connection_failed') from None
            finally:
                if token is not None:
                    self._driver_scope.reset(token)

        patch.setattr(socket.socket, 'connect', connect)
        patch.setattr(socket.socket, 'connect_ex', connect_ex)
        patch.setattr(socket, 'create_connection', create_connection)
        patch.setattr(socket, 'getaddrinfo', getaddrinfo)
        for name in ('gethostbyname', 'gethostbyname_ex',
                     'gethostbyaddr', 'getnameinfo'):
            patch.setattr(socket, name, self.deny)
        patch.setattr(socket.socket, 'sendto', self.deny)
        patch.setattr(Engine, 'connect', engine_connect)
        patch.setattr(Engine, 'raw_connection', raw_connection)
        patch.setattr(sqlite3, 'connect', sqlite_connect)
        patch.setattr(sqlite3.dbapi2, 'connect', sqlite_connect)
        patch.setattr(pymysql.connections.Connection, 'connect', mysql_connect)
        patch.setattr(requests.sessions.Session, 'request', self.deny)


def redact_credentials(value):
    """Redact current CI credentials from pytest failures and captured output."""
    value = str(value)
    raw = os.environ.get('TEST_DATABASE_URL', '')
    if raw:
        value = value.replace(raw, '[REDACTED_TEST_DATABASE_URL]')
        try:
            password = make_url(raw).password
        except Exception:
            password = None
        if password:
            value = value.replace(password, '[REDACTED_TEST_PASSWORD]')
    return value


def redact_test_report(report):
    """Keep pytest skip tuples intact, including for -ra and JUnit consumers."""
    if isinstance(report.longrepr, tuple):
        path, line, reason = report.longrepr
        report.longrepr = (redact_credentials(path), line, redact_credentials(reason))
    elif report.longrepr:
        original = str(report.longrepr)
        redacted = redact_credentials(original)
        if redacted != original:
            report.longrepr = redacted
    report.sections = [(name, redact_credentials(value)) for name, value in report.sections]
