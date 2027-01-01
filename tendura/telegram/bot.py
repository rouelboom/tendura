"""Telegram-витрина Tendura."""

from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from html import escape
from typing import Literal
from zoneinfo import ZoneInfo

from httpx import Limits
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Message,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from tendura.telegram.voice import ASR_SOCKET, transcribe
from tendura.application.workouts import (
    GetWorkouts,
    WorkoutPeriod,
    dates_for_period,
)
from tendura.config import Settings
from tendura.coros.client import (
    CorosActivity, CorosAuthorizationError, CorosClient, CorosError, CorosLocalError,
    CorosResponseError, CorosTemporaryError, CorosUncertainError,
)
from tendura.coros.oauth import CallbackServer, CorosOAuth
from tendura.core.feedback import (
    EXERTION_OPTIONS,
    FEELING_OPTIONS,
    FeedbackOption,
    option_by_display_value,
)
from tendura.core.models import Workout
from tendura.core.notification_state import NotificationState
from tendura.telegram.accounts import (
    ACCOUNT_COMMANDS,
    CHECK_LABEL,
    CONNECT_LABEL,
    MENU_CONNECTION_LABELS,
    MENU_GREETING,
    MENU_LAYOUT,
    PARTICIPANT_ACCOUNT_COMMANDS,
    PARTICIPANT_MENU_LAYOUT,
    PRE_CONNECT_GREETING,
    RECONNECT_LABEL,
    check_command,
    connect_command,
    connection_connected,
    menu_keyboard,
    setup_accounts,
)
from tendura.telegram.formatting import format_workouts
from tendura.telegram.notifications import (
    _daily_summary, _summary_dates, missing_response, schedule_daily_notifications, workout_key,
)
from tendura.telegram.polling import PollingRequest
from tendura.training_endurance.client import TrainingEnduranceClient, TrainingEnduranceError
from tendura.training_endurance.oauth import (
    TrainingEnduranceAccess,
    TrainingEnduranceOAuthConnectionChangedError,
    TrainingEnduranceOAuthError,
    TrainingEnduranceOAuthNotConnectedError,
    TrainingEnduranceOAuthRevokedError,
    TrainingEnduranceOAuthTemporaryError,
)


BOT_COMMANDS = (
    BotCommand("today", "Тренировки на сегодня"),
    BotCommand("tomorrow", "Тренировки на завтра"),
    BotCommand("week", "Тренировки на неделю"),
    BotCommand("feedback", "Самочувствие и нагрузка"),
    BotCommand("comment_coros", "Голосовой отчёт из COROS"),
    BotCommand("comment", "Подготовить отчёт Training Endurance"),
    BotCommand("confirm", "Подтвердить подготовленный отчёт"),
    BotCommand("cancel", "Отменить подготовленный отчёт"),
    BotCommand("edit", "Изменить подготовленный отчёт"),
)
PARTICIPANT_BOT_COMMANDS = tuple(
    command for command in BOT_COMMANDS if command.command != "comment_coros"
)

WORKOUT_WINDOW_DAYS = 7
MENU_TEXT_LABELS = (
    tuple(label for row in MENU_LAYOUT for label in row)
    + MENU_CONNECTION_LABELS
)


@dataclass
class FeedbackDraft:
    token: str
    candidates: dict[str, Workout] = field(default_factory=dict)
    workout: Workout | None = None
    feeling: FeedbackOption | None = None
    exertion: FeedbackOption | None = None
    stage: Literal["select", "feeling", "exertion", "preview", "saving"] = "select"
    profile_id: int | None = None
    connection_version: int | None = None
    athlete_id: str | None = None
    summary: tuple[Message, date] | None = None


@dataclass
class CommentDraft:
    token: str
    text: str | None
    source: str | None = None
    candidates: dict[str, Workout] = field(default_factory=dict)
    workout: Workout | None = None
    stage: Literal["select", "coros", "text", "preview", "saving"] = "select"
    from_coros: bool = False
    voice_pending: bool = False
    coros_choices: dict[str, CorosActivity] = field(default_factory=dict)
    preview_version: int = 0
    profile_id: int | None = None
    connection_version: int | None = None
    athlete_id: str | None = None
    summary: tuple[Message, date] | None = None


def build_application(settings: Settings) -> Application:
    settings.validate_runtime()
    builder = (
        Application.builder()
        .token(settings.telegram_token or "")
        .post_init(_set_commands)
    )
    # Закрываем соединение после каждого long poll, чтобы не зависеть от старого туннеля Xray.
    polling_request = PollingRequest(
        connection_pool_size=1,
        proxy=settings.telegram_proxy,
        httpx_kwargs={
            "limits": Limits(max_connections=1, max_keepalive_connections=0),
            "trust_env": False,
        },
    )
    builder = builder.get_updates_request(polling_request)
    if settings.telegram_proxy:
        builder = builder.proxy(settings.telegram_proxy)
    application = builder.build()
    application.bot_data["settings"] = settings
    if settings.te_oauth is None:
        client = TrainingEnduranceClient(
            settings.training_endurance_session,
            cookie=settings.training_endurance_cookie,
        )
        application.bot_data["training_client"] = client
        application.bot_data["get_workouts"] = GetWorkouts(
            client, user_id=settings.training_endurance_user_id or ""
        )
    application.bot_data["coros_client"] = CorosClient(settings.coros_oauth_file, state=NotificationState(settings.state_db))
    if settings.coros_redirect_uri:
        oauth = CorosOAuth(application.bot_data["coros_client"], settings.coros_redirect_uri)
        application.bot_data["coros_oauth"] = oauth
        application.bot_data["coros_callback"] = CallbackServer(oauth, settings.coros_callback_port)
    if settings.te_oauth is not None:
        setup_accounts(application, menu_handler=_show_menu)
    if (
        "coros_callback" in application.bot_data
        or "te_callback" in application.bot_data
    ):
        application.post_shutdown = _shutdown_callback
    application.add_handler(CommandHandler(("start", "menu"), _show_menu))
    application.add_handler(
        MessageHandler(filters.Text(MENU_TEXT_LABELS), _menu_button)
    )
    application.add_handler(CommandHandler(("today", "t"), _today))
    application.add_handler(CommandHandler(("tomorrow", "tm"), _tomorrow))
    application.add_handler(CommandHandler(("week", "w"), _week))
    application.add_handler(CallbackQueryHandler(
        _summary_callback,
        pattern=r"^summary:\d{4}-\d{2}-\d{2}:(?:page:\d+|(?:comment|feedback):[a-f0-9]{24})$",
    ))
    application.add_handler(CallbackQueryHandler(
        _reminder_callback, pattern=r"^remind:(comment|feedback):\d{4}-\d{2}-\d{2}$"
    ))
    application.add_handler(CommandHandler(("feedback", "f"), _prepare_feedback))
    application.add_handler(
        CallbackQueryHandler(_feedback_callback, pattern=r"^feedback:")
    )
    application.add_handler(CommandHandler(("comment_coros", "cc"), _comment_coros))
    application.add_handler(CommandHandler("coros_connect", _coros_connect))
    application.add_handler(CommandHandler("coros_cancel", _coros_cancel))
    application.add_handler(CommandHandler("coros_status", _coros_status))
    application.add_handler(
        MessageHandler(filters.Regex(r"^/comment-coros(?:@\w+)?\s*$"), _comment_coros)
    )
    application.add_handler(CommandHandler(("comment", "c"), _prepare_comment))
    application.add_handler(CommandHandler(("confirm", "ok"), _confirm_comment))
    application.add_handler(CommandHandler(("cancel", "x"), _cancel_comment))
    application.add_handler(CommandHandler(("edit", "e"), _edit_comment))
    application.add_handler(
        CallbackQueryHandler(_comment_callback, pattern=r"^comment:")
    )
    application.add_handler(
        MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.VOICE, _receive_comment_text)
    )
    schedule_daily_notifications(application)
    return application


