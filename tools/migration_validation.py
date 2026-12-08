"""Command admission for owned SQLite files, independent of the application factory.

Only EMPTY, INITIAL, ALIGNED, CHAT and the pinned admission HEAD are admitted. This module is inert on
import. The process-local guards are intended for a dedicated verifier process,
not for concurrent application threads or hostile Python code in that process.
"""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time
import hashlib
from itertools import permutations
import ast
import os
from pathlib import Path
import re
import socket
import sqlite3
import sqlite3.dbapi2
import stat
import sys
import tempfile
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
REVISION = "df8b049a3e7e"
ALIGNED_REVISION = "9a097b8e080b"
CHAT_REVISION = "716951abf77d"
GATE_REVISION = "4f8879db2fc9"
HEAD_REVISION = "b731e2c490af"
REPORT_FILE = "b731e2c490af_add_report_tasks.py"
REPORT_HASH = "cd88e7cbc01f504b4c7457228a62b62d2b07db634f884719476da4de528544cd"
GATE_FILE = "4f8879db2fc9_add_agent_admission_gate.py"
GATE_HASH = "a66551e75f155900870df2f7628dc29df3ca1a2a7a5701a9624bb58a17df1ebd"
CHAT_FILE = '716951abf77d_add_agent_conversations.py'
CHAT_HASH = '3dcb81c1546d7c3ec34717a7c3124bdeb4794fc075635968a5a5b69dab5103d9'
FORWARD_FILE = "9a097b8e080b_align_orm_schema_and_preserve_unknown_.py"
FORWARD_HASH = "68983551b82cc3d288ef5a18e5be8a406c932e7fc013bae17aa32cd4ffd11028"
INITIAL_HASH = "04a07055253abadbbc580b61052510c22344b635a0f8b8a26a1df02b08ae33f1"
_COLUMNS = {
    "users": [("id", "INTEGER", 1), ("username", "VARCHAR(64)", 1),
              ("email", "VARCHAR(120)", 1), ("password_hash", "VARCHAR(256)", 0)],
    "habits": [("id", "INTEGER", 1), ("habit_name", "VARCHAR(64)", 1),
               ("icon", "VARCHAR(32)", 1), ("frequency", "VARCHAR(64)", 0),
               ("time_period", "VARCHAR(64)", 0), ("note", "VARCHAR(1024)", 0), ("user_id", "INTEGER", 1)],
    "todos": [("id", "INTEGER", 1), ("event", "VARCHAR(64)", 1), ("date", "VARCHAR(16)", 1),
              ("time", "VARCHAR(16)", 1), ("note", "VARCHAR(1024)", 0),
              ("created_at", "DATETIME", 1), ("user_id", "INTEGER", 1)],
    "records": [("id", "INTEGER", 1), ("datetime", "DATE", 1),
                ("habit_id", "INTEGER", 1), ("note", "VARCHAR(1024)", 0)],
    "alembic_version": [("version_num", "VARCHAR(32)", 1)],
}
_INDEXES = {
    "users": {"ix_users_username": (1, ("username",)), "ix_users_email": (1, ("email",))},
    "habits": {"ix_habits_habit_name": (0, ("habit_name",)), "ix_habits_user_id": (0, ("user_id",))},
    "todos": {"ix_todos_event": (1, ("event",)), "ix_todos_user_id": (0, ("user_id",))},
    "records": {"ix_records_habit_id": (0, ("habit_id",))},
    "alembic_version": {},
}
_FOREIGN = {"habits": ("user_id", "users", "id"), "todos": ("user_id", "users", "id"),
            "records": ("habit_id", "habits", "id")}
_HEAD_COLUMNS = {name: list(columns) for name, columns in _COLUMNS.items()}
_HEAD_COLUMNS["records"] = [
    ("id", "INTEGER", 1), ("checkin_date", "DATE", 1), ("habit_id", "INTEGER", 1),
    ("note", "VARCHAR(1024)", 0), ("checkin_time", "TIME", 0),
]
_HEAD_COLUMNS["todos"] = _COLUMNS["todos"] + [("completed", "BOOLEAN", 1)]
_HEAD_COLUMNS["cards"] = [
    ("id", "INTEGER", 1), ("date", "DATE", 1), ("user_id", "INTEGER", 1),
    ("image_url", "VARCHAR(255)", 0), ("quote", "VARCHAR(255)", 0),
    ("weekday", "VARCHAR(10)", 0), ("streak", "INTEGER", 1), ("habits_completed", "INTEGER", 1),
]
_HEAD_INDEXES = {name: dict(indexes) for name, indexes in _INDEXES.items()}
_HEAD_INDEXES["todos"]["ix_todos_event"] = (0, ("event",))
_HEAD_INDEXES["cards"] = {"ix_cards_user_id": (0, ("user_id",))}
_HEAD_FOREIGN = {**_FOREIGN, "cards": ("user_id", "users", "id")}

