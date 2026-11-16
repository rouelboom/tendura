"""Ежедневная доставка тренировок в Telegram."""

from __future__ import annotations

import asyncio
import fcntl
import os
import time
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime

from telegram.constants import ParseMode
from telegram.ext import Application, ContextTypes

from tendura.config import Settings
from tendura.coros.client import (
    CorosAuthorizationError, CorosClient, CorosError, CorosTemporaryError,
    CorosUncertainError,
)
from tendura.core.notification_state import NotificationState
from tendura.telegram.formatting import format_workouts
from tendura.training_endurance.client import TrainingEnduranceClient, TrainingEnduranceError


COROS_DELIVERY_TIMEOUT = 10


def schedule_daily_notifications(application: Application) -> None:
    settings: Settings = application.bot_data["settings"]
    application.job_queue.run_once(
        _check_coros_authorization, when=0, name="coros-startup",
        job_kwargs={"misfire_grace_time": None},
    )
    application.job_queue.run_daily(
        _check_coros_authorization,
        time=settings.notification_time.replace(tzinfo=settings.timezone),
        name="coros-authorization",
    )
    application.job_queue.run_daily(
        _send_daily_notification,
        time=settings.notification_time.replace(tzinfo=settings.timezone),
        name="daily-workouts",
    )


async def _send_daily_notification(context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    now = datetime.now(settings.timezone)
    state = NotificationState(settings.state_db)
    if state.was_sent(now.date()):
        return
    client: TrainingEnduranceClient = context.application.bot_data["training_client"]
    try:
        workouts = await client.calendar_entries(
            user_id=settings.training_endurance_user_id or "", dates=[now.date()]
        )
    except TrainingEnduranceError:
        return
    await context.bot.send_message(
        chat_id=settings.allowed_telegram_id,
        text=format_workouts(workouts),
        parse_mode=ParseMode.HTML,
    )
    state.mark_sent(now.date())


@asynccontextmanager
async def _coros_delivery_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path) + ".coros-notifications.lock", os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                await asyncio.sleep(0.05)
        yield
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


async def _authorization_state(client: CorosClient, state=None) -> tuple[str, float | None]:
    try:
        await client.check_authorization()
        if state is None:
            return "healthy", None
        mcp = await client.mcp_state(state) if isinstance(client, CorosClient) else state.mcp_state()
        return mcp if mcp else ("unknown", None)
    except (CorosAuthorizationError, CorosUncertainError):
        return "authorization", None
    except CorosTemporaryError:
        return "temporary", None
    except CorosError:
        return "other", None


async def _check_coros_authorization(context: ContextTypes.DEFAULT_TYPE) -> None:
    client: CorosClient = context.application.bot_data["coros_client"]
    settings: Settings = context.application.bot_data.get("settings")
    if settings is None or not hasattr(settings, "state_db"):
        await _authorization_state(client)
        return
    async with AsyncExitStack() as stack:
        deadline = asyncio.timeout(COROS_DELIVERY_TIMEOUT)
        try:
            async with deadline:
                await stack.enter_async_context(_coros_delivery_lock(settings.state_db))
        except TimeoutError:
            if not deadline.expired():
                raise
            return
        await _deliver_coros_authorization(context)


async def _deliver_coros_authorization(context: ContextTypes.DEFAULT_TYPE) -> None:
    client: CorosClient = context.application.bot_data["coros_client"]
    settings: Settings = context.application.bot_data["settings"]
    state = NotificationState(settings.state_db)
    category, since = await _authorization_state(client, state)
    now = time.time()
    if not state.coros_transition(category, now, since):
        return
    messages = {
        "authorization": "COROS требует внимания: необходимо повторно войти или проверить состояние авторизации.",
        "temporary": "COROS длительное время недоступен. Проверьте соединение и повторите позже.",
        "healthy": "Проверка авторизации COROS снова проходит успешно.",
    }
    deadline = asyncio.timeout(COROS_DELIVERY_TIMEOUT)
    try:
        async with deadline:
            await context.bot.send_message(chat_id=settings.allowed_telegram_id, text=messages[category])
    except TimeoutError:
        if not deadline.expired():
            raise
        return
    state.mark_coros_sent(category, now)
