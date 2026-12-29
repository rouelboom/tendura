from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import time
import unittest
from collections import defaultdict
from datetime import date, datetime, time as dt_time, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

import httpx
from telegram import ReplyKeyboardMarkup

from tendura.config import Settings
from tendura.core.models import Workout
from tendura.core.profiles import ProfileStore
from tendura.telegram import accounts
from tendura.telegram.bot import (
    MENU_LAYOUT,
    PARTICIPANT_MENU_LAYOUT,
    _comment_callback,
    _comment_coros,
    _coros_cancel,
    _coros_connect,
    _coros_status,
    _feedback_callback,
    _menu_button,
    _prepare_comment,
    _prepare_feedback,
    _send_period,
    _set_commands,
    _show_menu,
    _today,
    _tomorrow,
    _week,
    build_application,
)
from tendura.telegram.accounts import (
    ACCOUNT_COMMANDS,
    PARTICIPANT_ACCOUNT_COMMANDS,
    connect_command,
    invite_command,
    invite_shared_command,
    start_command,
)
from tendura.training_endurance.client import (
    GRAPHQL_URL,
    TrainingEnduranceClient,
    TrainingEnduranceError,
)
from tendura.training_endurance.oauth import (
    DISCOVERY_URL,
    PROVIDER,
    SCOPES,
    TrainingEnduranceOAuth,
)

REAL_ASYNC_CLIENT = httpx.AsyncClient
AUTHORIZE_URL = "https://oauth.trainingendurance.com/authorize"
TOKEN_URL = "https://oauth.trainingendurance.com/token"
REDIRECT_URI = "https://bot.example/te/callback"
CLIENT_ID = "registered-client-1"
KEY = b"0123456789abcdef0123456789abcdef"
SCOPE_VALUE = " ".join(SCOPES)


def _buttons(markup) -> dict[str, str]:
    return {
        button.text: button.callback_data
        for row in markup.inline_keyboard
        for button in row
    }


def _button_objects(markup) -> dict:
    return {
        button.text: button
        for row in markup.inline_keyboard
        for button in row
    }


def _labels(markup) -> list[str]:
    return [button.text for row in markup.inline_keyboard for button in row]