_CHAT_COLUMNS = {
    **_HEAD_COLUMNS,
    **{
        'chat_messages': [
            (
                'id',
                'INTEGER',
                1,
            ),
            (
                'turn_id',
                'INTEGER',
                1,
            ),
            (
                'position',
                'INTEGER',
                1,
            ),
            (
                'role',
                'VARCHAR(16)',
                1,
            ),
            (
                'content',
                'TEXT',
                0,
            ),
            (
                'tool_calls',
                'JSON',
                0,
            ),
            (
                'tool_call_id',
                'VARCHAR(100)',
                0,
            ),
            (
                'tool_name',
                'VARCHAR(64)',
                0,
            ),
            (
                'created_at',
                'DATETIME',
                1,
            ),
        ],
        'chat_turns': [
            (
                'id',
                'INTEGER',
                1,
            ),
            (
                'conversation_id',
                'VARCHAR(32)',
                1,
            ),
            (
                'turn_no',
                'INTEGER',
                1,
            ),
            (
                'client_request_id',
                'VARCHAR(32)',
                1,
            ),
            (
                'request_digest',
                'VARCHAR(64)',
                1,
            ),
            (
                'status',
                'VARCHAR(16)',
                1,
            ),
            (
                'created_at',
                'DATETIME',
                1,
            ),
            (
                'finished_at',
                'DATETIME',
                0,
            ),
            (
                'error_code',
                'VARCHAR(64)',
                0,
            ),
        ],
        'conversations': [
            (
                'id',
                'VARCHAR(32)',
                1,
            ),
            (
                'user_id',
                'INTEGER',
                1,
            ),
            (
                'title',
                'VARCHAR(120)',
                1,
            ),
            (
                'created_at',
                'DATETIME',
                1,
            ),
            (
                'updated_at',
                'DATETIME',
                1,
            ),
            (
                'next_turn_no',
                'INTEGER',
                1,
            ),
            (
                'active_request_id',
                'VARCHAR(32)',
                0,
            ),
            (
                'active_started_at',
                'DATETIME',
                0,
            ),
            (
                'archived_at',
                'DATETIME',
                0,
            ),
        ],
    },
}
_CHAT_INDEXES = {
    **_HEAD_INDEXES,
    **{
        'chat_messages': {
            'ix_chat_messages_turn': (
                0,
                (
                    'turn_id',
                ),
            ),
        },
        'chat_turns': {
            'ix_chat_turns_conversation': (
                0,
                (
                    'conversation_id',
                ),
            ),
        },
        'conversations': {
            'ix_conversations_owner_updated': (
                0,
                (
                    'user_id',
                    'updated_at',
                    'id',
                ),
            ),
        },
    },
}
_CHAT_UNIQUES = {
    'chat_messages': [
        (
            'u',
            (
                1,
                (
                    'turn_id',
                    'position',
                ),
            ),
        ),
    ],
    'chat_turns': [
        (
            'u',
            (
                1,
                (
                    'conversation_id',
                    'turn_no',
                ),
            ),
        ),
        (
            'u',
            (
                1,
                (
                    'conversation_id',
                    'client_request_id',
                ),
            ),
        ),
    ],
    'conversations': [
        (
            'pk',
            (
                1,
                (
                    'id',
                ),
            ),
        ),
    ],
}
_CHAT_FOREIGN = {
    **_HEAD_FOREIGN,
    **{
        'chat_messages': (
            'turn_id',
            'chat_turns',
            'id',
        ),
        'chat_turns': (
            'conversation_id',
            'conversations',
            'id',
        ),
        'conversations': (
            'user_id',
            'users',
            'id',
        ),
    },
}

_OWNED = {}


def _linux_mount_is_local(path, mountinfo):
    mounts = []
    for line in mountinfo.splitlines():
        fields = line.split()
        divider = fields.index("-")
        mount = fields[4]
        for encoded, decoded in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
            mount = mount.replace(encoded, decoded)
        if str(path) == mount or str(path).startswith(mount.rstrip("/") + "/"):
            mounts.append((len(mount), fields[divider + 1]))
    supported = {"ext2", "ext3", "ext4", "xfs", "btrfs", "tmpfs", "ramfs", "overlay", "zfs"}
    return bool(mounts and max(mounts)[1] in supported)


