from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from tendura.core.notification_state import NotificationState
from tendura.core.profiles import ProfileStore
from tendura.telegram.notifications import (
    DAILY_KIND,
    FAILURE_RETRY_DELAY,
    _send_personal_notifications,
    schedule_daily_notifications,
)
from tendura.training_endurance.oauth import (
    DISCOVERY_URL,
    PROVIDER,
    SCOPES,
    TrainingEnduranceOAuth,
)

REAL_ASYNC_CLIENT = httpx.AsyncClient
KEY = b"0123456789abcdef0123456789abcdef"
CLIENT_ID = "registered-client-1"
REDIRECT_URI = "https://bot.example/te/callback"
TOKEN_URL = "https://oauth.trainingendurance.com/token"


@contextmanager
def fixed_time(instant: datetime):
    with patch("tendura.telegram.notifications.datetime") as clock:
        clock.now.side_effect = (
            lambda tz=None: instant.astimezone(tz) if tz is not None else instant
        )
        yield


def summary_dates(value: str) -> list[str]:
    day = date.fromisoformat(value)
    return [(day - timedelta(days=n)).isoformat() for n in range(7, -1, -1)]


class PersonalScheduleTest(unittest.TestCase):
    def test_oauth_schedule_uses_repeating_job_and_keeps_owner_coros_checks(self):
        queue = Mock()
        settings = SimpleNamespace(
            notification_time=dt_time(7), timezone=timezone.utc, te_oauth=object()
        )
        application = SimpleNamespace(
            bot_data={"settings": settings}, job_queue=queue
        )

        schedule_daily_notifications(application)

        self.assertEqual(
            "coros-startup", queue.run_once.call_args.kwargs["name"]
        )
        self.assertEqual(
            ["coros-authorization"],
            [call.kwargs["name"] for call in queue.run_daily.call_args_list],
        )
        queue.run_repeating.assert_called_once()
        kwargs = queue.run_repeating.call_args.kwargs
        self.assertIs(_send_personal_notifications, queue.run_repeating.call_args.args[0])
        self.assertEqual(60, kwargs["interval"])
        self.assertEqual("daily-workouts", kwargs["name"])
        self.assertEqual(
            {"max_instances": 1, "coalesce": True}, kwargs["job_kwargs"]
        )

    def test_legacy_schedule_keeps_global_daily_job(self):
        queue = Mock()
        settings = SimpleNamespace(
            notification_time=dt_time(7), timezone=timezone.utc
        )
        application = SimpleNamespace(
            bot_data={"settings": settings}, job_queue=queue
        )

        schedule_daily_notifications(application)

        self.assertIn(
            "daily-workouts",
            [call.kwargs["name"] for call in queue.run_daily.call_args_list],
        )
        queue.run_repeating.assert_not_called()


class PersonalNotificationsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.reads = []
        self.read_hook = None
        self.read_delay = 0.0
        self.fail_users: set[str] = set()
        self.active_requests = 0
        self.max_active_requests = 0

        patcher = patch(
            "tendura.training_endurance.client.httpx.AsyncClient",
            side_effect=self._http_client,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.env = self._new_env("state")

    def _http_client(self, *args, **kwargs):
        return REAL_ASYNC_CLIENT(
            transport=httpx.MockTransport(self._graphql), trust_env=False
        )

    async def _graphql(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        request_vars = payload["variables"]["request"]
        user_id = request_vars["userID"]
        dates = request_vars["dates"]
        self.reads.append(
            {
                "authorization": request.headers.get("authorization"),
                "user_id": user_id,
                "dates": dates,
            }
        )
        self.active_requests += 1
        self.max_active_requests = max(
            self.max_active_requests, self.active_requests
        )
        try:
            if self.read_hook is not None:
                self.read_hook(user_id, payload)
            if self.read_delay:
                await asyncio.sleep(self.read_delay)
            if user_id in self.fail_users:
                return httpx.Response(500, request=request)
            records = []
            for day in dates:
                records.append(
                    {
                        "id": f"{user_id}-{day}",
                        "date": day,
                        "sort": 1,
                        "type": "WORKOUT",
                        "userID": user_id,
                        "data": {
                            "__typename": "Workout",
                            "name": f"Кросс {user_id} {day}",
                        },
                    }
                )
            return httpx.Response(
                200,
                json={"data": {"calendarItems": {"records": records}}},
                request=request,
            )
        finally:
            self.active_requests -= 1

    def _new_env(self, name: str):
        path = Path(self.tmp.name) / f"{name}.sqlite3"
        store = ProfileStore(path, key=KEY, key_version=1)
        oauth = TrainingEnduranceOAuth(
            store, client_id=CLIENT_ID, redirect_uri=REDIRECT_URI
        )
        settings = SimpleNamespace(
            state_db=path, allowed_telegram_id=999999, te_oauth=object()
        )
        bot = SimpleNamespace(send_message=AsyncMock())
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={
                    "settings": settings,
                    "profile_store": store,
                    "te_oauth": oauth,
                }
            ),
            bot=bot,
        )
        return SimpleNamespace(
            path=path,
            store=store,
            oauth=oauth,
            settings=settings,
            bot=bot,
            context=context,
            state=NotificationState(path),
        )

    def _add_profile(
        self,
        env,
        telegram_id: int,
        *,
        tz: str = "Europe/Moscow",
        notification_time: dt_time = dt_time(7, 0),
        enabled: bool = True,
        status: str = "active",
        connected: bool = True,
        external_id: str | None = None,
        token: str | None = None,
        expires_at: float = 10**12,
    ):
        profile = env.store.create_profile(
            telegram_id, status, tz, notification_time, enabled
        )
        if connected:
            env.store.save_connection(
                profile.id,
                PROVIDER,
                external_id or f"athlete-{telegram_id}",
                access_token=token or f"access-{telegram_id}",
                refresh_token=f"refresh-{telegram_id}",
                expires_at=expires_at,
                scopes=SCOPES,
            )
        return profile

    async def test_existing_mark_skips_profile_and_is_scoped(self) -> None:
        env = self.env
        marked = self._add_profile(env, 1001)
        unmarked = self._add_profile(env, 1002)
        instant = datetime(2026, 7, 22, 4, 5, tzinfo=timezone.utc)
        env.state.mark_delivered(marked.id, DAILY_KIND, date(2026, 7, 22))

        with fixed_time(instant):
            await _send_personal_notifications(env.context)

        self.assertEqual(["athlete-1002"], [read["user_id"] for read in self.reads])
        self.assertEqual(
            [unmarked.telegram_id],
            [
                call.kwargs["chat_id"]
                for call in env.bot.send_message.await_args_list
            ],
        )
        self.assertTrue(
            env.state.was_delivered(unmarked.id, DAILY_KIND, date(2026, 7, 22))
        )

    async def test_timezones_select_local_day_and_due_profiles_only(self) -> None:
        env = self.env
        moscow = self._add_profile(env, 1001, tz="Europe/Moscow")
        auckland = self._add_profile(env, 1002, tz="Pacific/Auckland")
        new_york = self._add_profile(env, 1003, tz="America/New_York")
        skipped = [
            self._add_profile(
                env, 1004, tz="America/Los_Angeles", notification_time=dt_time(18, 0)
            ),
            self._add_profile(env, 1005, enabled=False),
            self._add_profile(env, 1006, status="blocked"),
            self._add_profile(env, 1007, connected=False),
        ]
        instant = datetime(2026, 7, 22, 20, 30, tzinfo=timezone.utc)

        with fixed_time(instant):
            await _send_personal_notifications(env.context)

        reads = {read["user_id"]: read for read in self.reads}
        self.assertEqual(
            {"athlete-1001", "athlete-1002", "athlete-1003"}, set(reads)
        )
        self.assertEqual(summary_dates("2026-07-22"), reads["athlete-1001"]["dates"])
        self.assertEqual(summary_dates("2026-07-23"), reads["athlete-1002"]["dates"])
        self.assertEqual(summary_dates("2026-07-22"), reads["athlete-1003"]["dates"])
        self.assertEqual(
            "Bearer access-1001", reads["athlete-1001"]["authorization"]
        )
        sends = {
            call.kwargs["chat_id"]: call.kwargs
            for call in env.bot.send_message.await_args_list
        }
        self.assertEqual(
            {moscow.telegram_id, auckland.telegram_id, new_york.telegram_id},
            set(sends),
        )
        self.assertIn("Кросс athlete-1001 2026-07-22", sends[moscow.telegram_id]["text"])
        self.assertIn(
            "Кросс athlete-1002 2026-07-23", sends[auckland.telegram_id]["text"]
        )
        for profile in skipped:
            self.assertFalse(
                env.state.was_delivered(profile.id, DAILY_KIND, date(2026, 7, 22))
            )
            self.assertFalse(
                env.state.was_delivered(profile.id, DAILY_KIND, date(2026, 7, 23))
            )

    async def test_catch_up_same_day_skips_yesterday_and_dedupes_after_restart(self) -> None:
        env = self.env
        profile = self._add_profile(env, 1001)
        same_day_late = datetime(2026, 7, 22, 17, 0, tzinfo=timezone.utc)
        with fixed_time(same_day_late):
            await _send_personal_notifications(env.context)
        self.assertEqual(1, env.bot.send_message.await_count)
        self.assertEqual(summary_dates("2026-07-22"), self.reads[0]["dates"])

        restarted = self._new_env("state")
        with fixed_time(same_day_late):
            await _send_personal_notifications(restarted.context)
        self.assertEqual(1, len(self.reads))
        restarted.bot.send_message.assert_not_awaited()

        next_day_before_time = datetime(2026, 7, 22, 21, 5, tzinfo=timezone.utc)
        with fixed_time(next_day_before_time):
            await _send_personal_notifications(restarted.context)
        self.assertEqual(1, len(self.reads))
        self.assertFalse(
            restarted.state.was_delivered(
                profile.id, DAILY_KIND, date(2026, 7, 23)
            )
        )

        next_day_due = datetime(2026, 7, 23, 4, 5, tzinfo=timezone.utc)
        with fixed_time(next_day_due):
            await _send_personal_notifications(restarted.context)
        self.assertEqual(2, len(self.reads))
        self.assertEqual(summary_dates("2026-07-23"), self.reads[1]["dates"])
        self.assertEqual(1, restarted.bot.send_message.await_count)

        restarted.store.update_profile_settings(
            profile.id,
            timezone="Europe/Moscow",
            notification_time=dt_time(6, 0),
            notifications_enabled=True,
        )
        with fixed_time(datetime(2026, 7, 23, 4, 6, tzinfo=timezone.utc)):
            await _send_personal_notifications(restarted.context)
        restarted.store.update_profile_settings(
            profile.id,
            timezone="Europe/Moscow",
            notification_time=dt_time(8, 0),
            notifications_enabled=True,
        )
        with fixed_time(datetime(2026, 7, 23, 5, 1, tzinfo=timezone.utc)):
            await _send_personal_notifications(restarted.context)
        self.assertEqual(2, len(self.reads))
        self.assertEqual(1, restarted.bot.send_message.await_count)

    async def test_dst_skips_missing_hour_and_dedupes_repeated_hour(self) -> None:
        env = self.env
        profile = self._add_profile(
            env,
            1001,
            tz="America/New_York",
            notification_time=dt_time(2, 30),
        )
        with fixed_time(datetime(2026, 3, 8, 6, 59, tzinfo=timezone.utc)):
            await _send_personal_notifications(env.context)
        self.assertEqual([], self.reads)
        env.bot.send_message.assert_not_awaited()

        with fixed_time(datetime(2026, 3, 8, 7, 0, tzinfo=timezone.utc)):
            await _send_personal_notifications(env.context)
        self.assertEqual(1, len(self.reads))
        self.assertEqual(summary_dates("2026-03-08"), self.reads[0]["dates"])
        with fixed_time(datetime(2026, 3, 8, 7, 1, tzinfo=timezone.utc)):
            await _send_personal_notifications(env.context)
        self.assertEqual(1, len(self.reads))
        self.assertEqual(1, env.bot.send_message.await_count)

        env.store.update_profile_settings(
            profile.id,
            timezone="America/New_York",
            notification_time=dt_time(1, 30),
            notifications_enabled=True,
        )
        with fixed_time(datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)):
            await _send_personal_notifications(env.context)
        with fixed_time(datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc)):
            await _send_personal_notifications(env.context)
        self.assertEqual(2, len(self.reads))
        self.assertEqual(summary_dates("2026-11-01"), self.reads[1]["dates"])
        self.assertEqual(2, env.bot.send_message.await_count)
        self.assertTrue(
            env.state.was_delivered(profile.id, DAILY_KIND, date(2026, 11, 1))
        )

    async def test_timezone_change_does_not_repeat_same_local_date(self) -> None:
        env = self.env
        profile = self._add_profile(env, 1001)
        with fixed_time(datetime(2026, 7, 22, 4, 5, tzinfo=timezone.utc)):
            await _send_personal_notifications(env.context)
        env.store.update_profile_settings(
            profile.id,
            timezone="America/New_York",
            notification_time=dt_time(7, 0),
            notifications_enabled=True,
        )
        with fixed_time(datetime(2026, 7, 22, 11, 5, tzinfo=timezone.utc)):
            await _send_personal_notifications(env.context)
        self.assertEqual(1, len(self.reads))
        with fixed_time(datetime(2026, 7, 23, 11, 5, tzinfo=timezone.utc)):
            await _send_personal_notifications(env.context)
        self.assertEqual(2, len(self.reads))
        self.assertEqual(summary_dates("2026-07-23"), self.reads[1]["dates"])

    async def test_changes_during_calendar_request_prevent_send(self) -> None:
        scenarios = (
            ("disconnect", "2026-07-22T04:05:00+00:00"),
            ("block", "2026-07-22T04:05:00+00:00"),
            ("account_change", "2026-07-22T04:05:00+00:00"),
            ("disable", "2026-07-22T04:05:00+00:00"),
            ("time_later", "2026-07-22T04:05:00+00:00"),
            ("timezone_date", "2026-07-22T20:30:00+00:00"),
            ("recipient", "2026-07-22T04:05:00+00:00"),
        )
        for index, (name, raw_instant) in enumerate(scenarios, start=1):
            with self.subTest(name=name):
                self.reads.clear()
                self.read_hook = None
                env = self._new_env(name)
                profile = self._add_profile(env, 2000 + index)
                instant = datetime.fromisoformat(raw_instant)

                def mutate(user_id, payload, *, name=name, env=env, profile=profile):
                    if name == "disconnect":
                        env.store.delete_connection(profile.id, PROVIDER)
                    elif name == "block":
                        env.store.set_profile_status(profile.id, "blocked")
                    elif name == "account_change":
                        env.store.save_connection(
                            profile.id,
                            PROVIDER,
                            f"athlete-changed-{profile.id}",
                            access_token="access-changed",
                            refresh_token="refresh-changed",
                            expires_at=10**12,
                            scopes=SCOPES,
                        )
                    elif name == "disable":
                        env.store.update_profile_settings(
                            profile.id,
                            timezone="Europe/Moscow",
                            notification_time=dt_time(7, 0),
                            notifications_enabled=False,
                        )
                    elif name == "time_later":
                        env.store.update_profile_settings(
                            profile.id,
                            timezone="Europe/Moscow",
                            notification_time=dt_time(8, 0),
                            notifications_enabled=True,
                        )
                    elif name == "timezone_date":
                        env.store.update_profile_settings(
                            profile.id,
                            timezone="Pacific/Auckland",
                            notification_time=dt_time(7, 0),
                            notifications_enabled=True,
                        )
                    elif name == "recipient":
                        with closing(sqlite3.connect(env.path)) as connection:
                            connection.execute(
                                "UPDATE profiles SET telegram_id = ? WHERE id = ?",
                                (profile.telegram_id + 100000, profile.id),
                            )
                            connection.commit()

                self.read_hook = mutate
                with fixed_time(instant):
                    await _send_personal_notifications(env.context)

                self.assertEqual(1, len(self.reads))
                env.bot.send_message.assert_not_awaited()
                self.assertFalse(
                    env.state.was_delivered(
                        profile.id, DAILY_KIND, date(2026, 7, 22)
                    )
                )
                self.assertFalse(
                    env.state.was_delivered(
                        profile.id, DAILY_KIND, date(2026, 7, 23)
                    )
                )

    async def test_revoked_connection_during_refresh_does_not_send(self) -> None:
        env = self.env
        profile = self._add_profile(env, 1001, expires_at=0)

        async def oauth_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if request.method == "GET" and url == DISCOVERY_URL:
                return httpx.Response(
                    200,
                    json={
                        "authorization_endpoint": "https://oauth.trainingendurance.com/authorize",
                        "token_endpoint": TOKEN_URL,
                    },
                    request=request,
                )
            if request.method == "POST" and url == TOKEN_URL:
                return httpx.Response(
                    400, json={"error": "invalid_grant"}, request=request
                )
            self.fail(f"unexpected OAuth request {request.method} {url}")

        async with REAL_ASYNC_CLIENT(
            transport=httpx.MockTransport(oauth_handler), trust_env=False
        ) as http:
            env.oauth._http = http
            with fixed_time(
                datetime(2026, 7, 22, 4, 5, tzinfo=timezone.utc)
            ), self.assertLogs(
                "tendura.telegram.notifications", level="WARNING"
            ) as logs:
                await _send_personal_notifications(env.context)

        self.assertEqual([], self.reads)
        env.bot.send_message.assert_not_awaited()
        self.assertIsNone(env.store.load_connection(profile.id, PROVIDER))
        self.assertFalse(
            env.state.was_delivered(profile.id, DAILY_KIND, date(2026, 7, 22))
        )
        log_text = "\n".join(logs.output)
        self.assertNotIn("access-1001", log_text)
        self.assertNotIn("refresh-1001", log_text)

    async def test_failures_do_not_block_others_and_retries_are_throttled(self) -> None:
        env = self.env
        bad_calendar = self._add_profile(env, 1001)
        bad_send = self._add_profile(env, 1002)
        success = [self._add_profile(env, telegram_id) for telegram_id in range(1003, 1007)]
        self.fail_users = {"athlete-1001"}
        sent = []

        async def send_message(**kwargs):
            if kwargs["chat_id"] == bad_send.telegram_id:
                raise RuntimeError("send failed access-1002")
            sent.append(kwargs)

        env.bot.send_message = send_message
        instant = datetime(2026, 7, 22, 4, 5, tzinfo=timezone.utc)
        with patch("tendura.telegram.notifications.time.time", return_value=1000):
            with fixed_time(instant), self.assertLogs(
                "tendura.telegram.notifications", level="WARNING"
            ) as logs:
                await _send_personal_notifications(env.context)
            self.assertEqual(4, len(sent))
            self.assertEqual(
                {profile.telegram_id for profile in success},
                {item["chat_id"] for item in sent},
            )
            self.assertEqual(6, len(self.reads))
            log_text = "\n".join(logs.output)
            for secret in ("access-1001", "access-1002", "send failed"):
                self.assertNotIn(secret, log_text)

            with fixed_time(instant):
                await _send_personal_notifications(env.context)
            self.assertEqual(4, len(sent))
            self.assertEqual(6, len(self.reads))
            self.assertFalse(
                env.state.was_delivered(
                    bad_calendar.id, DAILY_KIND, date(2026, 7, 22)
                )
            )
            self.assertFalse(
                env.state.was_delivered(
                    bad_send.id, DAILY_KIND, date(2026, 7, 22)
                )
            )
            for profile in success:
                self.assertTrue(
                    env.state.was_delivered(
                        profile.id, DAILY_KIND, date(2026, 7, 22)
                    )
                )

            self.fail_users.clear()

            async def send_ok(**kwargs):
                sent.append(kwargs)

            env.bot.send_message = send_ok
            with patch(
                "tendura.telegram.notifications.time.time",
                return_value=1000 + FAILURE_RETRY_DELAY + 1,
            ), fixed_time(instant):
                await _send_personal_notifications(env.context)
            self.assertEqual(6, len(sent))
            self.assertEqual(8, len(self.reads))

    async def test_fifty_profiles_same_time_are_delivered_with_bounded_concurrency(self) -> None:
        env = self.env
        profiles = [
            self._add_profile(env, 10000 + index, notification_time=dt_time(7, 0))
            for index in range(50)
        ]
        self.read_delay = 0.002
        sent = {}
        active_sends = 0
        max_active_sends = 0

        async def send_message(**kwargs):
            nonlocal active_sends, max_active_sends
            active_sends += 1
            max_active_sends = max(max_active_sends, active_sends)
            try:
                await asyncio.sleep(0.002)
                sent[kwargs["chat_id"]] = kwargs
            finally:
                active_sends -= 1

        env.bot.send_message = send_message
        instant = datetime(2026, 7, 22, 4, 5, tzinfo=timezone.utc)
        with fixed_time(instant):
            await _send_personal_notifications(env.context)

        self.assertEqual(50, len(sent))
        self.assertEqual(50, len(self.reads))
        self.assertLessEqual(self.max_active_requests, 5)
        self.assertLessEqual(max_active_sends, 5)
        reads = {read["user_id"]: read for read in self.reads}
        for profile in profiles:
            athlete = f"athlete-{profile.telegram_id}"
            self.assertEqual(
                f"Bearer access-{profile.telegram_id}",
                reads[athlete]["authorization"],
            )
            self.assertEqual(summary_dates("2026-07-22"), reads[athlete]["dates"])
            message = sent[profile.telegram_id]
            self.assertIn(
                f"Кросс {athlete} 2026-07-22", message["text"]
            )
            self.assertTrue(
                env.state.was_delivered(
                    profile.id, DAILY_KIND, date(2026, 7, 22)
                )
            )

        with fixed_time(instant):
            await _send_personal_notifications(env.context)
        self.assertEqual(50, len(sent))
        self.assertEqual(50, len(self.reads))
