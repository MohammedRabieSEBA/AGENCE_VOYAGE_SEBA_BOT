import asyncio
import copy
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend.database import db_manager
from backend.services import users, volz_api
import executor_support
import script


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_migration_and_ownership(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "legacy.db"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE profiles (profile_code TEXT PRIMARY KEY, user_id INTEGER, payload TEXT, airline_filter TEXT)")
                db.execute("INSERT INTO profiles VALUES (?, ?, ?, ?)", ("SAME", 1, json.dumps({"old": True}), "AH"))
            db.close()
            with patch.object(db_manager, "ROOT", root), patch.object(db_manager, "database_path", return_value=path):
                await db_manager.init_db()
                await db_manager.init_db()
                self.assertEqual(await db_manager.get_profile("SAME", 1), ({"old": True}, "AH"))
                self.assertEqual(await db_manager.get_profile("SAME", 2), (None, None))
                await db_manager.save_profile("SAME", 2, {"new": True}, "")
                await db_manager.delete_profile("SAME", 2)
                self.assertEqual(await db_manager.get_profile("SAME", 1), ({"old": True}, "AH"))
                self.assertEqual(len(list((root / "backend" / "backups").glob("*.db"))), 1)
                backup = next((root / "backend" / "backups").glob("*.db"))
                with closing(sqlite3.connect(backup)) as db:
                    self.assertEqual(db.execute("SELECT user_id FROM profiles").fetchone()[0], 1)
                async with db_manager.connection() as db:
                    self.assertEqual((await (await db.execute("PRAGMA foreign_keys")).fetchone())[0], 1)
                    self.assertEqual((await (await db.execute("PRAGMA journal_mode")).fetchone())[0].lower(), "wal")


class Response:
    def __init__(self, data, status=200):
        self.data, self.status = data, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def json(self):
        return self.data


class Session:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.payloads = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def post(self, url, json, headers):
        self.payloads.append(copy.deepcopy(json))
        return next(self.responses)


def flight(price, currency="DZD"):
    return {"id": str(price), "price": {"acTotal": price, "currency": currency}, "itineraries": [
        {"segments": [{"carrier": "AH", "departure": {"iataCode": "ALG", "at": "2026-07-25T08:45:00"},
                       "arrival": {"iataCode": "PAR", "at": "2026-07-25T10:45:00"}}]}]}


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def search(self, pages, payload):
        session = Session(pages)
        with patch.object(volz_api.aiohttp, "ClientSession", return_value=session):
            result = await volz_api.search_flights(payload, "AH")
        return result, session

    async def test_pagination_prices_and_malformed(self):
        payload = {"destinations": [{"origin": "ALG"}]}
        before = copy.deepcopy(payload)
        pages = [Response({"data": [flight("10"), flight("bad"), flight("5", "EUR"), flight(True), {"id": "bad", "itineraries": [{}]}]}),
                 Response({"data": []})]
        (results, _), session = await self.search(pages, payload)
        self.assertEqual(payload, before)
        self.assertEqual([x["page"] for x in session.payloads], [1, 2])
        self.assertEqual([x[0] for x in results], [10, None, 5, None])
        self.assertEqual(results[2][0].currency, "EUR")

    async def test_empty_and_failure_differ(self):
        (result, _), _ = await self.search([Response({"data": []})], {})
        self.assertIsNone(result)
        with self.assertRaises(volz_api.SearchError):
            await self.search([Response({"data": [flight("10")]}), Response({}, 500)], {})

    async def test_timeout_is_failure(self):
        session = Session([])
        session.post = lambda *args, **kwargs: (_ for _ in ()).throw(asyncio.TimeoutError())
        with patch.object(volz_api.aiohttp, "ClientSession", return_value=session):
            with self.assertRaises(volz_api.SearchError):
                await volz_api.search_flights({})


class MonitoringTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_dzd_numeric_prices_alert(self):
        from datetime import date
        payload = {"trip_type": "OW", "adults": 1, "cabin": "ECONOMY", "destinations": [
            {"origin": "ALG", "destination": "CDG", "departure_date": "2026-07-25"}]}
        sender = AsyncMock()
        search = AsyncMock(return_value=([(volz_api.Price(1, "EUR"), "eur"),
                                          (None, "invalid"),
                                          (volz_api.Price(50, "DZD"), "dzd")], ""))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.object(db_manager, "ROOT", root), \
                    patch.object(db_manager, "database_path", return_value=root / "test.db"), \
                    patch("backend.services.dates.today", return_value=date(2026, 1, 1)), \
                    patch.object(volz_api, "search_flights", search):
                await db_manager.init_db()
                await users.create_request(1, None, "Test", None, ())
                await users.approve(1, 8, "Test", "123", None, {})
                executor, task_id, controller = await executor_support.start(
                    self, payload, owner=1, price=20, times=("00:00", "23:59"), sender=sender)
                await executor_support.finish(executor, task_id, controller)
                await executor.shutdown()
                self.assertEqual(sender.send_message.await_count, 1)
                self.assertNotIn("ALERTE PRIX", sender.send_message.await_args.args[1])
                sender.reset_mock()
                executor, task_id, controller = await executor_support.start(
                    self, payload, owner=1, price=60, times=("00:00", "23:59"), sender=sender)
                await executor_support.finish(executor, task_id, controller)
                await executor.shutdown()
                self.assertEqual(sender.send_message.await_count, 6)
                self.assertIn("dzd", sender.send_message.await_args_list[0].args[1])


class ExportTests(unittest.TestCase):
    def test_sensitive_and_binary_excluded(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in (".env", "private.db", "data.db-wal", "password.log", "bytes.py", "good.py"):
                (root / name).write_bytes(b"\x00binary" if name == "bytes.py" else b"content")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "dependency.py").write_text("content")
            self.assertEqual([p.name for p in script.collect_code_files(root)], ["good.py"])


if __name__ == "__main__":
    unittest.main()