class MigrationValidationError(RuntimeError):
    """A fixed error code without file paths, data, credentials or SQL."""


def _require(condition, code):
    if not condition:
        raise MigrationValidationError(code)


def _identity(path, directory=False):
    return _stat_identity(path.lstat(), directory=directory)


def _stat_identity(info, directory=False):
    _require(not stat.S_ISLNK(info.st_mode)
             and not (getattr(info, "st_file_attributes", 0) & 0x400), "unsafe_target_link")
    _require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode), "unsafe_target_kind")
    _require(info.st_ino != 0 and (directory or info.st_nlink == 1), "unsafe_target_identity")
    return info.st_dev, info.st_ino


@dataclass(eq=False, frozen=True)
class SQLiteTarget:
    path: Path


def validate_sqlite_target_identity(target):
    _require(target in _OWNED, "unowned_target")
    owner = _OWNED[target]
    path = owner["path"]
    _require(target.path == path and path.is_absolute() and path.resolve() == path, "target_path_changed")
    _require(not str(path).startswith(("\\\\", "//")) and ":" not in path.name, "unsafe_target_path")
    for directory, expected in owner["directories"]:
        _require(_identity(directory, directory=True) == expected, "target_directory_changed")
    _require(_identity(path) == owner["identity"], "target_file_changed")
    return path


@contextmanager
def create_temporary_sqlite_target():
    temporary = tempfile.TemporaryDirectory(prefix="dailydot-migration-")
    target = None
    directories = []
    directory = None
    path = None
    file_identity = None
    original_error = None
    try:
        # All removal below is explicit and identity-checked, including failures
        # before a target can be entered in the ownership registry.
        temporary._finalizer.detach()
        directory = Path(temporary.name).absolute()
        for parent in (directory, *directory.parents):
            directories.append((parent, _identity(parent, directory=True)))
        _require(directory.resolve() == directory and not str(directory).startswith(("\\\\", "//")),
                 "unsafe_target_directory")
        if os.name == "nt":
            import ctypes
            _require(ctypes.windll.kernel32.GetDriveTypeW(str(directory.anchor)) == 3,
                     "target_requires_local_drive")
        else:
            _require(sys.platform == "linux", "unsupported_target_platform")
            mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
            _require(_linux_mount_is_local(directory, mountinfo), "target_requires_local_mount")
        path = directory / "dailydot_migration.sqlite3"
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        file_error = None
        try:
            # The descriptor identifies the file actually created by O_EXCL.
            # A path lookup alone could authorize a replacement file.
            file_identity = _stat_identity(os.fstat(descriptor))
        except BaseException as error:
            file_error = error
            raise
        finally:
            try:
                os.close(descriptor)
            except OSError:
                if file_error is None:
                    raise MigrationValidationError("temporary_file_close_failed") from None
                file_error.add_note("temporary_file_close_failed")
        _require(_identity(path) == file_identity, "target_file_changed")
        target = SQLiteTarget(path)
        _OWNED[target] = {
            "temporary": temporary, "path": path, "identity": file_identity,
            "directories": directories, "admitted": False, "boundary": None,
            "app": None, "engine": None, "creator": None,
        }
        validate_sqlite_target_identity(target)
        yield target
    except BaseException as error:
        original_error = error
        raise
    finally:
        try:
            if target is not None and target in _OWNED:
                cleanup_temporary_target(target)
            else:
                _cleanup_incomplete_target(directory, directories, path, file_identity)
        except Exception:
            if original_error is None:
                raise MigrationValidationError("temporary_resource_cleanup_failed") from None
            original_error.add_note("temporary_resource_cleanup_failed")
        finally:
            temporary._finalizer.detach()


def _cleanup_incomplete_target(directory, directories, path, file_identity):
    _require(directory is not None and directory.resolve() == directory
             and [p for p, _ in directories] == [directory, *directory.parents],
             "incomplete_directory_identity")
    for parent, expected in directories:
        _require(_identity(parent, directory=True) == expected, "target_directory_changed")
    entries = list(directory.iterdir())
    if file_identity is not None:
        _require(entries == [path] and _identity(path) == file_identity, "target_file_changed")
        path.unlink()
    else:
        _require(not entries, "unknown_cleanup_object")
    directory.rmdir()