async def _set_commands(application: Application) -> None:
    for key in ("coros_callback", "te_callback"):
        server = application.bot_data.get(key)
        if server:
            await server.start()
    return_url = await _telegram_return_url(application)
    if return_url:
        for key in ("coros_callback", "te_callback"):
            server = application.bot_data.get(key)
            if server:
                server.return_url = return_url
    settings = application.bot_data.get("settings")
    if settings is not None and getattr(settings, "te_oauth", None) is not None:
        owner = getattr(settings, "allowed_telegram_id", None)
        if owner is None:
            await application.bot.set_my_commands(BOT_COMMANDS + ACCOUNT_COMMANDS)
        else:
            await application.bot.set_my_commands(
                PARTICIPANT_BOT_COMMANDS + PARTICIPANT_ACCOUNT_COMMANDS
            )
            await application.bot.set_my_commands(
                BOT_COMMANDS + ACCOUNT_COMMANDS,
                scope=BotCommandScopeChat(chat_id=owner),
            )
        return
    await application.bot.set_my_commands(BOT_COMMANDS)


async def _telegram_return_url(application: Application) -> str | None:
    bot = getattr(application, "bot", None)
    username = getattr(bot, "username", None)
    if not username:
        get_me = getattr(bot, "get_me", None)
        if get_me is None:
            return None
        try:
            me = await get_me()
        except TelegramError:
            return None
        username = getattr(me, "username", None)
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", username):
        return None
    return f"tg://resolve?domain={username}"


async def _shutdown_callback(application: Application) -> None:
    for key in ("coros_callback", "te_callback"):
        server = application.bot_data.get(key)
        if server:
            await server.close()


def _oauth_enabled(settings) -> bool:
    return getattr(settings, "te_oauth", None) is not None


def _context_oauth_enabled(context) -> bool:
    application = getattr(context, "application", None)
    bot_data = getattr(application, "bot_data", None)
    if not isinstance(bot_data, Mapping):
        return False
    return _oauth_enabled(bot_data.get("settings"))


def _private_chat(update) -> bool:
    user = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    return bool(
        user
        and chat
        and getattr(chat, "type", None) == "private"
        and chat.id == user.id
    )


def _active_profile(context, user_id: int):
    application = getattr(context, "application", None)
    bot_data = getattr(application, "bot_data", None)
    if not isinstance(bot_data, Mapping):
        return None
    store = bot_data.get("profile_store")
    if store is None:
        return None
    profile = store.get_profile_by_telegram_id(user_id)
    if profile is None or profile.status != "active":
        return None
    return profile


def _oauth_error_message(error: TrainingEnduranceOAuthError) -> str:
    if isinstance(error, TrainingEnduranceOAuthNotConnectedError):
        return "Training Endurance не подключён. Подключите его командой /connect."
    if isinstance(error, TrainingEnduranceOAuthConnectionChangedError):
        return (
            "Подключение Training Endurance изменилось. "
            "Начните действие заново."
        )
    if isinstance(error, TrainingEnduranceOAuthRevokedError):
        return (
            "Доступ Training Endurance отозван. "
            "Подключите аккаунт заново командой /connect."
        )
    if isinstance(error, TrainingEnduranceOAuthTemporaryError):
        return "Training Endurance временно недоступен. Повторите позже."
    return "Не удалось получить доступ Training Endurance. Проверьте подключение."


async def _oauth_access_for(
    target,
    context: ContextTypes.DEFAULT_TYPE,
    profile_id: int,
    *,
    expected_version: int | None = None,
) -> TrainingEnduranceAccess | None:
    oauth = context.application.bot_data.get("te_oauth")
    if oauth is None:
        await _send(target, "Подключение Training Endurance не настроено.")
        return None
    try:
        return await oauth.access(
            profile_id, expected_version=expected_version
        )
    except TrainingEnduranceOAuthError as error:
        await _send(target, _oauth_error_message(error))
        return None


async def _oauth_draft_access(
    context: ContextTypes.DEFAULT_TYPE,
    draft: CommentDraft | FeedbackDraft,
) -> tuple[TrainingEnduranceAccess | None, str | None]:
    if (
        draft.profile_id is None
        or draft.connection_version is None
        or draft.athlete_id is None
    ):
        return None, "Черновик устарел. Начните действие заново."
    oauth = context.application.bot_data.get("te_oauth")
    if oauth is None:
        return None, "Подключение Training Endurance не настроено."
    try:
        access = await oauth.access(
            draft.profile_id, expected_version=draft.connection_version
        )
    except TrainingEnduranceOAuthError as error:
        return None, _oauth_error_message(error)
    if access.external_id != draft.athlete_id:
        return None, (
            "Подключение Training Endurance изменилось. "
            "Начните действие заново."
        )
    return access, None


async def _draft_is_current(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    draft: CommentDraft | FeedbackDraft,
) -> bool:
    if not _context_oauth_enabled(context):
        return True
    if (
        draft.profile_id is None
        or draft.connection_version is None
        or draft.athlete_id is None
    ):
        return False
    user = getattr(update, "effective_user", None)
    profile = _active_profile(context, user.id) if user is not None else None
    if profile is None or profile.id != draft.profile_id:
        return False
    oauth = context.application.bot_data.get("te_oauth")
    if oauth is None:
        return False
    status = await oauth.status(profile.id)
    return status.connection_version == draft.connection_version


