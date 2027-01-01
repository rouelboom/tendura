"""Ежедневная доставка тренировок в Telegram."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import logging
import os
import time
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import date, datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import Application, ContextTypes

from tendura.config import Settings
from tendura.coros.client import (
    CorosAuthorizationError, CorosClient, CorosError, CorosTemporaryError,
    CorosUncertainError,
)
from tendura.core.models import CalendarEntry, Workout
from tendura.core.notification_state import NotificationState
from tendura.telegram.formatting import format_workouts
from tendura.training_endurance.client import TrainingEnduranceClient, TrainingEnduranceError
from tendura.training_endurance.oauth import (
    PROVIDER,
    TrainingEnduranceOAuthNotConnectedError,
)


COROS_DELIVERY_TIMEOUT = 10
DAILY_KIND = "daily"
PERSONAL_DELIVERY_CONCURRENCY = 5
FAILURE_RETRY_DELAY = 15 * 60
_failure_retries: dict[tuple[str, int, str], tuple[date | None, float]] = {}
logger = logging.getLogger(__name__)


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
    if getattr(settings, "te_oauth", None) is None:
        application.job_queue.run_daily(
            _send_daily_notification,
            time=settings.notification_time.replace(tzinfo=settings.timezone),
            name="daily-workouts",
        )
    else:
        # APScheduler не запускает first=0 сразу; первый запуск нужен для догонки после рестарта.
        application.job_queue.run_repeating(
            _send_personal_notifications,
            interval=60,
            first=1,
            name="daily-workouts",
            job_kwargs={"max_instances": 1, "coalesce": True},
        )


def _summary_dates(day: date) -> list[date]:
    return [day - timedelta(days=n) for n in range(7, -1, -1)]


def missing_response(workout: Workout, action: str) -> bool:
    if action == "comment":
        return not (workout.post_activity_comment or "").strip()
    return workout.feeling_score is None


def workout_key(item: Workout) -> str:
    # Telegram ограничивает callback_data 64 байтами, а длина ID не фиксирована.
    return hashlib.sha256(f"{item.user_id}:{item.date}:{item.id}".encode()).hexdigest()[:24]


def _daily_summary(entries: list[CalendarEntry], day: date, offset: int = 0) -> dict:
    text = format_workouts([item for item in entries if item.date == day])
    labels = {"comment": "отчёт", "feedback": "самочувствие"}
    actions = []
    captions = {"comment": "📝 Отчёт", "feedback": "💪 Самочувствие"}
    lines = []
    for item in sorted(entries, key=lambda entry: entry.date, reverse=True):
        if not isinstance(item, Workout) or not day - timedelta(days=7) <= item.date < day:
            continue
        missing = [key for key in labels if missing_response(item, key)]
        if missing:
            for key in missing:
                actions.append(InlineKeyboardButton(
                    f"{captions[key]} · {item.date:%d.%m} {item.title}",
                    callback_data=f"summary:{day}:{key}:{workout_key(item)}",
                ))
            fields = " и ".join(labels[key] for key in missing)
            lines.append(f"{item.date:%d.%m} · {escape(item.title)} — {fields}")
    if not lines:
        return {"text": text}
    if len(actions) <= 5:
        buttons = actions
    else:
        if offset >= len(actions):
            offset = 0
        buttons = actions[offset:offset + 4]
        more = offset + 4 < len(actions)
        buttons.append(InlineKeyboardButton(
            "Показать остальные" if more else "К первым",
            callback_data=f"summary:{day}:page:{offset + 4 if more else 0}",
        ))
    markup = InlineKeyboardMarkup([[button] for button in buttons])
    heading = "\n\n<b>Осталось добавить</b>"
    if len(text) + len(heading) + 32 > 4096:
        return {"text": text, "reply_markup": markup}
    text += heading
    for index, line in enumerate(lines):
        if len(text) + len(line) + 32 > 4096:
            text += f"\nЕщё тренировок: {len(lines) - index}"
            break
        text += "\n" + line
    return {"text": text, "reply_markup": markup}


async def _send_daily_notification(context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    now = datetime.now(settings.timezone)
    state = NotificationState(settings.state_db)
    if state.was_sent(now.date()):
        return
    client: TrainingEnduranceClient = context.application.bot_data["training_client"]
    try:
        workouts = await client.calendar_entries(
            user_id=settings.training_endurance_user_id or "", dates=_summary_dates(now.date())
        )
    except TrainingEnduranceError:
        return
    await context.bot.send_message(
        chat_id=settings.allowed_telegram_id,
        **_daily_summary(workouts, now.date()),
        parse_mode=ParseMode.HTML,
    )
    state.mark_sent(now.date())


async def _send_personal_notifications(context: ContextTypes.DEFAULT_TYPE) -> None:
    application = context.application
    settings = application.bot_data["settings"]
    store = application.bot_data["profile_store"]
    oauth = application.bot_data["te_oauth"]
    state = NotificationState(settings.state_db)
    profiles = [
        profile
        for profile in store.list_profiles()
        if profile.status == "active" and profile.notifications_enabled
    ]
    for start in range(0, len(profiles), PERSONAL_DELIVERY_CONCURRENCY):
        batch = profiles[start:start + PERSONAL_DELIVERY_CONCURRENCY]
        await asyncio.gather(
            *(
                _deliver_personal_notification(
                    context, settings, store, oauth, state, profile
                )
                for profile in batch
            )
        )


async def _deliver_personal_notification(
    context, settings, store, oauth, state, profile
) -> None:
    retry_key = (str(settings.state_db), profile.id, DAILY_KIND)
    day: date | None = None
    try:
        now = datetime.now(ZoneInfo(profile.timezone))
        day = now.date()
        if now.time() < profile.notification_time:
            return
        if state.was_delivered(profile.id, DAILY_KIND, day):
            _failure_retries.pop(retry_key, None)
            return
        retry = _failure_retries.get(retry_key)
        if retry is not None and retry[0] == day and time.time() < retry[1]:
            return
        try:
            access = await oauth.access(profile.id)
        except TrainingEnduranceOAuthNotConnectedError:
            return
        client = TrainingEnduranceClient(bearer_token=access.access_token)
        entries = await client.calendar_entries(
            user_id=access.external_id, dates=_summary_dates(day)
        )
        current = _current_delivery_target(
            store, state, profile, access, day
        )
        if current is None:
            return
        await context.bot.send_message(
            chat_id=current.telegram_id,
            **_daily_summary(entries, day),
            parse_mode=ParseMode.HTML,
        )
        state.mark_delivered(profile.id, DAILY_KIND, day)
        _failure_retries.pop(retry_key, None)
    except Exception as error:
        _failure_retries[retry_key] = (
            day,
            time.time() + FAILURE_RETRY_DELAY,
        )
        logger.warning(
            "Не удалось доставить ежедневное уведомление профилю %s: %s",
            profile.id,
            type(error).__name__,
        )


def _current_delivery_target(store, state, profile, access, day):
    current = store.get_profile(profile.id)
    if (
        current is None
        or current.status != "active"
        or not current.notifications_enabled
        or current.telegram_id != profile.telegram_id
    ):
        return None
    now = datetime.now(ZoneInfo(current.timezone))
    if now.date() != day or now.time() < current.notification_time:
        return None
    if state.was_delivered(current.id, DAILY_KIND, day):
        return None
    connection = store.load_connection(current.id, PROVIDER)
    if (
        connection is None
        or connection.version != access.version
        or connection.external_id != access.external_id
    ):
        return None
    return current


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