def cleanup_temporary_target(target):
    owner = _OWNED.get(target)
    _require(owner is not None, "unowned_target")
    try:
        if owner["app"] is not None:
            from app.extensions import db
            with owner["app"].app_context():
                db.session.remove()
        if owner["engine"] is not None:
            owner["engine"].dispose()
        path = validate_sqlite_target_identity(target)
        allowed = {path.name, path.name + "-journal", path.name + "-wal", path.name + "-shm"}
        entries = list(path.parent.iterdir())
        _require(all(p.name in allowed for p in entries), "unknown_cleanup_object")
        for entry in entries:
            _identity(entry)
        for entry in entries:
            entry.unlink()
        path.parent.rmdir()
    finally:
        # Avoid TemporaryDirectory's implicit recursive fallback on an unsafe path.
        owner["temporary"]._finalizer.detach()
        _OWNED.pop(target, None)


def _authorize(action, arg1, arg2, database, source):
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() == "load_extension":
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA and (arg1 or "").lower() in {
        "writable_schema", "temp_store_directory", "data_store_directory",
    }:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


class SQLiteBoundary:
    """Process-local deny guards. Use only inside the standalone subprocess."""
    def __init__(self, target):
        self.target = target
        self.stack = ExitStack()
        self.attempts = []
        self.connections = []
        self.creating_app = False

    def deny(self, *args, **kwargs):
        self.attempts.append("forbidden_io")
        raise MigrationValidationError("forbidden_migration_io")

    def __enter__(self):
        validate_sqlite_target_identity(self.target)
        # This context is dedicated to the verifier process. Remove external
        # application settings before importing app.config indirectly.
        for name in ("DATABASE_URL", "TEST_DATABASE_URL", "SQLALCHEMY_DATABASE_URI",
                     "FLASK_APP", "FLASK_ENV", "SECRET_KEY"):
            if name in os.environ:
                del os.environ[name]
        owner = _OWNED[self.target]
        _require(owner["boundary"] is None, "boundary_already_active")
        import sqlalchemy as sa
        import requests
        import pymysql
        original_sqlite = sqlite3.dbapi2.connect
        original_engine_init = sa.engine.Engine.__init__
        original_connect = sa.engine.Engine.connect
        original_raw = sa.engine.Engine.raw_connection

        def connect(database, *args, **kwargs):
            expected = validate_sqlite_target_identity(self.target)
            _require(database == str(expected) and not args
                     and (not kwargs or (set(kwargs) == {"check_same_thread"}
                                         and kwargs["check_same_thread"] is False)),
                     "sqlite_connection_forbidden")
            connection = original_sqlite(database, **kwargs)
            self.connections.append(connection)
            validate_sqlite_target_identity(self.target)
            connection.execute("PRAGMA foreign_keys=ON")
            _require(connection.execute("PRAGMA foreign_keys").fetchone() == (1,), "sqlite_fk_disabled")
            connection.enable_load_extension(False)
            connection.set_authorizer(_authorize)
            return connection

        def engine_init(engine, pool, dialect, url, logging_name=None, echo=None,
                        query_cache_size=500, execution_options=None, hide_parameters=False):
            _require(self.creating_app and owner["admitted"] and owner["engine"] is None,
                     "engine_creation_not_authorized")
            _require(url.drivername == "sqlite" and not url.query and url.database == str(
                validate_sqlite_target_identity(self.target)), "engine_target_forbidden")
            original_engine_init(engine, pool, dialect, url, logging_name=logging_name, echo=echo,
                                 query_cache_size=query_cache_size, execution_options=execution_options,
                                 hide_parameters=hide_parameters)
            owner["engine"] = engine
            owner["creator"] = engine.pool._creator

        def check_engine(engine):
            _require(engine is owner["engine"], "engine_identity_changed")
            validate_sqlite_target_identity(self.target)
            _require(engine.url == sa.engine.URL.create("sqlite", database=str(self.target.path))
                     and engine.pool._creator is owner["creator"], "engine_target_changed")

        def engine_connect(engine, *args, **kwargs):
            check_engine(engine)
            return original_connect(engine, *args, **kwargs)

        def raw_connection(engine, *args, **kwargs):
            check_engine(engine)
            return original_raw(engine, *args, **kwargs)

        try:
            for name in ("connect", "connect_ex", "sendto", "send", "sendall"):
                self.stack.enter_context(patch.object(socket.socket, name, self.deny))
            for name in ("create_connection", "getaddrinfo", "gethostbyname", "gethostbyname_ex",
                         "gethostbyaddr", "getnameinfo"):
                self.stack.enter_context(patch.object(socket, name, self.deny))
            self.stack.enter_context(patch.object(requests.sessions.Session, "request", self.deny))
            self.stack.enter_context(patch.object(pymysql.connections.Connection, "connect", self.deny))
            self.stack.enter_context(patch.object(sqlite3, "connect", connect))
            self.stack.enter_context(patch.object(sqlite3.dbapi2, "connect", connect))
            self.stack.enter_context(patch.object(sqlite3, "Connection", self.deny))
            self.stack.enter_context(patch.object(sqlite3.dbapi2, "Connection", self.deny))
            self.stack.enter_context(patch.object(sa.engine.Engine, "__init__", engine_init))
            self.stack.enter_context(patch.object(sa.engine.Engine, "connect", engine_connect))
            self.stack.enter_context(patch.object(sa.engine.Engine, "raw_connection", raw_connection))
            owner["boundary"] = self
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *exc):
        try:
            owner = _OWNED[self.target]
            if owner["engine"] is not None:
                owner["engine"].dispose()
            for connection in self.connections:
                connection.close()
        finally:
            _OWNED[self.target]["boundary"] = None
            self.stack.close()
        _require(not self.attempts, "forbidden_migration_io_recorded")


