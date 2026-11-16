from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx

from tendura.coros.client import CorosClient, MCP_URL, TOKEN_URL


class CorosMigrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "tokens.json"
        self.legacy = {
            "client_id": "synthetic-client",
            "access_token": "synthetic-old-access",
            "refresh_token": "synthetic-old-refresh",
        }
        self.path.write_text(json.dumps(self.legacy), encoding="utf-8")
        self.path.chmod(0o600)

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    async def test_legacy_read_then_rotation_and_restart_use_current_pair(self):
        requests = []

        def respond(request):
            requests.append(request)
            if str(request.url) == TOKEN_URL:
                self.assertEqual({
                    "grant_type": ["refresh_token"],
                    "client_id": [self.legacy["client_id"]],
                    "refresh_token": [self.legacy["refresh_token"]],
                    "resource": [MCP_URL],
                }, parse_qs(request.content.decode()))
                self.assertIn("refresh_pending", self.read())
                self.assertEqual(0o600, self.path.stat().st_mode & 0o777)
                return httpx.Response(200, json={
                    "access_token": "synthetic-new-access",
                    "refresh_token": "synthetic-rotated-refresh",
                    "expires_in": 30 * 86400,
                })
            self.assertEqual(MCP_URL, str(request.url))
            expected = "synthetic-old-access" if len(requests) == 1 else "synthetic-new-access"
            self.assertEqual("Bearer " + expected, request.headers["Authorization"])
            return httpx.Response(200, json={"result": {"content": [{"text": "[]"}]}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as http:
            client = CorosClient(self.path, client=http)
            with patch("tendura.coros.client.time.time", return_value=10000):
                self.assertIsNone(await client.latest_activity(today=date(2026, 11, 16)))
                before = self.read()
                self.assertEqual(self.legacy, {key: before[key] for key in self.legacy})
                self.assertFalse(before["migration_done"])
                self.assertIsNone(before["expires_at"])
                await client.check_authorization()
                restarted = CorosClient(self.path, client=http)
                await restarted.check_authorization()
                self.assertIsNone(await restarted.latest_activity(today=date(2026, 11, 16)))

        migrated = self.read()
        self.assertEqual([MCP_URL, TOKEN_URL, MCP_URL], [str(r.url) for r in requests])
        self.assertEqual("synthetic-rotated-refresh", migrated["refresh_token"])
        self.assertTrue(migrated["migration_done"])
        self.assertEqual(30 * 86400, migrated["lifetime"])
        self.assertEqual(10000 + 30 * 86400, migrated["expires_at"])
        self.assertNotEqual(before["generation"], migrated["generation"])
        self.assertNotIn("refresh_pending", migrated)
        self.assertEqual(0o600, self.path.stat().st_mode & 0o777)
        self.assertEqual({self.path.name, self.path.name + ".lock"},
                         {path.name for path in self.path.parent.iterdir()})

    async def test_thirty_day_token_refreshes_at_seven_day_boundary(self):
        issued = 10000
        lifetime = 30 * 86400
        self.path.write_text(json.dumps({
            **self.legacy, "generation": "synthetic-generation", "migration_done": True,
            "lifetime": lifetime, "expires_at": issued + lifetime,
        }), encoding="utf-8")
        calls = []

        def respond(request):
            self.assertEqual(TOKEN_URL, str(request.url))
            calls.append(request)
            return httpx.Response(200, json={
                "access_token": "synthetic-new-access",
                "refresh_token": "synthetic-rotated-refresh", "expires_in": lifetime,
            })

        boundary = issued + lifetime - 7 * 86400
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as http:
            with patch("tendura.coros.client.time.time", return_value=boundary - 1):
                await CorosClient(self.path, client=http).check_authorization()
            self.assertEqual([], calls)
            with patch("tendura.coros.client.time.time", return_value=boundary):
                await CorosClient(self.path, client=http).check_authorization()
                await CorosClient(self.path, client=http).check_authorization()
            self.assertEqual(1, len(calls))
            self.assertEqual(boundary + lifetime, self.read()["expires_at"])


if __name__ == "__main__":
    unittest.main()