def _draft_timezone(context, draft: CommentDraft | FeedbackDraft):
    if _context_oauth_enabled(context) and draft.profile_id is not None:
        store = context.application.bot_data.get("profile_store")
        profile = store.get_profile(draft.profile_id) if store is not None else None
        if profile is not None:
            return ZoneInfo(profile.timezone)
    settings = context.application.bot_data["settings"]
    return settings.timezone


async def _profile_or_deny(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _private_chat(update):
        await _reply_text(update, "Действие доступно только в личном чате с ботом.")
        return None
    profile = _active_profile(context, update.effective_user.id)
    if profile is None:
        await _reply_text(update, "Доступ к Tendura не разрешён.")
        return None
    return profile


async def _reply_text(update: Update, text: str) -> None:
    message = getattr(update, "effective_message", None)
    if message is not None:
        await message.reply_text(text)


async def _coros_private(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user, chat, message = update.effective_user, update.effective_chat, update.effective_message
    settings = context.application.bot_data["settings"]
    owner = settings.allowed_telegram_id
    if not user or not chat or not message:
        return False
    if user.id != owner:
        if _oauth_enabled(settings):
            await message.reply_text("Команда доступна только владельцу.")
        return False
    if chat.type != "private" or chat.id != owner:
        await message.reply_text("Откройте личный чат с ботом для переподключения COROS.")
        return False
    return True


async def _coros_connect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _coros_private(update, context):
        return
    oauth = context.application.bot_data.get("coros_oauth")
    if oauth is None:
        await update.effective_message.reply_text("Переподключение COROS пока не настроено.")
        return
    try:
        link = await oauth.start()
    except CorosError:
        await update.effective_message.reply_text("Не удалось начать переподключение COROS.")
        return
    try:
        await update.effective_message.reply_text(
            "Откройте одноразовую ссылку для входа в COROS (10 минут). "
            "Не пересылайте её. Результат: /coros_status, отмена: /coros_cancel\n" + link,
            disable_web_page_preview=True,
        )
    except TelegramError:
        try:
            await oauth.cancel()
        except CorosError:
            pass


async def _coros_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _coros_private(update, context):
        return
    oauth = context.application.bot_data.get("coros_oauth")
    if oauth is None:
        await update.effective_message.reply_text("Переподключение COROS пока не настроено.")
        return
    try:
        status = await oauth.status()
    except CorosError:
        await update.effective_message.reply_text("Не удалось прочитать результат переподключения COROS.")
        return
    messages = {
        "pending": "Переподключение COROS ожидает завершения.",
        "processing": "Результат обмена COROS пока неизвестен. При необходимости начните вход заново.",
        "success": "Переподключение COROS успешно: новый доступ сохранён.",
        "failed": "Переподключение COROS не удалось. Доступ этим переподключением не переключён; начните вход заново.",
        "cancelled": "Переподключение COROS отменено. Доступ этим переподключением не переключён.",
        "expired": "Срок переподключения COROS истёк. Начните вход заново.",
        "none": "Переподключение COROS ещё не начиналось.",
    }
    await update.effective_message.reply_text(messages[status])


async def _coros_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _coros_private(update, context):
        return
    oauth = context.application.bot_data.get("coros_oauth")
    try:
        if oauth:
            await oauth.cancel()
    except CorosError:
        await update.effective_message.reply_text("Не удалось отменить переподключение COROS.")
        return
    await update.effective_message.reply_text("Переподключение отменено. Ранее отправленный запрос COROS мог быть обработан.")


async def _show_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = context.application.bot_data["settings"]
    if _oauth_enabled(settings):
        user = update.effective_user
        message = update.effective_message
        if user is None or message is None:
            return
        if not _private_chat(update):
            await message.reply_text("Откройте личный чат с ботом.")
            return
        profile = _active_profile(context, user.id)
        if user.id != settings.allowed_telegram_id and profile is None:
            await message.reply_text("Доступ к Tendura не разрешён.")
            return
        oauth = context.application.bot_data.get("te_oauth")
        connected = bool(
            profile is not None
            and oauth is not None
            and connection_connected(await oauth.status(profile.id))
        )
        await message.reply_text(
            MENU_GREETING if connected else PRE_CONNECT_GREETING,
            reply_markup=menu_keyboard(
                owner=user.id == settings.allowed_telegram_id,
                connected=connected,
            ),
        )
        return
    if not await _allowed(update, context):
        return
    await update.effective_message.reply_text(
        "Выберите действие кнопкой ниже.",
        reply_markup=ReplyKeyboardMarkup(
            [list(row) for row in MENU_LAYOUT],
            resize_keyboard=True,
            is_persistent=True,
        ),
    )


async def _menu_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handlers = {
        "Сегодня": _today,
        "Завтра": _tomorrow,
        "Неделя": _week,
        "Самочувствие и нагрузка": _prepare_feedback,
        "Отчёт из COROS": _comment_coros,
        "Написать отчёт": _prepare_comment,
        CONNECT_LABEL: connect_command,
        RECONNECT_LABEL: connect_command,
        CHECK_LABEL: check_command,
    }
    handler = handlers.get(update.effective_message.text or "")
    if handler is not None:
        await handler(update, context)


async def _profile_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    profile = await _profile_or_deny(update, context)
    if profile is None:
        return None
    return datetime.now(ZoneInfo(profile.timezone)).date()


async def _today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _context_oauth_enabled(context):
        today = await _profile_today(update, context)
        if today is None:
            return
        await _send_period(update, context, [today])
        return
    await _send_period(update, context, [date.today()])


async def _tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _context_oauth_enabled(context):
        today = await _profile_today(update, context)
        if today is None:
            return
        await _send_period(update, context, [today + timedelta(days=1)])
        return
    await _send_period(update, context, [date.today() + timedelta(days=1)])


async def _week(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _context_oauth_enabled(context):
        today = await _profile_today(update, context)
        if today is None:
            return
    else:
        today = date.today()
    await _send_period(update, context, [today + timedelta(days=offset) for offset in range(7)])


async def _summary_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if not await _allowed(update, context):
        return
    _, value, action, key = query.data.split(":")
    try:
        day = date.fromisoformat(value)
        dates = _summary_dates(day)
    except (ValueError, OverflowError):
        return
    message = update.effective_message
    settings = context.application.bot_data["settings"]
    identity = {}
    if _oauth_enabled(settings):
        profile = _active_profile(context, update.effective_user.id)
        if profile is None:
            return
        access = await _oauth_access_for(message, context, profile.id)
        if access is None:
            return
        client = TrainingEnduranceClient(bearer_token=access.access_token)
        user_id = access.external_id
        identity = dict(profile_id=profile.id, connection_version=access.version, athlete_id=user_id)
        timezone = ZoneInfo(profile.timezone)
    else:
        client = context.application.bot_data["training_client"]
        user_id = settings.training_endurance_user_id or ""
        timezone = settings.timezone
    if day > datetime.now(timezone).date():
        return
    try:
        entries = await client.calendar_entries(user_id=user_id, dates=dates)
    except TrainingEnduranceError:
        await message.reply_text("Не удалось загрузить тренировки. Нажмите кнопку в сводке ещё раз.")
        return
    workout = next((
        item for item in entries if isinstance(item, Workout) and item.user_id == user_id
        and item.date in dates[:-1] and workout_key(item) == key
    ), None)
    if action == "page" or workout is None or not missing_response(workout, action):
        offset = int(key) if action == "page" else 0
        await message.edit_text(**_daily_summary(entries, day, offset), parse_mode=ParseMode.HTML)
        return
    if action == "comment":
        draft = _start_comment_draft(context, None, **identity)
    else:
        draft = FeedbackDraft(secrets.token_hex(4), **identity)
        context.user_data["feedback_draft"] = draft
    draft.summary = (message, day)
    draft.candidates = {workout.id: workout}
    await _select_workout(message, context, draft, workout)


async def _refresh_summary(client, draft: CommentDraft | FeedbackDraft) -> None:
    if draft.summary is None or draft.workout is None:
        return
    message, day = draft.summary
    try:
        entries = await client.calendar_entries(
            user_id=draft.workout.user_id, dates=_summary_dates(day)
        )
        await message.edit_text(**_daily_summary(entries, day), parse_mode=ParseMode.HTML)
    except (TrainingEnduranceError, TelegramError):
        # Ответ уже сохранён. Ошибка редактирования не должна привести к повторной записи.
        return


async def _reminder_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    _, action, value = query.data.split(":")
    try:
        end = date.fromisoformat(value)
    except ValueError:
        return
    prepare = _prepare_comment if action == "comment" else _prepare_feedback
    await prepare(update, context, reminder_end=end)


async def _prepare_feedback(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, reminder_end: date | None = None
) -> None:
    if not await _allowed(update, context):
        return
    settings: Settings = context.application.bot_data["settings"]
    if _oauth_enabled(settings):
        profile = _active_profile(context, update.effective_user.id)
        if profile is None:
            return
        access = await _oauth_access_for(
            update.effective_message, context, profile.id
        )
        if access is None:
            return
        draft = FeedbackDraft(
            secrets.token_hex(4),
            profile_id=profile.id,
            connection_version=access.version,
            athlete_id=access.external_id,
        )
        context.user_data["feedback_draft"] = draft
        end = datetime.now(ZoneInfo(profile.timezone)).date()
    else:
        draft = FeedbackDraft(secrets.token_hex(4))
        context.user_data["feedback_draft"] = draft
        end = datetime.now(settings.timezone).date()
    await _offer_workouts(
        update.effective_message, context, draft, _workout_window(reminder_end or end),
        auto_select=True, reminder_action="feedback" if reminder_end else None,
    )


async def _feedback_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    if not await _allowed(update, context):
        return
    _, token, action, value = ((query.data or "").split(":", 3) + ["", "", ""])[:4]
    draft = context.user_data.get("feedback_draft")
    if not isinstance(draft, FeedbackDraft) or draft.token != token:
        await query.edit_message_text(
            "Этот выбор уже неактуален. Запустите /feedback заново."
        )
        return
    if draft.stage == "saving":
        return
    if not await _draft_is_current(update, context, draft):
        await query.edit_message_text(
            "Этот выбор уже неактуален. Запустите /feedback заново."
        )
        return
    if action == "cancel":
        context.user_data.pop("feedback_draft", None)
        await query.edit_message_text("Оценка тренировки отменена.")
        return
    if await _handle_selection_action(query, context, draft, action, value):
        return
    if draft.workout is None:
        return
    if action == "restart" and draft.stage == "preview":
        await _show_feedback_options(query, context, draft, draft.workout)
        return
    if action == "confirm" and draft.stage == "preview":
        await _save_feedback(query, context, draft)
        return
    if not value.isdigit():
        return
    if action == "feeling" and draft.stage == "feeling":
        option = option_by_display_value(FEELING_OPTIONS, int(value))
        if option is None:
            return
        draft.feeling = option
        draft.exertion = None
        draft.stage = "exertion"
        await query.edit_message_text(
            _options_text(
                "Нагрузка",
                "Насколько тяжёлой ощущалась основная часть тренировки?",
                EXERTION_OPTIONS,
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=_options_keyboard(draft, "exertion", EXERTION_OPTIONS),
        )
        return
    if action == "exertion" and draft.stage == "exertion":
        option = option_by_display_value(EXERTION_OPTIONS, int(value))
        if option is None:
            return
        draft.exertion = option
        draft.stage = "preview"
        await query.edit_message_text(
            _feedback_preview(draft),
            parse_mode=ParseMode.HTML,
            reply_markup=_draft_keyboard(
                draft, [("Сохранить", "confirm"), ("Выбрать заново", "restart")]
            ),
        )


async def _show_feedback_options(
    target, context: ContextTypes.DEFAULT_TYPE, draft: FeedbackDraft, workout: Workout
) -> None:
    today = datetime.now(_draft_timezone(context, draft)).date()
    draft.workout = workout
    draft.feeling = None
    draft.exertion = None
    draft.stage = "feeling"
    text = _options_text(
        "Самочувствие",
        f"Тренировка {workout.date:%d.%m} «{workout.title}». "
        "Как вы чувствовали себя во время тренировки? Выберите один вариант.",
        FEELING_OPTIONS,
    )
    await _send(
        target,
        text,
        _options_keyboard(
            draft,
            "feeling",
            FEELING_OPTIONS,
            [("Другая тренировка", f"days:{today.isoformat()}")],
        ),
        parse_mode=ParseMode.HTML,
    )


async def _save_feedback(query, context, draft: FeedbackDraft) -> None:
    if draft.feeling is None or draft.exertion is None:
        return
    draft.stage = "saving"
    settings: Settings = context.application.bot_data["settings"]
    if _oauth_enabled(settings):
        workout = draft.workout
        if workout is None or draft.candidates.get(workout.id) != workout:
            draft.stage = "preview"
            await query.edit_message_text(
                "Выбранная тренировка неактуальна. Запустите /feedback заново."
            )
            return
        access, error_text = await _oauth_draft_access(context, draft)
        if access is None or workout.user_id != access.external_id:
            draft.stage = "preview"
            await query.edit_message_text(
                error_text
                or "Выбранная тренировка неактуальна. Запустите /feedback заново."
            )
            return
        client = TrainingEnduranceClient(bearer_token=access.access_token)
        try:
            await client.update_feedback(
                workout,
                feeling_score=draft.feeling.api_value,
                exertion_score=draft.exertion.api_value,
            )
        except TrainingEnduranceError:
            draft.stage = "preview"
            await query.edit_message_text(
                "Не удалось сохранить оценку Training Endurance. "
                "Проверьте подключение и повторите попытку.",
                reply_markup=_draft_keyboard(
                    draft,
                    [("Сохранить", "confirm"), ("Выбрать заново", "restart")],
                ),
            )
            return
    else:
        client = context.application.bot_data["training_client"]
        try:
            await client.update_feedback(
                draft.workout,
                feeling_score=draft.feeling.api_value,
                exertion_score=draft.exertion.api_value,
            )
        except TrainingEnduranceError:
            draft.stage = "preview"
            await query.edit_message_text(
                "Не удалось сохранить оценку. Проверьте сессию и повторите попытку.",
                reply_markup=_draft_keyboard(
                    draft,
                    [("Сохранить", "confirm"), ("Выбрать заново", "restart")],
                ),
            )
            return
    if context.user_data.get("feedback_draft") is draft:
        context.user_data.pop("feedback_draft")
    await _refresh_summary(client, draft)
    await query.edit_message_text(
        "Самочувствие и нагрузка сохранены в Training Endurance."
    )


def _options_text(
    title: str, prompt: str, options: tuple[FeedbackOption, ...]
) -> str:
    entries = "\n\n".join(
        f"<b>{option.display_value} — {escape(option.name)}</b>\n"
        f"{escape(option.description)}"
        for option in options
    )
    return f"<b>{escape(title)}</b>\n{escape(prompt)}\n\n{entries}"


def _options_keyboard(
    draft: FeedbackDraft,
    kind: str,
    options: tuple[FeedbackOption, ...],
    extra: list[tuple[str, str]] | None = None,
) -> InlineKeyboardMarkup:
    return _draft_keyboard(
        draft,
        [
            (f"{option.display_value} · {option.name}", f"{kind}:{option.display_value}")
            for option in options
        ]
        + (extra or []),
    )


def _feedback_preview(draft: FeedbackDraft) -> str:
    feeling = draft.feeling
    exertion = draft.exertion
    workout = draft.workout
    warning = ""
    if _has_feedback(workout):
        warning = "\n\n⚠️ Существующая оценка тренировки будет заменена."
    return (
        f"<b>Тренировка {workout.date:%d.%m.%Y} «{escape(workout.title)}»</b>\n\n"
        f"<b>Самочувствие: {feeling.display_value} — {escape(feeling.name)}</b>\n"
        f"{escape(feeling.description)}\n\n"
        f"<b>Нагрузка: {exertion.display_value} — {escape(exertion.name)}</b>\n"
        f"{escape(exertion.description)}"
        f"{warning}\n\nСохранить эти значения?"
    )


def _has_feedback(workout: Workout) -> bool:
    return workout.feeling_score is not None or workout.exertion_score is not None


async def _send_period(
    update: Update, context: ContextTypes.DEFAULT_TYPE, dates: list[date]
) -> None:
    settings: Settings = context.application.bot_data["settings"]
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return
    if _oauth_enabled(settings):
        if not _private_chat(update):
            await message.reply_text("Доступ к Tendura не разрешён.")
            return
        profile = _active_profile(context, user.id)
        if profile is None:
            await message.reply_text("Доступ к Tendura не разрешён.")
            return
        access = await _oauth_access_for(message, context, profile.id)
        if access is None:
            return
        client = TrainingEnduranceClient(bearer_token=access.access_token)
        get_workouts = GetWorkouts(client, user_id=access.external_id)
        try:
            workouts = await get_workouts.execute(dates)
        except TrainingEnduranceError:
            await message.reply_text(
                "Не удалось получить тренировки Training Endurance. "
                "Проверьте подключение и повторите попытку."
            )
            return
        await message.reply_text(format_workouts(workouts), parse_mode=ParseMode.HTML)
        return
    if user.id != settings.allowed_telegram_id:
        await message.reply_text("Доступ к Tendura не разрешён.")
        return
    get_workouts: GetWorkouts = context.application.bot_data["get_workouts"]
    try:
        workouts = await get_workouts.execute(dates)
    except TrainingEnduranceError:
        await message.reply_text("Не удалось получить тренировки. Проверьте сессию Training Endurance.")
        return
    await message.reply_text(format_workouts(workouts), parse_mode=ParseMode.HTML)


async def _comment_coros(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    if _oauth_enabled(settings):
        user = getattr(update, "effective_user", None)
        if user is None or user.id != settings.allowed_telegram_id:
            await _reply_text(update, "Команда доступна только владельцу.")
            return
    if not await _allowed(update, context):
        return
    if _oauth_enabled(settings):
        profile = _active_profile(context, update.effective_user.id)
        if profile is None:
            return
        access = await _oauth_access_for(
            update.effective_message, context, profile.id
        )
        if access is None:
            return
        today = datetime.now(ZoneInfo(profile.timezone)).date()
        draft = _start_comment_draft(
            context,
            None,
            profile_id=profile.id,
            connection_version=access.version,
            athlete_id=access.external_id,
        )
    else:
        today = datetime.now(settings.timezone).date()
        draft = _start_comment_draft(context, None)
    draft.from_coros = True
    await _offer_workouts(update.effective_message, context, draft, _workout_window(today))


def _coros_error_message(error: CorosError) -> str:
    if isinstance(error, CorosAuthorizationError):
        explanation = "COROS отклонил авторизацию; требуется повторный вход."
    elif isinstance(error, CorosUncertainError):
        explanation = "Результат обновления COROS неизвестен; требуется проверить доступ и повторно войти."
    elif isinstance(error, CorosTemporaryError):
        explanation = "COROS временно недоступен. Повторите позже."
    elif isinstance(error, CorosLocalError):
        explanation = "Не удалось прочитать или сохранить локальное состояние COROS."
    elif isinstance(error, CorosResponseError):
        explanation = "COROS вернул несовместимый ответ авторизации; проверьте конфигурацию."
    else:
        explanation = "Не удалось получить отчёт из COROS. Повторите позже."
    return explanation


_COROS_SYNC_HINT = "Синхронизируйте последние тренировки с часами в приложении COROS и попробуйте снова."
_COROS_RETRY = "🔄 Проверить снова"


async def _offer_coros_activities(target, context, draft: CommentDraft, workout: Workout) -> None:
    client: CorosClient = context.application.bot_data["coros_client"]
    draft.stage = "coros"
    draft.text = draft.source = None
    draft.coros_choices.clear()
    back = ("Другая тренировка", f"days:{workout.date.isoformat()}")
    try:
        activities = await client.activities_on(workout.date)
    except CorosError as error:
        await _send(target, _coros_error_message(error), _draft_keyboard(draft, [back]))
        return
    if not activities:
        await _send(
            target,
            f"Тренировка за {workout.date:%d.%m.%Y} пока не найдена в COROS. {_COROS_SYNC_HINT}",
            _draft_keyboard(draft, [(_COROS_RETRY, "retry_coros"), back]),
        )
        return
    draft.coros_choices = {secrets.token_hex(4): activity for activity in activities}
    if len(activities) == 1:
        await _load_coros_report(target, context, draft, next(iter(draft.coros_choices)))
        return
    await _show_coros_choices(
        target, context, draft, f"Выберите активность COROS за {workout.date:%d.%m.%Y}."
    )


async def _show_coros_choices(
    target, context, draft: CommentDraft, text: str, *, retry_key: str | None = None
) -> None:
    timezone = _draft_timezone(context, draft)
    buttons = []
    if retry_key:
        buttons.append((_COROS_RETRY, f"coros:{retry_key}"))
    for number, (key, activity) in enumerate(draft.coros_choices.items(), start=1):
        if retry_key and len(draft.coros_choices) == 1:
            break
        parts = [f"{number}. {activity.title}"]
        if activity.start_timestamp is not None:
            parts.append(f"{datetime.fromtimestamp(activity.start_timestamp, timezone):%H:%M}")
        if activity.duration_seconds is not None:
            parts.append(str(timedelta(seconds=activity.duration_seconds)))
        if activity.distance_meters is not None:
            parts.append(f"{activity.distance_meters / 1000:g} км")
        buttons.append((" · ".join(parts), f"coros:{key}"))
    buttons.append(("Другая тренировка", f"days:{draft.workout.date.isoformat()}"))
    await _send(target, text, _draft_keyboard(draft, buttons))


async def _load_coros_report(target, context, draft: CommentDraft, key: str) -> None:
    client: CorosClient = context.application.bot_data["coros_client"]
    try:
        detail = await client.activity_detail(draft.coros_choices[key])
    except CorosError as error:
        await _show_coros_choices(target, context, draft, _coros_error_message(error))
        return
    if not detail.report:
        await _show_coros_choices(
            target, context, draft, f"Текстовый отчёт пока недоступен. {_COROS_SYNC_HINT}",
            retry_key=key,
        )
        return
    draft.text = detail.report
    draft.source = f"отчёт COROS «{detail.title}» от {detail.date:%d.%m.%Y}"
    await _show_comment_preview(target, context, draft)


async def _prepare_comment(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, reminder_end: date | None = None
) -> None:
    if not await _allowed(update, context):
        return
    message = update.effective_message
    settings: Settings = context.application.bot_data["settings"]
    text = None if reminder_end else " ".join(context.args or ()) or None
    if _oauth_enabled(settings):
        profile = _active_profile(context, update.effective_user.id)
        if profile is None:
            return
        access = await _oauth_access_for(message, context, profile.id)
        if access is None:
            return
        draft = _start_comment_draft(
            context,
            text,
            profile_id=profile.id,
            connection_version=access.version,
            athlete_id=access.external_id,
        )
        end = datetime.now(ZoneInfo(profile.timezone)).date()
    else:
        draft = _start_comment_draft(context, text)
        end = datetime.now(settings.timezone).date()
    await _offer_workouts(
        message, context, draft, _workout_window(reminder_end or end),
        auto_select=True, reminder_action="comment" if reminder_end else None,
    )


def _start_comment_draft(
    context: ContextTypes.DEFAULT_TYPE,
    text: str | None,
    *,
    source: str | None = None,
    profile_id: int | None = None,
    connection_version: int | None = None,
    athlete_id: str | None = None,
) -> CommentDraft:
    draft = CommentDraft(
        secrets.token_hex(4),
        text,
        source,
        profile_id=profile_id,
        connection_version=connection_version,
        athlete_id=athlete_id,
    )
    context.user_data["comment_draft"] = draft
    return draft


def _workout_window(end: date) -> list[date]:
    return [end - timedelta(days=offset) for offset in range(WORKOUT_WINDOW_DAYS - 1, -1, -1)]


async def _offer_workouts(
    target,
    context: ContextTypes.DEFAULT_TYPE,
    draft: CommentDraft | FeedbackDraft,
    dates: list[date],
    *,
    other_days: bool = False,
    auto_select: bool = False,
    reminder_action: str | None = None,
) -> None:
    settings: Settings = context.application.bot_data["settings"]
    today = datetime.now(_draft_timezone(context, draft)).date()
    draft.stage = "select"
    draft.candidates = {}
    try:
        if _context_oauth_enabled(context):
            access, error_text = await _oauth_draft_access(context, draft)
            if access is None:
                await _send(target, error_text or "Черновик устарел.")
                return
            client = TrainingEnduranceClient(bearer_token=access.access_token)
            entries = await GetWorkouts(
                client, user_id=access.external_id
            ).execute(dates)
            workouts = [
                item
                for item in entries
                if isinstance(item, Workout)
                and item.user_id == access.external_id
            ]
        else:
            client = context.application.bot_data["training_client"]
            workouts = await client.workouts(
                user_id=settings.training_endurance_user_id or "", dates=dates
            )
    except TrainingEnduranceError:
        if reminder_action:
            retry = InlineKeyboardButton(
                "Повторить", callback_data=f"remind:{reminder_action}:{dates[-1].isoformat()}"
            )
            await _send(
                target, "Не удалось получить тренировки Training Endurance.",
                InlineKeyboardMarkup([[retry]]),
            )
            return
        await _send(
            target,
            "Не удалось получить тренировки Training Endurance. "
            + (
                "Текст отчёта сохранён, повторите выбор."
                if isinstance(draft, CommentDraft) and draft.text is not None
                else "Повторите выбор."
            ),
            _draft_keyboard(
                draft,
                [
                    (
                        "Повторить",
                        f"date:{dates[0].isoformat()}"
                        if other_days
                        else f"days:{dates[-1].isoformat()}",
                    )
                ],
            ),
        )
        return
    if reminder_action:
        workouts = [
            item for item in workouts
            if item.date in dates and item.date < today and missing_response(item, reminder_action)
        ]
        if not workouts:
            await _send(target, "За этот период больше нечего заполнять.")
            return
    candidates = sorted(
        (workout for workout in workouts if workout.date <= today),
        key=lambda workout: (
            -workout.date.toordinal(),
            workout.sort if workout.sort is not None else 0,
            workout.id,
        ),
    )
    draft.candidates = {workout.id: workout for workout in candidates}
    if auto_select and len(candidates) == 1:
        await _select_workout(target, context, draft, candidates[0])
        return
    if other_days and not candidates:
        await _offer_workouts(
            target, context, draft, _workout_window(today), auto_select=auto_select
        )
        return
    period = (
        f"{dates[0]:%d.%m}"
        if len(dates) == 1
        else f"{dates[0]:%d.%m}–{dates[-1]:%d.%m}"
    )
    navigation = (
        ("Другие дни", f"days:{today.isoformat()}")
        if other_days
        else ("← Ранее", f"days:{(dates[0] - timedelta(days=1)).isoformat()}")
    )
    buttons = [
        (_workout_label(draft, workout, today=today), f"pick:{workout.id}")
        for workout in candidates
    ]
    question = (
        f"К какой тренировке за {period} прикрепить отчёт?"
        if isinstance(draft, CommentDraft)
        else f"Какую тренировку за {period} оценить?"
    )
    text = (
        question
        if candidates
        else f"За {period} тренировок нет."
    )
    await _send(target, text, _draft_keyboard(draft, buttons + [navigation]))


async def _select_comment_workout(
    target, context: ContextTypes.DEFAULT_TYPE, draft: CommentDraft, workout: Workout
) -> None:
    draft.workout = workout
    if draft.from_coros:
        await _offer_coros_activities(target, context, draft, workout)
        return
    if draft.text is None:
        draft.stage = "text"
        await _send(
            target,
            f"Тренировка {workout.date:%d.%m.%Y} «{workout.title}». "
            + _comment_prompt(target),
        )
        return
    await _show_comment_preview(target, context, draft)


async def _select_workout(
    target,
    context: ContextTypes.DEFAULT_TYPE,
    draft: CommentDraft | FeedbackDraft,
    workout: Workout,
) -> None:
    if isinstance(draft, CommentDraft):
        await _select_comment_workout(target, context, draft, workout)
    else:
        await _show_feedback_options(target, context, draft, workout)


async def _handle_selection_action(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    draft: CommentDraft | FeedbackDraft,
    action: str,
    value: str,
) -> bool:
    """Обрабатывает общие кнопки выбора тренировки; повтор в текущем диалоге игнорируется."""
    if action == "pick":
        if draft.stage == "select" and value in draft.candidates:
            workout = draft.candidates[value]
            if _context_oauth_enabled(context) and (
                draft.athlete_id is None or workout.user_id != draft.athlete_id
            ):
                return True
            await _select_workout(query, context, draft, workout)
        return True
    if action not in ("days", "date"):
        return False
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return True
    if day > datetime.now(_draft_timezone(context, draft)).date():
        return True
    draft.workout = None
    if action == "days":
        await _offer_workouts(query, context, draft, _workout_window(day))
    else:
        await _offer_workouts(query, context, draft, [day], other_days=True)
    return True


async def _comment_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    if not await _allowed(update, context):
        return
    _, token, action, value = ((query.data or "").split(":", 3) + ["", "", ""])[:4]
    draft = context.user_data.get("comment_draft")
    if not isinstance(draft, CommentDraft) or draft.token != token:
        await query.edit_message_text(
            "Этот выбор уже неактуален. Запустите /comment или /comment_coros заново."
        )
        return
    # Повторное нажатие в текущем диалоге не должно затирать уже показанный экран.
    if draft.stage == "saving":
        return
    if not await _draft_is_current(update, context, draft):
        await query.edit_message_text(
            "Этот выбор уже неактуален. Запустите /comment или /comment_coros заново."
        )
        return
    if action == "cancel":
        context.user_data.pop("comment_draft", None)
        await query.edit_message_text("Подготовка отчёта отменена.")
        return
    if await _handle_selection_action(query, context, draft, action, value):
        return
    if action == "coros" and draft.stage == "coros":
        if value in draft.coros_choices:
            await query.edit_message_text("Проверяю отчёт в COROS…")
            await _load_coros_report(query, context, draft, value)
        return
    if action == "retry_coros" and draft.stage == "coros" and not draft.coros_choices:
        await query.edit_message_text("Проверяю тренировки в COROS…")
        await _offer_coros_activities(query, context, draft, draft.workout)
        return
    if action == "confirm" and draft.stage == "preview":
        # Подтверждение из прежнего предпросмотра не должно записать другой текст или тренировку.
        if value != str(draft.preview_version):
            await query.edit_message_text(
                "Этот предпросмотр устарел. Подтвердите последний предпросмотр отчёта."
            )
            return
        result = await _save_comment(context, draft)
        if draft.stage == "preview":
            today = datetime.now(_draft_timezone(context, draft)).date()
            await query.edit_message_text(
                result, reply_markup=_comment_preview_keyboard(draft, today=today)
            )
        else:
            await query.edit_message_text(result)
        return
    if action == "edit" and draft.stage in ("preview", "text") and draft.workout:
        draft.stage = "text"
        await query.edit_message_text(_comment_prompt(query, new=True))


def _draft_keyboard(
    draft: CommentDraft | FeedbackDraft, buttons: list[tuple[str, str]]
) -> InlineKeyboardMarkup:
    prefix = "comment" if isinstance(draft, CommentDraft) else "feedback"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(label, callback_data=f"{prefix}:{draft.token}:{action}")]
            for label, action in buttons + [("Отмена", "cancel")]
        ]
    )


def _workout_label(
    draft: CommentDraft | FeedbackDraft, workout: Workout, *, today: date
) -> str:
    if workout.date == today:
        label = f"Сегодня · {workout.title}"
    elif workout.date == today - timedelta(days=1):
        label = f"Вчера · {workout.title}"
    else:
        label = f"{workout.date:%d.%m} · {workout.title}"
    if isinstance(draft, CommentDraft) and workout.post_activity_comment:
        return f"{label} · есть отчёт"
    if isinstance(draft, FeedbackDraft) and _has_feedback(workout):
        return f"{label} · есть оценка"
    return label


async def _send(target, text: str, reply_markup=None, **kwargs) -> None:
    sender = getattr(target, "reply_text", None) or target.edit_message_text
    await sender(text, reply_markup=reply_markup, **kwargs)


async def _show_comment_preview(
    target, context: ContextTypes.DEFAULT_TYPE, draft: CommentDraft
) -> None:
    today = datetime.now(_draft_timezone(context, draft)).date()
    workout = draft.workout
    draft.stage = "preview"
    draft.preview_version += 1
    lines = [f"Отправить отчёт к тренировке {workout.date:%d.%m.%Y} «{workout.title}»?"]
    if draft.source:
        lines.append(f"Источник: {draft.source}.")
    if workout.post_activity_comment:
        lines.append("Существующий отчёт будет перезаписан.")
    await _send(
        target,
        "\n".join(lines) + f"\n\n{draft.text}",
        _comment_preview_keyboard(draft, today=today),
    )


def _comment_preview_keyboard(draft: CommentDraft, *, today: date) -> InlineKeyboardMarkup:
    return _draft_keyboard(
        draft,
        [
            ("Отправить", f"confirm:{draft.preview_version}"),
            ("Изменить", "edit"),
            ("Другая тренировка", f"days:{today.isoformat()}"),
        ],
    )


async def _confirm_comment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _allowed(update, context):
        return
    message = update.effective_message
    draft = context.user_data.get("comment_draft")
    if not isinstance(draft, CommentDraft) or draft.stage != "preview":
        await message.reply_text("Нет подготовленного отчёта.")
        return
    if not await _draft_is_current(update, context, draft):
        await message.reply_text(
            "Подготовленный отчёт устарел. Подготовьте отчёт заново."
        )
        return
    await message.reply_text(await _save_comment(context, draft))


async def _save_comment(context: ContextTypes.DEFAULT_TYPE, draft: CommentDraft) -> str:
    workout = draft.workout
    if workout is None or draft.candidates.get(workout.id) != workout or not draft.text:
        return "Выбранная тренировка неактуальна. Подготовьте отчёт заново."
    draft.stage = "saving"
    settings: Settings = context.application.bot_data["settings"]
    if _oauth_enabled(settings):
        access, error_text = await _oauth_draft_access(context, draft)
        if access is None:
            draft.stage = "preview"
            return error_text or "Черновик устарел. Подготовьте отчёт заново."
        if workout.user_id != access.external_id:
            draft.stage = "preview"
            return "Выбранная тренировка неактуальна. Подготовьте отчёт заново."
        client = TrainingEnduranceClient(bearer_token=access.access_token)
        try:
            await client.update_comment(workout, draft.text)
        except TrainingEnduranceError:
            draft.stage = "preview"
            return (
                "Не удалось сохранить отчёт Training Endurance. "
                "Проверьте подключение и повторите отправку или отмените."
            )
    else:
        client = context.application.bot_data["training_client"]
        try:
            await client.update_comment(workout, draft.text)
        except TrainingEnduranceError:
            draft.stage = "preview"
            return "Не удалось сохранить отчёт. Проверьте сессию и повторите отправку или отмените."
    if context.user_data.get("comment_draft") is draft:
        context.user_data.pop("comment_draft")
    await _refresh_summary(client, draft)
    return "Отчёт спортсмена сохранён."


async def _cancel_comment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _allowed(update, context):
        return
    context.user_data.pop("comment_draft", None)
    context.user_data.pop("feedback_draft", None)
    if update.effective_message:
        await update.effective_message.reply_text("Подготовленное действие отменено.")


async def _edit_comment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _allowed(update, context):
        return
    message = update.effective_message
    draft = context.user_data.get("comment_draft")
    if not isinstance(draft, CommentDraft) or draft.stage not in ("preview", "text"):
        await message.reply_text("Нет подготовленного отчёта для редактирования.")
        return
    if not await _draft_is_current(update, context, draft):
        await message.reply_text(
            "Подготовленный отчёт устарел. Подготовьте отчёт заново."
        )
        return
    draft.stage = "text"
    await message.reply_text(_comment_prompt(message, new=True))


def _comment_prompt(target, new: bool = False) -> str:
    message = getattr(target, "message", target)
    if getattr(message, "chat_id", 0) > 0 and ASR_SOCKET.is_socket():
        return "Отправьте отчёт текстом или голосовым сообщением до 60 секунд."
    return "Отправьте " + ("новый " if new else "") + "текст отчёта обычным сообщением."


async def _voice_preview(update, context, draft: CommentDraft, version: int) -> None:
    message = update.effective_message

    async def current() -> bool:
        return (
            await _draft_is_current(update, context, draft)
            and context.user_data.get("comment_draft") is draft
            and draft.stage == "text"
            and draft.preview_version == version
        )

    try:
        # asyncio.Lock обслуживает ожидающие задачи в порядке поступления.
        async with context.application.bot_data["voice_lock"]:
            if not await current():
                return
            try:
                text = await transcribe(message.voice)
            except (OSError, ValueError, TelegramError):
                text = None
        if not await current():
            return
        if not text:
            await message.reply_text("Не удалось распознать речь. Повторите запись или пришлите текст.")
            return
        draft.text = text
        await _show_comment_preview(message, context, draft)
    finally:
        draft.voice_pending = False


async def _receive_comment_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    draft = context.user_data.get("comment_draft")
    if not isinstance(draft, CommentDraft) or draft.stage != "text":
        return
    if not await _allowed(update, context):
        return
    message = update.effective_message
    if message is None:
        return
    if not await _draft_is_current(update, context, draft):
        await message.reply_text(
            "Подготовленный отчёт устарел. Подготовьте отчёт заново."
        )
        return
    if getattr(message, "voice", None):
        if not update.effective_user or message.chat_id != update.effective_user.id or not ASR_SOCKET.is_socket():
            await message.reply_text("Отправьте текст отчёта обычным сообщением.")
            return
        voice = message.voice
        duration = voice.duration
        seconds = duration.total_seconds() if isinstance(duration, timedelta) else duration
        if seconds > 60 or (voice.file_size or 0) > 2_000_000:
            await message.reply_text("Пришлите запись до 60 секунд и до 2 МБ или текст.")
            return
        if draft.voice_pending:
            await message.reply_text("Для этого отчёта уже обрабатывается запись.")
            return
        lock = context.application.bot_data.setdefault("voice_lock", asyncio.Lock())
        await message.reply_text(
            "Запись в очереди. Пришлю текст, когда он будет готов."
            if lock.locked() else "Распознаю голосовой отчёт…"
        )
        draft.voice_pending = True
        context.application.create_task(
            _voice_preview(update, context, draft, draft.preview_version)
        )
        return
    if not message.text:
        return
    draft.text = message.text
    await _show_comment_preview(message, context, draft)


async def _allowed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = getattr(update, "effective_user", None)
    message = getattr(update, "effective_message", None)
    settings: Settings = context.application.bot_data["settings"]
    if user is None or message is None:
        return False
    if _oauth_enabled(settings):
        if not _private_chat(update):
            await message.reply_text(
                "Действие доступно только в личном чате с ботом."
            )
            return False
        if _active_profile(context, user.id) is None:
            await message.reply_text("Доступ к Tendura не разрешён.")
            return False
        return True
    if user.id == settings.allowed_telegram_id:
        return True
    await message.reply_text("Доступ к Tendura не разрешён.")
    return False