@contextmanager
def _connection(target):
    validate_sqlite_target_identity(target)
    _require(_OWNED[target]["boundary"] is not None, "boundary_required")
    connection = sqlite3.connect(str(target.path))
    try:
        connection.execute("PRAGMA query_only=ON")
        yield connection
    finally:
        connection.close()


def _canonical(sql):
    # Only compare fixed DDL signatures, never transform SQL to execute it.
    return re.sub(r'\s+', '', sql).replace('"', '').lower()


def inspect_database_state(connection):
    databases = connection.execute("PRAGMA database_list").fetchall()
    _require(len(databases) == 1 and databases[0][1] == "main", "unexpected_database")
    objects = connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
    ).fetchall()
    _require(not connection.execute("SELECT name FROM sqlite_temp_master").fetchall(), "temporary_objects")
    return objects


def validate_initial_schema_signature(connection, objects):
    _validate_schema_signature(connection, objects, head=False)


def _validate_schema_signature(connection, objects, *, head, chat=False, gate=False, report=False):
    schema = _CHAT_COLUMNS if chat else (_HEAD_COLUMNS if head else _COLUMNS)
    if gate:
        schema = {**schema, 'agent_admission_gate': [('gate_key', 'VARCHAR(16)', 1), ('lock_version', 'BIGINT', 1)]}
    expected_indexes = _CHAT_INDEXES if chat else (_HEAD_INDEXES if head else _INDEXES)
    if gate:
        expected_indexes = {**expected_indexes, 'agent_admission_gate': {}}
    expected_foreign = _CHAT_FOREIGN if chat else (_HEAD_FOREIGN if head else _FOREIGN)
    if report:
        import runpy
        report_schema = runpy.run_path(str(ROOT / 'migrations' / 'versions' / REPORT_FILE))
        schema = {**schema, 'report_tasks': report_schema['COLUMNS']}
        expected_indexes = {**expected_indexes, 'report_tasks': report_schema['INDEXES']}
        expected_foreign = {**expected_foreign, 'report_tasks': ('user_id', 'users', 'id')}
    tables = {name: sql for kind, name, table, sql in objects if kind == "table"}
    _require(set(tables) == set(schema), "initial_tables_mismatch")
    expected_object_names = set(schema)
    for table, expected in schema.items():
        columns = connection.execute('PRAGMA table_xinfo("' + table + '")').fetchall()
        expected_pk = "version_num" if table == "alembic_version" else "id"
        if table == 'agent_admission_gate':
            expected_pk = 'gate_key'
        actual = [(c[1], c[2].replace(" ", "").upper(), c[3]) for c in columns]
        _require(actual == expected and all(c[4] is None and c[6] == 0 for c in columns),
                 "initial_columns_mismatch")
        _require([c[1] for c in columns if c[5]] == [expected_pk]
                 and all(c[5] in (0, 1) for c in columns), "initial_pk_mismatch")
        definitions = [f"{name} {kind}" + (" NOT NULL" if nn else "") for name, kind, nn in expected]
        if table == "alembic_version":
            definitions.append("CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)")
        else:
            definitions.append("PRIMARY KEY (id)")
        if table in expected_foreign:
            child, parent, key = expected_foreign[table]
            definitions.append(f"FOREIGN KEY({child}) REFERENCES {parent} ({key})")
        if table == "records":
            definitions.append("CONSTRAINT uix_date_habit UNIQUE (" + ("checkin_date" if head else "datetime") + ", habit_id)")
        if head and table == "cards":
            definitions.append("CONSTRAINT uix_date_user UNIQUE (date, user_id)")
        # Batch recreation may reorder independent FK and UNIQUE declarations.
        prefix = definitions[:len(expected) + 1]
        constraints = definitions[len(expected) + 1:]
        accepted = {_canonical(f"CREATE TABLE {table} (" + ",".join(prefix + list(order)) + ")")
                    for order in permutations(constraints)}
        if report and table == 'report_tasks':
            _require(report_schema['canonical'](tables[table]) == report_schema['canonical'](report_schema['DDL']['sqlite']),
                     'report_ddl_mismatch')
        elif gate and table == 'agent_admission_gate':
            import runpy
            frozen = runpy.run_path(str(ROOT / 'migrations' / 'versions' / GATE_FILE))
            _require(_canonical(tables[table]) == _canonical(frozen['GATE_DDL']['sqlite']),
                     'gate_ddl_mismatch')
        elif chat and table in _CHAT_UNIQUES:
            import runpy
            frozen = runpy.run_path(str(ROOT / "migrations" / "versions" / CHAT_FILE))

            def normalize(sql):
                parts = re.findall(r"'(?:''|[^'])*'|[^']+", sql)
                return ''.join(part if part.startswith("'") else re.sub(r'\s+|"', '', part)
                               for part in parts)

            accepted = {normalize(frozen['DDL']['sqlite'][table])}
            _require(normalize(tables[table]) in accepted, "initial_table_ddl_mismatch")
        else:
            _require(_canonical(tables[table]) in accepted, "initial_table_ddl_mismatch")
        foreign = connection.execute('PRAGMA foreign_key_list("' + table + '")').fetchall()
        target_fk = expected_foreign.get(table)
        action = 'RESTRICT' if report and table == 'report_tasks' else 'NO ACTION'
        if chat and table in _CHAT_UNIQUES:
            action = 'RESTRICT' if table == 'conversations' else 'CASCADE'
        expected_fk = [] if target_fk is None else [
            (target_fk[1], target_fk[0], target_fk[2], "NO ACTION",
             action, "NONE")
        ]
        _require([(f[2], f[3], f[4], f[5], f[6], f[7]) for f in foreign] == expected_fk,
                 "initial_fk_mismatch")
        indexes = connection.execute('PRAGMA index_list("' + table + '")').fetchall()
        explicit = {}
        auto = []
        for _, name, unique, origin, partial in indexes:
            _require(not partial, "partial_index_forbidden")
            keys = [row for row in connection.execute('PRAGMA index_xinfo("' + name + '")') if row[5]]
            _require(all(row[1] >= 0 and row[3] == 0 and row[4] == "BINARY" for row in keys),
                     "index_definition_mismatch")
            signature = (unique, tuple(row[2] for row in keys))
            if origin == "c":
                explicit[name] = signature
            else:
                auto.append((origin, signature))
            expected_object_names.add(name)
        _require(explicit == expected_indexes[table], "initial_indexes_mismatch")
        expected_auto = {
            "records": [("u", (1, (("checkin_date" if head else "datetime"), "habit_id")))],
            "alembic_version": [("pk", (1, ("version_num",)))],
            **({"cards": [("u", (1, ("date", "user_id")))]} if head else {}),
        }.get(table, [])
        if chat and table in _CHAT_UNIQUES:
            expected_auto = _CHAT_UNIQUES[table]
        if table == 'agent_admission_gate':
            expected_auto = [('pk', (1, ('gate_key',)))]
        if report and table == 'report_tasks':
            expected_auto = [('pk', (1, ('id',))), ('u', (1, ('user_id', 'request_id')))]
        _require(sorted(auto) == sorted(expected_auto), "initial_unique_mismatch")
    _require(all(kind in {"table", "index"} and name in expected_object_names
                 for kind, name, table, sql in objects), "unknown_schema_object")


