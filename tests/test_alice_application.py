from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from tendura.alice.application import build_alice_handler
from tendura.config import Settings


ROOT = Path(__file__).resolve().parents[1]


class AliceApplicationTest(unittest.TestCase):
    def test_builds_handler_from_alice_settings_and_reader(self) -> None:
        settings = Settings.from_environ(
            {
                "TENDURA_ALICE_SKILL_ID": "skill-id",
                "TENDURA_ALLOWED_YANDEX_USER_ID": "yandex-user-id",
                "TENDURA_TRAINING_ENDURANCE_COOKIE": "ory_kratos_session=value",
                "TENDURA_TRAINING_ENDURANCE_USER_ID": "athlete-1",
            }
        )
        reader = AsyncMock()

        handler = build_alice_handler(settings, reader=reader)

        self.assertEqual("skill-id", handler.skill_id)
        self.assertEqual("yandex-user-id", handler.allowed_user_id)
        self.assertIs(reader, handler.get_workouts.reader)
        self.assertEqual("athlete-1", handler.get_workouts.user_id)

    def test_entrypoint_import_does_not_depend_on_oauth_or_cryptography(
        self,
    ) -> None:
        script = """
import sys

class Blocker:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "cryptography" or fullname.startswith("cryptography."):
            raise ImportError("blocked dependency: " + fullname)
        if fullname == "tendura.training_endurance.oauth":
            raise ImportError("blocked oauth module")

sys.meta_path.insert(0, Blocker())
import alice_function
from tendura.alice.application import build_alice_handler

assert "cryptography" not in sys.modules
assert "tendura.training_endurance.oauth" not in sys.modules
assert "tendura.telegram" not in sys.modules
assert callable(alice_function.handler)
assert callable(build_alice_handler)
"""
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
