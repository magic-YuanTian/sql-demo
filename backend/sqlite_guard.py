"""Confine SQL that comes from visitors or from a model.

The public demos run SQL written by anonymous visitors (or by a model that a
visitor can steer). Opening the database read-only is not enough: with
``mode=ro`` or ``PRAGMA query_only`` SQLite still executes ``VACUUM INTO 'path'``
and ``ATTACH DATABASE 'path'``, which create files anywhere the server account
can write, and ``ATTACH`` also opens any other database file for reading.
Only an authorizer callback stops these. Verified on SQLite 3.37 and 3.45.

    conn = sqlite3.connect(path)
    guard(conn)                    # SELECT only; no ATTACH, VACUUM INTO, PRAGMA writes
    guard(conn, read_only=False)   # DML and DDL allowed; still no ATTACH / VACUUM INTO
    guard(conn, seconds=10)        # also abort statements that run longer than 10 s

Importable from every backend because the service wrappers put ~/research on
PYTHONPATH.
"""
import sqlite3
import time

# Action codes from sqlite3.h (not all are exported by the sqlite3 module on 3.10).
_PRAGMA, _READ, _SELECT, _TRANSACTION, _ATTACH, _DETACH = 19, 20, 21, 22, 24, 25
_FUNCTION, _SAVEPOINT, _RECURSIVE = 31, 32, 33

_READ_ONLY_ACTIONS = {_READ, _SELECT, _TRANSACTION, _FUNCTION, _SAVEPOINT, _RECURSIVE}
# Schema-inspection pragmas that only read. Anything else (query_only, writable_schema,
# journal_mode, database_list, ...) is refused.
_SAFE_PRAGMAS = {
    "table_info", "table_xinfo", "table_list", "index_list", "index_info", "index_xinfo",
    "foreign_key_list",
}
_BLOCKED_FUNCTIONS = {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"}


def guard(conn, read_only=True, seconds=None):
    """Install the authorizer (and an optional time limit) on ``conn``; return ``conn``."""

    def authorizer(action, arg1, arg2, dbname, source):
        if action in (_ATTACH, _DETACH):
            return sqlite3.SQLITE_DENY
        if action == _PRAGMA:
            # arg1 is the pragma name, arg2 its argument (None when it only reads).
            return sqlite3.SQLITE_OK if (arg1 or "").lower() in _SAFE_PRAGMAS else sqlite3.SQLITE_DENY
        if action == _FUNCTION and (arg2 or "").lower() in _BLOCKED_FUNCTIONS:
            return sqlite3.SQLITE_DENY
        if read_only and action not in _READ_ONLY_ACTIONS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorizer)
    if seconds:
        deadline = time.monotonic() + seconds
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 20000)
    return conn