def validate_initial_data_integrity(connection):
    _validate_data_integrity(connection, head=False)


def _validate_data_integrity(connection, *, head, chat=False, gate=False, report=False):
    schema = _CHAT_COLUMNS if chat else (_HEAD_COLUMNS if head else _COLUMNS)
    if gate:
        schema = {**schema, 'agent_admission_gate': [('gate_key', 'VARCHAR(16)', 1), ('lock_version', 'BIGINT', 1)]}
    if report:
        import runpy
        frozen = runpy.run_path(str(ROOT / 'migrations' / 'versions' / REPORT_FILE))
        schema = {**schema, 'report_tasks': frozen['COLUMNS']}
    _require(connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "sqlite_integrity_failed")
    _require(not connection.execute("PRAGMA foreign_key_check").fetchall(), "foreign_key_orphans")
    for table, columns in schema.items():
        for row in connection.execute('SELECT * FROM "' + table + '"'):
            for value, (name, kind, nn) in zip(row, columns):
                if value is None:
                    _require(not nn, "null_initial_value")
                    continue
                if kind == "BOOLEAN":
                    _require(type(value) is int and value in (0, 1), "invalid_boolean_value")
                elif kind in ("INTEGER", "BIGINT"):
                    _require(type(value) is int, "invalid_integer_value")
                else:
                    _require(isinstance(value, str), "invalid_text_value")
                    if kind.startswith("VARCHAR"):
                        _require(len(value) <= int(kind[8:-1]), "oversize_initial_value")
                    elif kind == "DATE":
                        try:
                            _require(date.fromisoformat(value).isoformat() == value, "invalid_initial_date")
                        except ValueError:
                            raise MigrationValidationError("invalid_initial_date") from None
                    elif kind == "TIME":
                        try:
                            time.fromisoformat(value)
                        except ValueError:
                            raise MigrationValidationError("invalid_time_value") from None
                    elif kind == "JSON":
                        import json
                        try:
                            json.loads(value)
                        except ValueError:
                            raise MigrationValidationError("invalid_json_value") from None
                    elif kind == "DATETIME":
                        try:
                            datetime.fromisoformat(value)
                        except ValueError:
                            raise MigrationValidationError("invalid_initial_datetime") from None
    if report:
        for column, size in (('id', 32), ('request_id', 32), ('request_digest', 64), ('execution_token', 32)):
            _require(connection.execute(
                f"SELECT 1 FROM report_tasks WHERE {column} IS NOT NULL AND "
                f"(length({column}) != {size} OR {column} GLOB '*[^0-9a-f]*') LIMIT 1"
            ).fetchone() is None, 'invalid_report_identifier')
        import json
        for snapshot, in connection.execute('SELECT stats_snapshot FROM report_tasks'):
            _require(type(json.loads(snapshot)) is dict, 'invalid_report_snapshot')
    if gate:
        rows = connection.execute('SELECT gate_key,lock_version FROM agent_admission_gate').fetchall()
        _require(len(rows) == 1 and rows[0][0] == 'global' and type(rows[0][1]) is int and rows[0][1] >= 0,
                 'gate_seed_invalid')
    if chat:
        for table, column, values in (
                ('chat_turns', 'status', "'pending','completed','failed','interrupted'"),
                ('chat_messages', 'role', "'user','assistant','tool'")):
            _require(connection.execute(f'SELECT 1 FROM {table} WHERE {column} NOT IN ({values}) LIMIT 1').fetchone()
                     is None, "invalid_chat_enum")
        for table, column, size in (('chat_turns', 'client_request_id', 32),
                                    ('chat_turns', 'request_digest', 64)):
            _require(connection.execute(
                f"SELECT 1 FROM {table} WHERE length({column}) != {size} OR {column} GLOB '*[^0-9a-f]*' LIMIT 1"
            ).fetchone() is None, "invalid_chat_identifier")
    unique_keys = [("records", "checkin_date,habit_id" if head else "datetime,habit_id"),
                   ("users", "username"), ("users", "email")]
    unique_keys.append(("cards", "date,user_id") if head else ("todos", "event"))
    for table, keys in unique_keys:
        duplicate = connection.execute(
            f"SELECT 1 FROM {table} GROUP BY {keys} HAVING count(*) > 1 LIMIT 1"
        ).fetchone()
        _require(duplicate is None, "duplicate_initial_key")


