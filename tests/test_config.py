from __future__ import annotations

import base64
import unittest

from tendura.config import ConfigurationError, Settings


class SettingsTest(unittest.TestCase):
    def test_uses_safe_defaults(self) -> None:
        settings = Settings.from_environ({})

        self.assertEqual("Europe/Moscow", str(settings.timezone))
        self.assertEqual("07:00:00", str(settings.notification_time))
        self.assertEqual("data/tendura.sqlite3", str(settings.state_db))
        self.assertEqual("data/coros-oauth.json", str(settings.coros_oauth_file))
        self.assertIsNone(settings.alice_skill_id)
        self.assertIsNone(settings.allowed_yandex_user_id)
        self.assertIsNone(settings.telegram_proxy)
        self.assertIsNone(settings.te_oauth)

    def test_runtime_requires_all_credentials(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "TENDURA_TELEGRAM_TOKEN"):
            Settings.from_environ({}).validate_runtime()

    def test_parses_runtime_values(self) -> None:
        settings = Settings.from_environ(
            {
                "TENDURA_TELEGRAM_TOKEN": "token",
                "TENDURA_TELEGRAM_PROXY": "http://127.0.0.1:8080",
                "TENDURA_ALLOWED_TELEGRAM_ID": "123",
                "TENDURA_TRAINING_ENDURANCE_SESSION": "session",
                "TENDURA_TRAINING_ENDURANCE_USER_ID": "user-id",
                "TENDURA_TIMEZONE": "UTC",
                "TENDURA_NOTIFICATION_TIME": "09:30",
                "TENDURA_STATE_DB": "var/state.sqlite3",
            }
        )

        settings.validate_runtime()
        self.assertEqual(123, settings.allowed_telegram_id)
        self.assertEqual("UTC", str(settings.timezone))
        self.assertEqual("09:30:00", str(settings.notification_time))
        self.assertEqual("http://127.0.0.1:8080", settings.telegram_proxy)

    def test_rejects_invalid_telegram_id(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "должен быть целым"):
            Settings.from_environ({"TENDURA_ALLOWED_TELEGRAM_ID": "text"})

    def test_accepts_cookie_instead_of_session_token(self) -> None:
        settings = Settings.from_environ(
            {
                "TENDURA_TELEGRAM_TOKEN": "token",
                "TENDURA_ALLOWED_TELEGRAM_ID": "123",
                "TENDURA_TRAINING_ENDURANCE_COOKIE": "ory_kratos_session=value",
                "TENDURA_TRAINING_ENDURANCE_USER_ID": "user-id",
            }
        )

        settings.validate_runtime()

    def test_alice_requires_skill_user_and_training_credentials(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "TENDURA_ALICE_SKILL_ID"):
            Settings.from_environ({}).validate_alice()

    def test_parses_and_validates_alice_values_without_telegram(self) -> None:
        settings = Settings.from_environ(
            {
                "TENDURA_ALICE_SKILL_ID": "skill-id",
                "TENDURA_ALLOWED_YANDEX_USER_ID": "yandex-user-id",
                "TENDURA_TRAINING_ENDURANCE_COOKIE": "ory_kratos_session=value",
                "TENDURA_TRAINING_ENDURANCE_USER_ID": "athlete-1",
            }
        )

        settings.validate_alice()
        self.assertEqual("skill-id", settings.alice_skill_id)
        self.assertEqual("yandex-user-id", settings.allowed_yandex_user_id)


