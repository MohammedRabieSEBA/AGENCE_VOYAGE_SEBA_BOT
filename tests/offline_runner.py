"""Run unittest discovery with external DNS and socket connections blocked."""
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_connect = socket.socket.connect
_connect_ex = socket.socket.connect_ex
_resolve = socket.getaddrinfo
_sqlite_connect = sqlite3.connect
_TEMP = Path(tempfile.gettempdir()).resolve()
_LOCAL = {"localhost", "127.0.0.1", "::1"}
# Patch before application modules are imported: never read a deployment .env.
dotenv.load_dotenv = lambda *args, **kwargs: False
for _name in ("USER_BOT_TOKEN", "ADMIN_BOT_TOKEN", "ADMIN_TELEGRAM_IDS", "DATABASE_PATH"):
    os.environ.pop(_name, None)


def _local(address):
    return isinstance(address, tuple) and address and address[0] in _LOCAL


def _guarded_connect(sock, address):
    if _local(address):
        return _connect(sock, address)
    raise AssertionError("External socket connection blocked by offline test runner")


def _guarded_connect_ex(sock, address):
    if _local(address):
        return _connect_ex(sock, address)
    raise AssertionError("External socket connection blocked by offline test runner")


def _guarded_resolve(host, *args, **kwargs):
    if host in _LOCAL or host is None:
        return _resolve(host, *args, **kwargs)
    raise AssertionError("External DNS lookup blocked by offline test runner")


socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex
socket.getaddrinfo = _guarded_resolve


def _guarded_sqlite(database, *args, **kwargs):
    if str(database) != ":memory:":
        try:
            Path(database).resolve().relative_to(_TEMP)
        except (ValueError, TypeError, OSError):
            raise AssertionError("SQLite path is outside the isolated temporary directory") from None
    return _sqlite_connect(database, *args, **kwargs)


sqlite3.connect = _guarded_sqlite

# Startup regressions spawn Python and cmd subprocesses. Install equivalent
# stdlib-only guards in those interpreters, including temporary virtualenvs.
_child_guard = tempfile.TemporaryDirectory(prefix="volz-offline-guard-")
Path(_child_guard.name, "sitecustomize.py").write_text("""
import socket, sqlite3, tempfile
from pathlib import Path
try:
    import dotenv
    dotenv.load_dotenv = lambda *args, **kwargs: False
except ImportError:
    pass
_connect, _connect_ex, _resolve, _sqlite = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo, sqlite3.connect
_local = {'localhost', '127.0.0.1', '::1'}
def connect(sock, address):
    if isinstance(address, tuple) and address and address[0] in _local:
        return _connect(sock, address)
    raise AssertionError('External socket connection blocked by offline test runner')
def connect_ex(sock, address):
    if isinstance(address, tuple) and address and address[0] in _local:
        return _connect_ex(sock, address)
    raise AssertionError('External socket connection blocked by offline test runner')
def resolve(host, *args, **kwargs):
    if host in _local or host is None:
        return _resolve(host, *args, **kwargs)
    raise AssertionError('External DNS lookup blocked by offline test runner')
def sqlite(database, *args, **kwargs):
    if str(database) != ':memory:':
        try:
            Path(database).resolve().relative_to(Path(tempfile.gettempdir()).resolve())
        except (ValueError, TypeError, OSError):
            raise AssertionError('SQLite path is outside the isolated temporary directory') from None
    return _sqlite(database, *args, **kwargs)
socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo, sqlite3.connect = connect, connect_ex, resolve, sqlite
""", encoding="utf-8")
_subprocess_run = subprocess.run
def _guarded_run(*args, **kwargs):
    env = dict(kwargs.get("env") or os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (_child_guard.name, env.get("PYTHONPATH", ""))))
    kwargs["env"] = env
    return _subprocess_run(*args, **kwargs)
subprocess.run = _guarded_run

pattern = sys.argv[1] if len(sys.argv) > 1 else "test*.py"
for argument in sys.argv[2:]:
    if argument.startswith("--match="):
        unittest.defaultTestLoader.testNamePatterns = ["*" + argument.partition("=")[2] + "*"]
suite = unittest.defaultTestLoader.discover("tests", pattern=pattern)
result = unittest.TextTestRunner(verbosity=2 if "--verbose" in sys.argv[2:] else 1).run(suite)
_child_guard.cleanup()
sys.exit(not result.wasSuccessful())