def _validate_revision_chain():
    versions = ROOT / "migrations" / "versions"
    expected = {
        "df8b049a3e7e_initial.py": (REVISION, None, INITIAL_HASH),
        FORWARD_FILE: (ALIGNED_REVISION, REVISION, FORWARD_HASH),
        CHAT_FILE: (CHAT_REVISION, ALIGNED_REVISION, CHAT_HASH),
        GATE_FILE: (GATE_REVISION, CHAT_REVISION, GATE_HASH),
        REPORT_FILE: (HEAD_REVISION, GATE_REVISION, REPORT_HASH),
    }
    files = sorted(versions.glob("*.py"))
    _require({p.name for p in files} == set(expected), "revision_chain_not_approved")
    for path in files:
        source = path.read_bytes().replace(b"\r\n", b"\n")
        revision, parent, digest = expected[path.name]
        _require(hashlib.sha256(source).hexdigest() == digest, "approved_revision_changed")
        assignments = {node.targets[0].id: ast.literal_eval(node.value)
                       for node in ast.parse(source).body
                       if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                       and node.targets[0].id in {"revision", "down_revision"}}
        _require(assignments == {"revision": revision, "down_revision": parent}, "revision_chain_not_approved")


def admit_migration_target(target):
    owner = _OWNED.get(target)
    _require(owner is not None, "unowned_target")
    owner["admitted"] = False
    _validate_revision_chain()
    with _connection(target) as connection:
        objects = inspect_database_state(connection)
        if not objects:
            state = "EMPTY"
        else:
            _require(any(kind == "table" and name == "alembic_version"
                         for kind, name, table, sql in objects), "version_table_missing")
            versions = connection.execute("SELECT version_num FROM alembic_version").fetchall()
            _require(versions in ([(REVISION,)], [(ALIGNED_REVISION,)], [(CHAT_REVISION,)], [(GATE_REVISION,)], [(HEAD_REVISION,)]),
                     "initial_version_mismatch")
            head = versions != [(REVISION,)]
            chat = versions in ([(CHAT_REVISION,)], [(GATE_REVISION,)], [(HEAD_REVISION,)])
            gate = versions in ([(GATE_REVISION,)], [(HEAD_REVISION,)])
            report = versions == [(HEAD_REVISION,)]
            _validate_schema_signature(connection, objects, head=head, chat=chat, gate=gate, report=report)
            _validate_data_integrity(connection, head=head, chat=chat, gate=gate, report=report)
            state = "HEAD" if report else ("GATE" if gate else ("CHAT" if chat else ("ALIGNED" if head else "INITIAL")))
    owner["admitted"] = True
    return state