class BearerUserIDTest(unittest.IsolatedAsyncioTestCase):
    def _client(self, response_records, *, bearer: str | None):
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "data": {"calendarItems": {"records": response_records}}
                },
                request=request,
            )

        async def make():
            http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            return http, TrainingEnduranceClient(
                bearer_token=bearer, client=http
            )

        return make, requests

    async def test_bearer_excludes_foreign_and_missing_user_id(self) -> None:
        records = [
            {
                "id": "own",
                "date": "2026-07-22",
                "type": "WORKOUT",
                "userID": "athlete-a",
                "data": {"__typename": "Workout", "name": "Своя"},
            },
            {
                "id": "foreign",
                "date": "2026-07-22",
                "type": "WORKOUT",
                "userID": "athlete-b",
                "data": {"__typename": "Workout", "name": "Чужая"},
            },
            {
                "id": "missing",
                "date": "2026-07-22",
                "type": "WORKOUT",
                "data": {"__typename": "Workout", "name": "Без ID"},
            },
        ]
        make, requests = self._client(records, bearer="bearer-secret")

        http, client = await make()
        async with http:
            entries = await client.calendar_entries(
                user_id="athlete-a", dates=[date(2026, 7, 22)]
            )

        self.assertEqual(["own"], [entry.id for entry in entries])
        self.assertEqual("athlete-a", entries[0].user_id)
        self.assertEqual("Bearer bearer-secret", requests[0].headers["authorization"])

    async def test_legacy_session_keeps_missing_user_id_fallback(self) -> None:
        records = [
            {
                "id": "legacy",
                "date": "2026-07-22",
                "type": "WORKOUT",
                "data": {"__typename": "Workout", "name": "Старая"},
            }
        ]
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={"data": {"calendarItems": {"records": records}}},
                request=request,
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = TrainingEnduranceClient("session", client=http)
            entries = await client.calendar_entries(
                user_id="athlete-a", dates=[date(2026, 7, 22)]
            )

        self.assertEqual(["legacy"], [entry.id for entry in entries])
        self.assertEqual("athlete-a", entries[0].user_id)
        self.assertNotIn("authorization", requests[0].headers)

    async def test_bearer_write_is_not_confirmed_by_foreign_reread(self) -> None:
        payloads = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            payloads.append(payload)
            if "mutation TenduraUpdateWorkout" in payload["query"]:
                return httpx.Response(
                    200,
                    json={"data": {"calendarItemUpdateWorkout": True}},
                    request=request,
                )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "calendarItems": {
                            "records": [
                                {
                                    "id": "workout-1",
                                    "date": "2026-07-22",
                                    "type": "WORKOUT",
                                    "userID": "athlete-b",
                                    "data": {
                                        "__typename": "Workout",
                                        "postActivityComment": "чужой",
                                    },
                                }
                            ]
                        }
                    }
                },
                request=request,
            )

        workout = Workout(
            id="workout-1",
            date=date(2026, 7, 22),
            user_id="athlete-a",
            title="Кросс",
            workout_type="RUNNING",
            calculation_method=None,
            displayed_zones=None,
            description=None,
            pre_activity_comment=None,
            duration_seconds=None,
            distance_meters=None,
            post_activity_comment=None,
            sort=1,
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = TrainingEnduranceClient(bearer_token="token-a", client=http)
            with self.assertRaises(TrainingEnduranceError):
                await client.update_comment(workout, "свой")

        self.assertEqual(2, len(payloads))
        self.assertEqual("athlete-a", payloads[0]["variables"]["activity"]["userID"])


class MultiUserFlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_db = Path(self.tmp.name) / "state.sqlite3"
        self.settings = Settings.from_environ(
            {
                "TENDURA_TELEGRAM_TOKEN": "123:token",
                "TENDURA_ALLOWED_TELEGRAM_ID": "1001",
                "TENDURA_STATE_DB": str(self.state_db),
                "TENDURA_COROS_OAUTH_FILE": str(Path(self.tmp.name) / "coros.json"),
                "TENDURA_TE_OAUTH_CLIENT_ID": CLIENT_ID,
                "TENDURA_TE_OAUTH_REDIRECT_URI": REDIRECT_URI,
                "TENDURA_TE_OAUTH_CALLBACK_PORT": "8080",
                "TENDURA_TE_OAUTH_KEY": base64.b64encode(KEY).decode("ascii"),
                "TENDURA_TE_OAUTH_KEY_VERSION": "1",
            }
        )
        self.application = build_application(self.settings)
        self.application.user_data = defaultdict(dict)
        self.store: ProfileStore = self.application.bot_data["profile_store"]
        self.oauth: TrainingEnduranceOAuth = self.application.bot_data["te_oauth"]
        self.coros_client = AsyncMock()
        self.application.bot_data["coros_client"] = self.coros_client
        self.coros_oauth = SimpleNamespace(
            start=AsyncMock(return_value="https://coros.example/login"),
            status=AsyncMock(return_value="none"),
            cancel=AsyncMock(),
        )
        self.application.bot_data["coros_oauth"] = self.coros_oauth

        self.requests = []
        self.mutations = []
        self.graphql_reads = []
        self.overrides = {}
        self.workouts_by_athlete: dict[str, list[dict]] = {
            "te-owner": [],
            "te-runner": [],
        }
        self.extra_records: list[dict] = []
        self.mutation_failure: str | None = None
        self.token_athletes = {
            "token-owner": "te-owner",
            "token-runner": "te-runner",
        }
        self.oauth_external_id = "te-owner"
        self.token_requests = 0

        self.http = REAL_ASYNC_CLIENT(
            transport=httpx.MockTransport(self._oauth_http),
            trust_env=False,
        )
        self.addAsyncCleanup(self.http.aclose)
        self.oauth._http = self.http

        def factory(**kwargs):
            return REAL_ASYNC_CLIENT(
                transport=httpx.MockTransport(self._graphql),
                trust_env=False,
            )

        patcher = patch(
            "tendura.training_endurance.client.httpx.AsyncClient",
            side_effect=factory,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.owner = self._add_profile(1001, "token-owner", "te-owner", "Europe/Moscow")
        self.runner = self._add_profile(
            1002, "token-runner", "te-runner", "America/New_York"
        )

    def _add_profile(
        self,
        telegram_id: int,
        token: str,
        external_id: str,
        tz: str,
    ):
        profile = self.store.get_profile_by_telegram_id(telegram_id)
        if profile is None:
            profile = self.store.create_profile(
                telegram_id,
                "active",
                tz,
                dt_time(7, 0),
                True,
            )
        if token:
            self.store.save_connection(
                profile.id,
                PROVIDER,
                external_id,
                access_token=token,
                refresh_token=f"refresh-{token}",
                expires_at=time.time() + 3600,
                scopes=SCOPES,
            )
        return profile

    def _oauth_http(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "GET" and url == DISCOVERY_URL:
            return httpx.Response(
                200,
                json={
                    "authorization_endpoint": AUTHORIZE_URL,
                    "token_endpoint": TOKEN_URL,
                },
                request=request,
            )
        if request.method == "POST" and url == TOKEN_URL:
            self.token_requests += 1
            token = f"oauth-access-{self.token_requests}"
            self.token_athletes[token] = self.oauth_external_id
            return httpx.Response(
                200,
                json={
                    "access_token": token,
                    "refresh_token": f"oauth-refresh-{self.token_requests}",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": SCOPE_VALUE,
                },
                request=request,
            )
        if request.method == "POST" and url == GRAPHQL_URL:
            payload = json.loads(request.content)
            if "userInfo" in payload.get("query", ""):
                return httpx.Response(
                    200,
                    json={"data": {"userInfo": {"id": self.oauth_external_id}}},
                    request=request,
                )
        self.fail(f"unexpected OAuth request {request.method} {url}")

    def _graphql(self, request: httpx.Request) -> httpx.Response:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        athlete = self.token_athletes.get(token)
        payload = json.loads(request.content)
        query = payload.get("query", "")
        self.requests.append(
            {"token": token, "athlete": athlete, "payload": payload}
        )
        if "calendarItems" in query:
            request_vars = payload["variables"]["request"]
            dates = set(request_vars["dates"])
            self.graphql_reads.append(
                {
                    "token": token,
                    "athlete": athlete,
                    "userID": request_vars["userID"],
                    "dates": request_vars["dates"],
                }
            )
            records = []
            for workout in self.workouts_by_athlete.get(athlete, []):
                if workout["date"] not in dates:
                    continue
                data = {
                    "__typename": "Workout",
                    "name": workout["title"],
                }
                data.update(self.overrides.get(workout["id"], {}))
                record = {
                    "id": workout["id"],
                    "date": workout["date"],
                    "sort": workout.get("sort", 1),
                    "type": "WORKOUT",
                    "data": data,
                }
                if workout.get("include_user_id", True):
                    record["userID"] = workout.get("user_id", athlete)
                records.append(record)
            records.extend(self.extra_records)
            return httpx.Response(
                200,
                json={"data": {"calendarItems": {"records": records}}},
                request=request,
            )
        if "calendarItemUpdateWorkout" in query:
            variables = payload["variables"]
            self.mutations.append(
                {
                    "token": token,
                    "athlete": athlete,
                    "variables": variables,
                }
            )
            if self.mutation_failure == "timeout":
                raise httpx.ReadTimeout("private timeout detail token-owner")
            if self.mutation_failure == "graphql":
                return httpx.Response(
                    200,
                    json={"errors": [{"message": "secret-provider-detail"}]},
                    request=request,
                )
            workout_id = variables["id"]
            self.overrides.setdefault(workout_id, {}).update(variables["data"])
            return httpx.Response(
                200,
                json={"data": {"calendarItemUpdateWorkout": True}},
                request=request,
            )
        if "userInfo" in query:
            return httpx.Response(
                200,
                json={"data": {"userInfo": {"id": athlete or ""}}},
                request=request,
            )
        self.fail(f"unexpected GraphQL query {query}")

    def _context(self, user_id: int):
        return SimpleNamespace(
            application=self.application,
            user_data=self.application.user_data[user_id],
            args=[],
            bot=SimpleNamespace(
                username="tendura_bot",
                get_me=AsyncMock(return_value=SimpleNamespace(username="tendura_bot")),
            ),
        )

    def _message_update(
        self,
        user_id: int,
        text: str = "",
        *,
        chat_id: int | None = None,
        chat_type: str = "private",
    ):
        message = SimpleNamespace(
            text=text, photo=None, reply_text=AsyncMock(), reply_photo=AsyncMock()
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_chat=SimpleNamespace(
                id=user_id if chat_id is None else chat_id,
                type=chat_type,
            ),
            effective_message=message,
            callback_query=None,
        )
        return update, message

    def _callback_update(
        self,
        user_id: int,
        data: str,
        *,
        chat_id: int | None = None,
        chat_type: str = "private",
    ):
        message = SimpleNamespace(
            text=None, photo=None, reply_text=AsyncMock(), reply_photo=AsyncMock()
        )
        query = SimpleNamespace(
            data=data,
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            message=message,
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_chat=SimpleNamespace(
                id=user_id if chat_id is None else chat_id,
                type=chat_type,
            ),
            effective_message=message,
            callback_query=query,
        )
        return update, query

    def _last_markup(self, message):
        for call in reversed(message.reply_text.await_args_list):
            if call.kwargs.get("reply_markup") is not None:
                return call.kwargs["reply_markup"], call.args[0]
        for call in reversed(message.reply_text.await_args_list):
            if call.args:
                return None, call.args[0]
        return None, None

    def _callback_markup(self, query):
        for call in reversed(query.edit_message_text.await_args_list):
            if call.kwargs.get("reply_markup") is not None:
                return call.kwargs["reply_markup"], call.args[0]
        for call in reversed(query.edit_message_text.await_args_list):
            if call.args:
                return None, call.args[0]
        return None, None

    def _workout(
        self,
        athlete: str,
        workout_id: str,
        day: str,
        title: str,
        **extra,
    ) -> dict:
        item = {"id": workout_id, "date": day, "title": title, **extra}
        self.workouts_by_athlete[athlete].append(item)
        return item

    async def test_parallel_dialogs_share_application_and_use_own_bearer(self) -> None:
        self._workout("te-owner", "owner-w1", "2026-07-22", "Кросс владельца")
        self._workout("te-runner", "runner-w1", "2026-07-22", "Кросс участника")
        owner_context = self._context(1001)
        runner_context = self._context(1002)
        owner_update, owner_message = self._message_update(1001)
        runner_update, runner_message = self._message_update(1002)
        owner_context.args = ["Отчёт владельца"]
        fixed = datetime(2026, 7, 22, 9, tzinfo=timezone.utc)
        with patch("tendura.telegram.bot.datetime") as clock:
            clock.now.side_effect = lambda tz: fixed.astimezone(tz)
            await asyncio.gather(
                _prepare_comment(owner_update, owner_context),
                _prepare_feedback(runner_update, runner_context),
            )
            owner_markup, owner_text = self._last_markup(owner_message)
            runner_markup, runner_text = self._last_markup(runner_message)
            self.assertIn("Кросс владельца", owner_text)
            self.assertIn("Самочувствие", runner_text)
            runner_token = runner_context.user_data["feedback_draft"].token
            runner_update, runner_query = self._callback_update(
                1002, f"feedback:{runner_token}:feeling:7"
            )
            await _feedback_callback(runner_update, runner_context)
            runner_update, runner_query = self._callback_update(
                1002, f"feedback:{runner_token}:exertion:5"
            )
            await _feedback_callback(runner_update, runner_context)
            runner_markup, _ = self._callback_markup(runner_query)
            owner_send = _buttons(owner_markup)["Отправить"]
            runner_send = _buttons(runner_markup)["Сохранить"]

            owner_save_update, owner_save_query = self._callback_update(
                1001, owner_send
            )
            runner_save_update, runner_save_query = self._callback_update(
                1002, runner_send
            )
            await asyncio.gather(
                _comment_callback(owner_save_update, owner_context),
                _feedback_callback(runner_save_update, runner_context),
            )

        self.assertEqual(2, len(self.mutations))
        by_token = {item["token"]: item for item in self.mutations}
        self.assertEqual({"token-owner", "token-runner"}, set(by_token))
        owner_mutation = by_token["token-owner"]
        runner_mutation = by_token["token-runner"]
        self.assertEqual("te-owner", owner_mutation["athlete"])
        self.assertEqual("te-runner", runner_mutation["athlete"])
        self.assertEqual("owner-w1", owner_mutation["variables"]["id"])
        self.assertEqual("te-owner", owner_mutation["variables"]["activity"]["userID"])
        self.assertEqual("runner-w1", runner_mutation["variables"]["id"])
        self.assertEqual("te-runner", runner_mutation["variables"]["activity"]["userID"])
        self.assertEqual(
            {"postActivityComment": "Отчёт владельца"},
            owner_mutation["variables"]["data"],
        )
        self.assertEqual(
            {"feelingScore": 65, "exertionScore": 5},
            runner_mutation["variables"]["data"],
        )
        for read in self.graphql_reads:
            self.assertEqual(read["athlete"], read["userID"])
            self.assertEqual(
                "token-owner" if read["athlete"] == "te-owner" else "token-runner",
                read["token"],
            )
        self.assertIn("Отчёт спортсмена сохранён.", owner_save_query.edit_message_text.await_args.args[0])
        self.assertIn("сохранены", runner_save_query.edit_message_text.await_args.args[0])
        self.assertNotIn("comment_draft", owner_context.user_data)
        self.assertNotIn("feedback_draft", runner_context.user_data)

    async def test_periods_and_windows_use_each_profile_timezone(self) -> None:
        fixed = datetime(2026, 7, 21, 22, 30, tzinfo=timezone.utc)
        owner_context = self._context(1001)
        runner_context = self._context(1002)
        with patch("tendura.telegram.bot.datetime") as clock:
            clock.now.side_effect = lambda tz: fixed.astimezone(tz)
            for handler, owner_dates, runner_dates in (
                (_today, ["2026-07-22"], ["2026-07-21"]),
                (_tomorrow, ["2026-07-23"], ["2026-07-22"]),
            ):
                self.graphql_reads.clear()
                owner_update, _ = self._message_update(1001)
                runner_update, _ = self._message_update(1002)
                await asyncio.gather(
                    handler(owner_update, owner_context),
                    handler(runner_update, runner_context),
                )
                reads = {
                    item["athlete"]: item["dates"] for item in self.graphql_reads
                }
                self.assertEqual(owner_dates, reads["te-owner"])
                self.assertEqual(runner_dates, reads["te-runner"])
            self.graphql_reads.clear()
            owner_update, _ = self._message_update(1001)
            runner_update, _ = self._message_update(1002)
            await asyncio.gather(
                _week(owner_update, owner_context),
                _week(runner_update, runner_context),
            )
            reads = {item["athlete"]: item["dates"] for item in self.graphql_reads}
            self.assertEqual(
                ["2026-07-22", "2026-07-23", "2026-07-24", "2026-07-25", "2026-07-26", "2026-07-27", "2026-07-28"],
                reads["te-owner"],
            )
            self.assertEqual(
                ["2026-07-21", "2026-07-22", "2026-07-23", "2026-07-24", "2026-07-25", "2026-07-26", "2026-07-27"],
                reads["te-runner"],
            )
            self.graphql_reads.clear()
            owner_update, _ = self._message_update(1001)
            runner_update, _ = self._message_update(1002)
            await asyncio.gather(
                _prepare_feedback(owner_update, owner_context),
                _prepare_feedback(runner_update, runner_context),
            )
            reads = {item["athlete"]: item["dates"] for item in self.graphql_reads}
            self.assertEqual(date(2026, 7, 16), date.fromisoformat(reads["te-owner"][0]))
            self.assertEqual(date(2026, 7, 22), date.fromisoformat(reads["te-owner"][-1]))
            self.assertEqual(date(2026, 7, 15), date.fromisoformat(reads["te-runner"][0]))
            self.assertEqual(date(2026, 7, 21), date.fromisoformat(reads["te-runner"][-1]))

    async def test_missing_connection_and_owner_have_no_fallback(self) -> None:
        no_connection = self._add_profile(
            1003, "", "", "Europe/Moscow"
        )
        context = self._context(1003)
        update, message = self._message_update(1003)
        await _today(update, context)
        self.assertIn("не подключён", message.reply_text.await_args.args[0])
        update, message = self._message_update(1003)
        await _prepare_comment(update, context)
        self.assertIn("не подключён", message.reply_text.await_args.args[0])
        update, message = self._message_update(1003)
        await _prepare_feedback(update, context)
        self.assertIn("не подключён", message.reply_text.await_args.args[0])
        self.assertEqual([], self.requests)
        self.assertEqual([], self.mutations)

        second_db = Path(self.tmp.name) / "owner.sqlite3"
        owner_settings = Settings.from_environ(
            {
                "TENDURA_TELEGRAM_TOKEN": "123:token",
                "TENDURA_ALLOWED_TELEGRAM_ID": "1001",
                "TENDURA_TRAINING_ENDURANCE_SESSION": "owner-session",
                "TENDURA_TRAINING_ENDURANCE_COOKIE": "owner-cookie",
                "TENDURA_TRAINING_ENDURANCE_USER_ID": "te-owner",
                "TENDURA_STATE_DB": str(second_db),
                "TENDURA_COROS_OAUTH_FILE": str(Path(self.tmp.name) / "owner-coros.json"),
                "TENDURA_TE_OAUTH_CLIENT_ID": CLIENT_ID,
                "TENDURA_TE_OAUTH_REDIRECT_URI": REDIRECT_URI,
                "TENDURA_TE_OAUTH_CALLBACK_PORT": "8080",
                "TENDURA_TE_OAUTH_KEY": base64.b64encode(KEY).decode("ascii"),
                "TENDURA_TE_OAUTH_KEY_VERSION": "1",
            }
        )
        owner_app = build_application(owner_settings)
        owner_app.user_data = defaultdict(dict)
        owner_app.bot_data["te_oauth"]._http = self.http
        self.assertNotIn("training_client", owner_app.bot_data)
        self.assertNotIn("get_workouts", owner_app.bot_data)
        owner_context = SimpleNamespace(
            application=owner_app,
            user_data=owner_app.user_data[1001],
            args=[],
        )
        owner_update, owner_message = self._message_update(1001)
        await _today(owner_update, owner_context)
        self.assertIn("не подключён", owner_message.reply_text.await_args.args[0])
        self.assertEqual([], self.requests)
        self.assertEqual([], self.mutations)

    async def test_stale_draft_substitution_connection_change_and_no_write(self) -> None:
        self._workout("te-owner", "owner-w1", "2026-07-22", "Кросс владельца")
        self._workout(
            "te-runner", "runner-w1", "2026-07-22", "Кросс участника"
        )
        owner_context = self._context(1001)
        runner_context = self._context(1002)
        fixed = datetime(2026, 7, 22, 9, tzinfo=timezone.utc)
        with patch("tendura.telegram.bot.datetime") as clock:
            clock.now.side_effect = lambda tz: fixed.astimezone(tz)
            owner_update, owner_message = self._message_update(1001)
            runner_update, runner_message = self._message_update(1002)
            owner_context.args = ["Отчёт владельца"]
            runner_context.args = ["Отчёт участника"]
            await asyncio.gather(
                _prepare_comment(owner_update, owner_context),
                _prepare_comment(runner_update, runner_context),
            )
            owner_markup, _ = self._last_markup(owner_message)
            runner_markup, _ = self._last_markup(runner_message)
            owner_send = _buttons(owner_markup)["Отправить"]
            runner_send = _buttons(runner_markup)["Отправить"]
            owner_token = owner_context.user_data["comment_draft"].token

            # Чужая кнопка в чужом контексте и подмена ID тренировки в своём.
            foreign_update, foreign_query = self._callback_update(1002, owner_send)
            await _comment_callback(foreign_update, runner_context)
            self.assertIn(
                "неактуален", foreign_query.edit_message_text.await_args.args[0]
            )
            bad_pick = f"comment:{owner_token}:pick:runner-w1"
            bad_update, bad_query = self._callback_update(1001, bad_pick)
            await _comment_callback(bad_update, owner_context)
            bad_query.edit_message_text.assert_not_awaited()
            self.assertEqual([], self.mutations)

            # Подмена связи после подготовки: версия подключения изменилась.
            self.store.save_connection(
                self.owner.id,
                PROVIDER,
                "te-owner",
                access_token="token-owner-new",
                refresh_token="refresh-owner-new",
                expires_at=time.time() + 3600,
                scopes=SCOPES,
            )
            self.token_athletes["token-owner-new"] = "te-owner"
            changed_update, changed_query = self._callback_update(1001, owner_send)
            await _comment_callback(changed_update, owner_context)
            changed_query.edit_message_text.assert_awaited()
            self.assertNotIn(
                "сохранён", changed_query.edit_message_text.await_args.args[0]
            )
            self.assertEqual([], self.mutations)

            # Отключение после подготовки также не даёт записи.
            runner_token = runner_context.user_data["comment_draft"].token
            self.store.delete_connection(self.runner.id, PROVIDER)
            disconnected_update, disconnected_query = self._callback_update(
                1002, runner_send
            )
            await _comment_callback(disconnected_update, runner_context)
            self.assertEqual([], self.mutations)
            self.assertNotIn(
                "сохранён", disconnected_query.edit_message_text.await_args.args[0]
            )
            self.assertEqual(runner_token, runner_context.user_data["comment_draft"].token)

    async def test_rebind_clears_both_drafts_and_updates_menu(self) -> None:
        self._workout("te-runner", "runner-w1", "2026-07-22", "Кросс участника")
        runner_context = self._context(1002)
        fixed = datetime(2026, 7, 22, 9, tzinfo=timezone.utc)
        with patch("tendura.telegram.bot.datetime") as clock:
            clock.now.side_effect = lambda tz: fixed.astimezone(tz)
            update, message = self._message_update(1002)
            await _prepare_feedback(update, runner_context)
            update, message = self._message_update(1002)
            runner_context.args = ["Старый отчёт"]
            await _prepare_comment(update, runner_context)
            old_markup, _ = self._last_markup(message)
            old_send = _buttons(old_markup)["Отправить"]
            self.assertIn("feedback_draft", self.application.user_data[1002])
            self.assertIn("comment_draft", self.application.user_data[1002])

            self.oauth_external_id = "te-runner"
            update, message = self._message_update(1002)
            await connect_command(update, runner_context)
            url = _button_objects(
                message.reply_photo.await_args.kwargs["reply_markup"]
            )["Открыть Training Endurance"].url
            state = parse_qs(url.split("?", 1)[1])["state"][0]
            self.assertTrue(await self.oauth.callback(state, "auth-code"))
            token = await self.oauth.pending_confirmation(self.runner.id, 1002)
            self.assertIsNotNone(token)
            check_update, check_query = self._callback_update(1002, "ac:check")
            await accounts._account_callback(check_update, runner_context)

        call = check_query.message.reply_text.await_args
        self.assertIn("✅ Training Endurance успешно подключён!", call.args[0])
        self.assertIn("/profile", call.args[0])
        self.assertIsNone(check_query.edit_message_text.await_args)
        self.assertNotIn("/menu", call.args[0])
        markup = call.kwargs["reply_markup"]
        self.assertIsInstance(markup, ReplyKeyboardMarkup)
        self.assertEqual(
            [list(row) for row in PARTICIPANT_MENU_LAYOUT]
            + [["Подключить TE повторно", "Проверить подключение с TE"]],
            [[button.text for button in row] for row in markup.keyboard],
        )
        self.assertNotIn("feedback_draft", self.application.user_data[1002])
        self.assertNotIn("comment_draft", self.application.user_data[1002])
        self.assertNotIn("oauth-access", call.args[0])
        self.assertNotIn(token, call.args[0])

        with patch("tendura.telegram.bot.datetime") as clock:
            clock.now.side_effect = lambda tz: fixed.astimezone(tz)
            old_update, old_query = self._callback_update(1002, old_send)
            await _comment_callback(old_update, runner_context)
        self.assertIn(
            "неактуален", old_query.edit_message_text.await_args.args[0]
        )
        self.assertEqual([], self.mutations)

    async def test_bearer_response_with_foreign_records_is_not_offered(self) -> None:
        self._workout("te-owner", "owner-w1", "2026-07-22", "Кросс владельца")
        self.extra_records = [
            {
                "id": "foreign",
                "date": "2026-07-22",
                "type": "WORKOUT",
                "userID": "te-runner",
                "data": {"__typename": "Workout", "name": "Чужой кросс"},
            },
            {
                "id": "missing",
                "date": "2026-07-22",
                "type": "WORKOUT",
                "data": {"__typename": "Workout", "name": "Без ID"},
            },
        ]
        owner_context = self._context(1001)
        fixed = datetime(2026, 7, 22, 9, tzinfo=timezone.utc)
        with patch("tendura.telegram.bot.datetime") as clock:
            clock.now.side_effect = lambda tz: fixed.astimezone(tz)
            update, message = self._message_update(1001)
            owner_context.args = ["Свой отчёт"]
            await _prepare_comment(update, owner_context)
            markup, text = self._last_markup(message)
            self.assertIn("Кросс владельца", text)
            self.assertNotIn("Чужой кросс", text)
            self.assertNotIn("Без ID", text)
            self.assertEqual(["owner-w1"], list(owner_context.user_data["comment_draft"].candidates))
            send = _buttons(markup)["Отправить"]
            confirm_update, confirm_query = self._callback_update(1001, send)
            await _comment_callback(confirm_update, owner_context)
        self.assertEqual(1, len(self.mutations))
        self.assertEqual("te-owner", self.mutations[0]["athlete"])
        self.assertEqual("owner-w1", self.mutations[0]["variables"]["id"])
        self.assertIn("сохранён", confirm_query.edit_message_text.await_args.args[0])

    async def test_te_timeout_is_reported_once_without_secrets(self) -> None:
        self._workout("te-runner", "runner-w1", "2026-07-22", "Кросс участника")
        runner_context = self._context(1002)
        fixed = datetime(2026, 7, 22, 9, tzinfo=timezone.utc)
        with patch("tendura.telegram.bot.datetime") as clock:
            clock.now.side_effect = lambda tz: fixed.astimezone(tz)
            update, message = self._message_update(1002)
            runner_context.args = ["Отчёт"]
            await _prepare_comment(update, runner_context)
            markup, _ = self._last_markup(message)
            send = _buttons(markup)["Отправить"]
            self.mutation_failure = "timeout"
            confirm_update, confirm_query = self._callback_update(1002, send)
            await _comment_callback(confirm_update, runner_context)

        self.assertEqual(1, len(self.mutations))
        text = confirm_query.edit_message_text.await_args.args[0]
        self.assertIn("Не удалось сохранить", text)
        self.assertNotIn("token-runner", text)
        self.assertNotIn("private timeout detail", text)
        self.assertEqual(
            "preview", runner_context.user_data["comment_draft"].stage
        )

    async def test_invitation_start_shows_participant_menu_keyboard(self) -> None:
        now = time.time()
        for token in ("invite-new", "invite-registered"):
            self.store.create_invitation(
                token, created_at=now, expires_at=now + 86400
            )
        expected_menu = [[accounts.CONNECT_LABEL]]
        for token in ("invite-new", "invite-new", "invite-registered"):
            update, message = self._message_update(1003)
            context = self._context(1003)
            context.args = [token]
            await start_command(update, context, menu_handler=_show_menu)
            self.assertEqual(1, message.reply_text.await_count)
            menu_call = message.reply_text.await_args
            self.assertEqual(accounts.PRE_CONNECT_GREETING, menu_call.args[0])
            markup = menu_call.kwargs["reply_markup"]
            self.assertIsInstance(markup, ReplyKeyboardMarkup)
            self.assertEqual(
                expected_menu,
                [[button.text for button in row] for row in markup.keyboard],
            )
        profiles = [
            profile
            for profile in self.store.list_profiles()
            if profile.telegram_id == 1003
        ]
        self.assertEqual(1, len(profiles))

    async def test_coros_admin_and_menu_permissions(self) -> None:
        owner_context = self._context(1001)
        runner_context = self._context(1002)
        owner_update, owner_message = self._message_update(1001)
        runner_update, runner_message = self._message_update(1002)

        await _show_menu(owner_update, owner_context)
        owner_markup = owner_message.reply_text.await_args.kwargs["reply_markup"]
        self.assertIsInstance(owner_markup, ReplyKeyboardMarkup)
        self.assertEqual(
            [list(row) for row in MENU_LAYOUT]
            + [["Подключить TE повторно", "Проверить подключение с TE"]],
            [[button.text for button in row] for row in owner_markup.keyboard],
        )
        await _show_menu(runner_update, runner_context)
        runner_markup = runner_message.reply_text.await_args.kwargs["reply_markup"]
        self.assertIsInstance(runner_markup, ReplyKeyboardMarkup)
        self.assertEqual(
            [list(row) for row in PARTICIPANT_MENU_LAYOUT]
            + [["Подключить TE повторно", "Проверить подключение с TE"]],
            [[button.text for button in row] for row in runner_markup.keyboard],
        )
        self.assertNotIn(
            "Отчёт из COROS",
            [button.text for row in runner_markup.keyboard for button in row],
        )

        start_update, start_message = self._message_update(1002)
        await start_command(
            start_update, runner_context, menu_handler=_show_menu
        )
        start_markup = start_message.reply_text.await_args.kwargs["reply_markup"]
        self.assertEqual(
            [list(row) for row in PARTICIPANT_MENU_LAYOUT]
            + [["Подключить TE повторно", "Проверить подключение с TE"]],
            [[button.text for button in row] for row in start_markup.keyboard],
        )

        self.store.delete_connection(self.runner.id, PROVIDER)
        before_update, before_message = self._message_update(1002)
        await _show_menu(before_update, runner_context)
        before_call = before_message.reply_text.await_args
        self.assertEqual(accounts.PRE_CONNECT_GREETING, before_call.args[0])
        before_markup = before_call.kwargs["reply_markup"]
        self.assertEqual(
            [[accounts.CONNECT_LABEL]],
            [[button.text for button in row] for row in before_markup.keyboard],
        )
        before_start_update, before_start_message = self._message_update(1002)
        await start_command(
            before_start_update, runner_context, menu_handler=_show_menu
        )
        self.assertEqual(1, before_start_message.reply_text.await_count)
        before_start_call = before_start_message.reply_text.await_args
        self.assertEqual(accounts.PRE_CONNECT_GREETING, before_start_call.args[0])
        before_start_markup = before_start_call.kwargs["reply_markup"]
        self.assertEqual(
            [[accounts.CONNECT_LABEL]],
            [[button.text for button in row] for row in before_start_markup.keyboard],
        )

        # Админ-команды не предлагаются участникам в меню команд.
        set_commands = AsyncMock()
        fake_application = SimpleNamespace(
            bot_data={"settings": self.settings},
            bot=SimpleNamespace(set_my_commands=set_commands),
        )
        await _set_commands(fake_application)
        calls = set_commands.await_args_list
        self.assertEqual(2, len(calls))
        participant_names = [item.command for item in calls[0].args[0]]
        self.assertNotIn("comment_coros", participant_names)
        for admin in ("invite", "invite_shared", "revoke", "status", "block", "unblock"):
            self.assertNotIn(admin, participant_names)
        self.assertIn("profile", participant_names)
        owner_names = [item.command for item in calls[1].args[0]]
        for admin in ("invite", "invite_shared", "revoke", "status", "block", "unblock"):
            self.assertIn(admin, owner_names)
        self.assertIn("comment_coros", owner_names)
        self.assertEqual(
            [item.command for item in ACCOUNT_COMMANDS[:9]],
            [item.command for item in PARTICIPANT_ACCOUNT_COMMANDS],
        )

        for invite_handler in (invite_command, invite_shared_command):
            invite_update, invite_message = self._message_update(1002)
            await invite_handler(invite_update, runner_context)
            self.assertIn(
                "только владельцу", invite_message.reply_text.await_args.args[0]
            )
        self.assertEqual([], self.store.list_invitations())

        # Участник не входит в COROS-обработчики, включая /cc и /cc-кнопку меню.
        for handler in (_comment_coros, _coros_connect, _coros_status, _coros_cancel):
            update, message = self._message_update(1002)
            await handler(update, runner_context)
            self.assertIn(
                "только владельцу", message.reply_text.await_args.args[0]
            )
            self.coros_client.activities_on.assert_not_awaited()
            self.coros_oauth.start.assert_not_awaited()
            self.coros_oauth.status.assert_not_awaited()
            self.coros_oauth.cancel.assert_not_awaited()
        menu_button_update, menu_button_message = self._message_update(
            1002, "Отчёт из COROS"
        )
        await _menu_button(menu_button_update, runner_context)
        self.assertIn(
            "только владельцу",
            menu_button_message.reply_text.await_args.args[0],
        )
        self.assertEqual([], self.requests)

        owner_coros_update, owner_coros_message = self._message_update(1001)
        await _coros_connect(owner_coros_update, owner_context)
        self.coros_oauth.start.assert_awaited_once()
        self.assertIn(
            "https://coros.example/login",
            owner_coros_message.reply_text.await_args.args[0],
        )


if __name__ == "__main__":
    unittest.main()