class TeOAuthSettingsTest(unittest.TestCase):
    KEY = b"k" * 32

    def values(self, **overrides: str) -> dict[str, str]:
        values = {
            "TENDURA_TE_OAUTH_CLIENT_ID": "registered-client",
            "TENDURA_TE_OAUTH_REDIRECT_URI": "https://bot.example/te/callback",
            "TENDURA_TE_OAUTH_CALLBACK_PORT": "8080",
            "TENDURA_TE_OAUTH_KEY": base64.b64encode(self.KEY).decode("ascii"),
            "TENDURA_TE_OAUTH_KEY_VERSION": "3",
        }
        values.update(overrides)
        return values

    def test_parses_optional_group_and_hides_key(self) -> None:
        settings = Settings.from_environ(self.values())

        group = settings.te_oauth
        self.assertIsNotNone(group)
        self.assertEqual("registered-client", group.client_id)
        self.assertEqual("https://bot.example/te/callback", group.redirect_uri)
        self.assertEqual(8080, group.callback_port)
        self.assertEqual(self.KEY, group.key)
        self.assertEqual(3, group.key_version)
        encoded = base64.b64encode(self.KEY).decode("ascii")
        for text in (repr(settings), str(settings), repr(group), str(group)):
            self.assertNotIn(encoded, text)
            self.assertNotIn("kkkkkkkk", text)

    def test_old_owner_mode_and_alice_still_validate(self) -> None:
        settings = Settings.from_environ(
            {
                "TENDURA_TELEGRAM_TOKEN": "token",
                "TENDURA_ALLOWED_TELEGRAM_ID": "123",
                "TENDURA_TRAINING_ENDURANCE_SESSION": "session",
                "TENDURA_TRAINING_ENDURANCE_USER_ID": "owner-id",
            }
        )
        settings.validate_runtime()
        self.assertIsNone(settings.te_oauth)
        alice = Settings.from_environ(
            {
                "TENDURA_ALICE_SKILL_ID": "skill-id",
                "TENDURA_ALLOWED_YANDEX_USER_ID": "yandex-user-id",
                "TENDURA_TRAINING_ENDURANCE_COOKIE": "ory_kratos_session=value",
                "TENDURA_TRAINING_ENDURANCE_USER_ID": "athlete-1",
            }
        )
        alice.validate_alice()
        self.assertIsNone(alice.te_oauth)

    def test_rejects_partial_group_without_secret(self) -> None:
        values = self.values()
        del values["TENDURA_TE_OAUTH_KEY"]
        with self.assertRaisesRegex(ConfigurationError, "TENDURA_TE_OAUTH_KEY"):
            Settings.from_environ(values)

    def test_rejects_invalid_uri_port_versions_scope_and_key(self) -> None:
        for uri in (
            "http://bot.example/te/callback",
            "https://bot.example/",
            "https://bot.example/te/callback?x=1",
            "https://user@bot.example/te/callback",
            "https://bot.example/te/callback#x",
        ):
            with self.subTest(uri=uri), self.assertRaises(ConfigurationError):
                Settings.from_environ(
                    self.values(TENDURA_TE_OAUTH_REDIRECT_URI=uri)
                )
        for port in ("0", "65536", "text"):
            with self.subTest(port=port), self.assertRaises(ConfigurationError):
                Settings.from_environ(
                    self.values(TENDURA_TE_OAUTH_CALLBACK_PORT=port)
                )
        for version in ("0", "-1", "text"):
            with self.subTest(version=version), self.assertRaises(ConfigurationError):
                Settings.from_environ(
                    self.values(TENDURA_TE_OAUTH_KEY_VERSION=version)
                )
        with self.assertRaises(ConfigurationError):
            Settings.from_environ(
                self.values(TENDURA_TE_OAUTH_CLIENT_ID="bad client")
            )
        for key in (
            "not-base64-secret-value",
            base64.b64encode(b"short").decode("ascii"),
        ):
            with self.subTest(key=key):
                with self.assertRaises(ConfigurationError) as raised:
                    Settings.from_environ(
                        self.values(TENDURA_TE_OAUTH_KEY=key)
                    )
                self.assertNotIn(key, str(raised.exception))

    def test_oauth_mode_runtime_does_not_require_legacy_te_credentials(self) -> None:
        settings = Settings.from_environ(
            self.values(
                TENDURA_TELEGRAM_TOKEN="token",
                TENDURA_ALLOWED_TELEGRAM_ID="123",
            )
        )
        settings.validate_runtime()
        with self.assertRaisesRegex(ConfigurationError, "TENDURA_ALLOWED_TELEGRAM_ID"):
            Settings.from_environ(
                self.values(TENDURA_TELEGRAM_TOKEN="token")
            ).validate_runtime()
        with self.assertRaisesRegex(ConfigurationError, "TENDURA_TELEGRAM_TOKEN"):
            Settings.from_environ(
                self.values(TENDURA_ALLOWED_TELEGRAM_ID="123")
            ).validate_runtime()

    def test_rejects_same_callback_port_for_coros_and_training_endurance(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "различаться"):
            Settings.from_environ(
                self.values(
                    TENDURA_TELEGRAM_TOKEN="token",
                    TENDURA_ALLOWED_TELEGRAM_ID="123",
                    TENDURA_COROS_REDIRECT_URI="https://bot.example/coros/callback",
                    TENDURA_COROS_CALLBACK_PORT="8080",
                )
            ).validate_runtime()
        settings = Settings.from_environ(
            self.values(
                TENDURA_TELEGRAM_TOKEN="token",
                TENDURA_ALLOWED_TELEGRAM_ID="123",
                TENDURA_COROS_REDIRECT_URI="https://bot.example/coros/callback",
                TENDURA_COROS_CALLBACK_PORT="8081",
            )
        )
        settings.validate_runtime()