def create_minimal_migration_app(target):
    _require(admit_migration_target(target) in {"EMPTY", "INITIAL", "ALIGNED", "CHAT", "GATE", "HEAD"}, "admission_required")
    owner = _OWNED[target]
    _require(owner["app"] is None and owner["boundary"] is not None, "minimal_app_already_created")
    from flask import Flask
    from sqlalchemy.engine import URL
    from app.extensions import db, migrate
    # Importing app registers models but does not access the lazy default app.
    application = Flask("dailydot_migration_verifier", static_folder=None)
    application.config.update(
        TESTING=False, SQLALCHEMY_DATABASE_URI=URL.create("sqlite", database=str(target.path)),
        SQLALCHEMY_TRACK_MODIFICATIONS=False, SQLALCHEMY_ECHO=False,
    )
    owner["boundary"].creating_app = True
    try:
        db.init_app(application)
    finally:
        owner["boundary"].creating_app = False
    owner["app"] = application
    migrate.init_app(application, db)
    expected_metadata = {'users', 'habits', 'todos', 'records', 'cards',
                         'conversations', 'chat_turns', 'chat_messages', 'agent_admission_gate', 'report_tasks'}
    _require(set(db.metadata.tables) == expected_metadata, "model_metadata_incomplete")
    return application


def run_alembic_upgrade(target, application):
    admit_migration_target(target)  # A fresh full gate on every invocation.
    owner = _OWNED[target]
    _require(application is owner["app"] and not application.testing, "migration_app_changed")
    from alembic import command
    from alembic.config import Config
    from app.extensions import db
    from sqlalchemy.engine import URL
    expected_url = URL.create("sqlite", database=str(validate_sqlite_target_identity(target)))
    _require(application.config["SQLALCHEMY_DATABASE_URI"] == expected_url
             and not application.config.get("SQLALCHEMY_BINDS")
             and not application.config.get("SQLALCHEMY_ENGINE_OPTIONS"), "migration_app_config_changed")
    with application.app_context():
        _require(set(db.engines) == {None} and db.engine is owner["engine"]
                 and db.engine.url == expected_url and db.engine.pool._creator is owner["creator"],
                 "migration_engine_changed")
        config = Config(str(ROOT / "migrations" / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "migrations"))
        command.upgrade(config, "head")
    _require(admit_migration_target(target) == "HEAD", "migration_result_mismatch")


def verify_migrations():
    with create_temporary_sqlite_target() as target:
        with SQLiteBoundary(target):
            _require(admit_migration_target(target) == "EMPTY", "fresh_database_required")
            application = create_minimal_migration_app(target)
            run_alembic_upgrade(target, application)
            with _connection(target) as connection:
                before = tuple(connection.iterdump())
            run_alembic_upgrade(target, application)
            with _connection(target) as connection:
                _require(tuple(connection.iterdump()) == before, "repeated_upgrade_changed_database")
