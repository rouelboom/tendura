"""Приглашения, профили и подключение Training Endurance в Telegram."""

from __future__ import annotations

import math
import re
import secrets
import time
from collections.abc import Mapping, MutableMapping
from datetime import datetime, time as dt_time, timezone as dt_timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import NetworkError, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from tendura.config import Settings
from tendura.core.notification_state import NotificationState
from tendura.core.profiles import Invitation, Profile, ProfileStore
from tendura.coros.oauth import CallbackServer
from tendura.telegram.notifications import DAILY_KIND
from tendura.training_endurance.client import (
    TrainingEnduranceClient,
    TrainingEnduranceError,
)
from tendura.training_endurance.oauth import (
    TrainingEnduranceOAuth,
    TrainingEnduranceOAuthConnectionChangedError,
    TrainingEnduranceOAuthError,
    TrainingEnduranceOAuthNotConnectedError,
    TrainingEnduranceOAuthRevokedError,
    TrainingEnduranceOAuthTemporaryError,
)

DEFAULT_TIMEZONE = "Europe/Moscow"
DEFAULT_NOTIFICATION_TIME = dt_time(7, 0)
INVITATION_TTL = 24 * 60 * 60
PROFILE_RETENTION = 30 * 24 * 60 * 60
DRAFT_KEYS = ("comment_draft", "feedback_draft")
CONFIRMATION_KEY = "account_confirmation"
CONFIRMATION_TTL = 600
MESSAGE_LIMIT = 4096
PERMISSIONS_IMAGE = Path(__file__).with_name("oauth-permissions-ru.png")
CONNECT_LABEL = "Подключить Training Endurance"
RECONNECT_LABEL = "Подключить TE повторно"
CHECK_LABEL = "Проверить подключение с TE"
PRE_CONNECT_GREETING = "Здравствуйте! Подключите Training Endurance кнопкой ниже."
MENU_GREETING = "Выберите действие кнопкой ниже."
SETTINGS_HINT = "Настройки времени и уведомлений доступны в /profile."
MENU_LAYOUT = (
    ("Сегодня", "Завтра", "Неделя"),
    ("Самочувствие и нагрузка",),
    ("Отчёт из COROS", "Написать отчёт"),
)
PARTICIPANT_MENU_LAYOUT = (
    ("Сегодня", "Завтра", "Неделя"),
    ("Самочувствие и нагрузка",),
    ("Написать отчёт",),
)
MENU_CONNECTION_LABELS = (CONNECT_LABEL, RECONNECT_LABEL, CHECK_LABEL)


def menu_keyboard(*, owner: bool, connected: bool) -> ReplyKeyboardMarkup:
    if connected:
        rows = [
            list(row) for row in (MENU_LAYOUT if owner else PARTICIPANT_MENU_LAYOUT)
        ]
        rows.append([RECONNECT_LABEL, CHECK_LABEL])
    else:
        rows = [[CONNECT_LABEL]]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


def connection_connected(status) -> bool:
    return status is not None and (
        status.state == "connected"
        or getattr(status, "connection_version", None) is not None
    )


def _connection_menu_keyboard(
    context: ContextTypes.DEFAULT_TYPE, profile: Profile, *, connected: bool
) -> ReplyKeyboardMarkup:
    settings: Settings = context.application.bot_data["settings"]
    return menu_keyboard(
        owner=profile.telegram_id == settings.allowed_telegram_id,
        connected=connected,
    )

ACCOUNT_COMMANDS = (
    BotCommand("profile", "Профиль и настройки"),
    BotCommand("connect", "Подключить Training Endurance"),
    BotCommand("check", "Проверить подключение"),
    BotCommand("time", "Время уведомлений ЧЧ:ММ"),
    BotCommand("timezone", "Часовой пояс IANA"),
    BotCommand("notifications_on", "Включить уведомления"),
    BotCommand("notifications_off", "Отключить уведомления"),
    BotCommand("disconnect", "Отключить Training Endurance"),
    BotCommand("delete", "Удалить профиль"),
    BotCommand("invite", "Создать приглашение"),
    BotCommand("invite_shared", "Создать общую ссылку-приглашение"),
    BotCommand("invite_permanent", "Создать бессрочную общую ссылку"),
    BotCommand("revoke", "Отозвать приглашение"),
    BotCommand("status", "Статусы приглашений и профилей"),
    BotCommand("block", "Заблокировать профиль"),
    BotCommand("unblock", "Разблокировать профиль"),
)
PARTICIPANT_ACCOUNT_COMMANDS = tuple(
    command
    for command in ACCOUNT_COMMANDS
    if command.command
    not in (
        "invite", "invite_shared", "invite_permanent", "revoke", "status", "block", "unblock"
    )
)


def setup_accounts(
    application: Application, *, menu_handler=None
) -> None:
    settings: Settings = application.bot_data["settings"]
    te = settings.te_oauth
    if te is None:
        return
    store = ProfileStore(
        settings.state_db, key=te.key, key_version=te.key_version
    )
    _ensure_owner_profile(store, settings)
    store.purge_deleted_profiles(time.time() - PROFILE_RETENTION)
    oauth = TrainingEnduranceOAuth(
        store,
        client_id=te.client_id,
        redirect_uri=te.redirect_uri,
        owner_telegram_id=settings.allowed_telegram_id,
        owner_external_id=settings.training_endurance_user_id,
    )
    application.bot_data["profile_store"] = store
    application.bot_data["te_oauth"] = oauth
    application.bot_data["te_callback"] = CallbackServer(
        oauth, te.callback_port
    )

    async def start_handler(
        update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await start_command(update, context, menu_handler=menu_handler)

    application.add_handler(CommandHandler("start", start_handler))
    application.add_handler(CommandHandler("profile", profile_command))
    application.add_handler(CommandHandler("connect", connect_command))
    application.add_handler(CommandHandler("check", check_command))
    application.add_handler(CommandHandler("time", time_command))
    application.add_handler(CommandHandler("timezone", timezone_command))
    application.add_handler(
        CommandHandler("notifications_on", notifications_on_command)
    )
    application.add_handler(
        CommandHandler("notifications_off", notifications_off_command)
    )
    application.add_handler(CommandHandler("disconnect", disconnect_command))
    application.add_handler(CommandHandler("delete", delete_command))
    application.add_handler(CommandHandler("invite", invite_command))
    application.add_handler(
        CommandHandler("invite_shared", invite_shared_command)
    )
    application.add_handler(
        CommandHandler("invite_permanent", invite_permanent_command)
    )
    application.add_handler(CommandHandler("revoke", revoke_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("block", block_command))
    application.add_handler(CommandHandler("unblock", unblock_command))
    application.add_handler(
        CallbackQueryHandler(_account_callback, pattern=r"^ac:")
    )
    application.job_queue.run_daily(
        _cleanup_job,
        time=dt_time(3, 0, tzinfo=dt_timezone.utc),
        name="account-cleanup",
    )


def _ensure_owner_profile(store: ProfileStore, settings: Settings) -> None:
    owner_id = settings.allowed_telegram_id
    if owner_id is None:
        return
    profile, first_transition = store.ensure_owner_profile(
        owner_id,
        timezone=str(settings.timezone),
        notification_time=settings.notification_time,
        notifications_enabled=True,
    )
    if not first_transition:
        return
    if profile is not None and profile.status == "active":
        state = NotificationState(settings.state_db)
        day = datetime.now(settings.timezone).date()
        if state.was_sent(day):
            state.mark_delivered(profile.id, DAILY_KIND, day)
    store.finish_owner_migration(owner_id)


async def _cleanup_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    store: ProfileStore = context.application.bot_data["profile_store"]
    store.purge_deleted_profiles(time.time() - PROFILE_RETENTION)


def _private_parts(update: Update):
    user = update.effective_user
    chat = update.effective_chat
    if user is None or chat is None:
        return None
    if getattr(chat, "type", None) != "private" or user.id != chat.id:
        return None
    return user, chat


async def _reply(update: Update, text: str, reply_markup=None) -> None:
    query = update.callback_query
    if query is not None:
        message = getattr(query, "message", None) or update.effective_message
        if message is not None and (
            getattr(message, "photo", None)
            or isinstance(reply_markup, ReplyKeyboardMarkup)
        ):
            await message.reply_text(
                text,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return
        try:
            await query.edit_message_text(
                text,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return
        except TelegramError:
            if message is not None:
                await message.reply_text(
                    text,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
            return
    message = update.effective_message
    if message is not None:
        await message.reply_text(
            text,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )


async def _require_active(update: Update, context: ContextTypes.DEFAULT_TYPE):
    private = _private_parts(update)
    if private is None:
        await _reply(update, "Действие доступно только в личном чате с ботом.")
        return None
    user, chat = private
    store: ProfileStore = context.application.bot_data["profile_store"]
    profile = store.get_profile_by_telegram_id(user.id)
    if profile is None:
        await _reply(
            update, "Профиль не найден. Откройте приглашение от администратора."
        )
        return None
    if profile.status == "blocked":
        await _reply(
            update, "Профиль заблокирован. Обратитесь к администратору."
        )
        return None
    if profile.status == "deleted":
        await _reply(update, "Профиль удалён. Обратитесь к администратору.")
        return None
    if profile.status != "active":
        await _reply(update, "Профиль недоступен.")
        return None
    return profile, store, user, chat


async def _require_owner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    private = _private_parts(update)
    if private is None:
        await _reply(update, "Команда доступна только в личном чате с ботом.")
        return None
    user, _ = private
    settings: Settings = context.application.bot_data["settings"]
    if user.id != settings.allowed_telegram_id:
        await _reply(update, "Команда доступна только владельцу.")
        return None
    store: ProfileStore = context.application.bot_data["profile_store"]
    return user, store


async def _reply_connection_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE, profile: Profile
) -> None:
    oauth = context.application.bot_data.get("te_oauth")
    connected = bool(
        oauth is not None and connection_connected(await oauth.status(profile.id))
    )
    await _reply(
        update,
        MENU_GREETING if connected else PRE_CONNECT_GREETING,
        _connection_menu_keyboard(context, profile, connected=connected),
    )


async def _show_start_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    profile: Profile,
    menu_handler,
) -> None:
    if menu_handler is not None:
        await menu_handler(update, context)
        return
    await _reply_connection_menu(update, context, profile)


async def start_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    menu_handler=None,
) -> None:
    private = _private_parts(update)
    if private is None:
        await _reply(update, "Откройте личный чат с ботом.")
        return
    user, chat = private
    settings: Settings = context.application.bot_data["settings"]
    args = context.args or []
    if args:
        if user.id == settings.allowed_telegram_id:
            await _reply(update, "Владельцу приглашение не требуется.")
            return
        if len(args) != 1 or not args[0] or args[0].strip() != args[0]:
            await _reply(update, "Приглашение недействительно.")
            return
        store: ProfileStore = context.application.bot_data["profile_store"]
        claim = store.claim_invitation(
            args[0],
            telegram_id=user.id,
            now=time.time(),
            timezone=DEFAULT_TIMEZONE,
            notification_time=DEFAULT_NOTIFICATION_TIME,
            notifications_enabled=True,
        )
        refusal_messages = {
            "blocked": "Профиль заблокирован. Обратитесь к администратору.",
            "deleted": (
                "Профиль удалён. Обратитесь к администратору за новым приглашением."
            ),
            "revoked": "Приглашение отозвано.",
            "expired": "Срок приглашения истёк.",
            "claimed": "Приглашение уже использовано.",
            "invalid": "Приглашение недействительно.",
        }
        refusal = refusal_messages.get(claim.outcome)
        if refusal is not None:
            await _reply(update, refusal)
        elif claim.profile is not None and claim.profile.status == "active":
            await _show_start_menu(update, context, claim.profile, menu_handler)
        return
    if user.id == settings.allowed_telegram_id:
        oauth = context.application.bot_data.get("te_oauth")
        if oauth is not None:
            store: ProfileStore = context.application.bot_data["profile_store"]
            profile = store.get_profile_by_telegram_id(user.id)
            if profile is not None:
                if profile.status == "active":
                    await _show_start_menu(update, context, profile, menu_handler)
                    return
                if profile.status == "blocked":
                    await _reply(
                        update, "Профиль заблокирован. Обратитесь к администратору."
                    )
                    return
                if profile.status == "deleted":
                    await _reply(update, "Профиль удалён. Обратитесь к администратору.")
                    return
        if menu_handler is not None:
            await menu_handler(update, context)
        else:
            await _reply(
                update,
                "Вы владелец Tendura. /invite — одноразовое приглашение, "
                "/invite_shared — общая ссылка на 24 часа, "
                "/invite_permanent — бессрочная общая ссылка, /status — статусы.",
            )
        return
    store: ProfileStore = context.application.bot_data["profile_store"]
    profile = store.get_profile_by_telegram_id(user.id)
    if profile is None:
        await _reply(
            update,
            "Доступ к Tendura только по приглашению. Откройте ссылку от администратора.",
        )
        return
    if profile.status == "active":
        await _show_start_menu(update, context, profile, menu_handler)
    elif profile.status == "blocked":
        await _reply(
            update, "Профиль заблокирован. Обратитесь к администратору."
        )
    elif profile.status == "deleted":
        await _reply(update, "Профиль удалён. Обратитесь к администратору.")
    else:
        await _reply(update, "Профиль недоступен.")


async def profile_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    active = await _require_active(update, context)
    if active is None:
        return
    profile, _, _, _ = active
    await _show_profile(update, context, profile)


async def _show_profile(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    profile: Profile | None = None,
) -> None:
    if profile is None:
        active = await _require_active(update, context)
        if active is None:
            return
        profile, _, _, _ = active
    oauth = context.application.bot_data.get("te_oauth")
    status = await oauth.status(profile.id) if oauth is not None else None
    await _reply(
        update, _profile_text(profile, status), _profile_keyboard(profile, status)
    )


def _profile_text(profile: Profile, status) -> str:
    enabled = "включены" if profile.notifications_enabled else "отключены"
    return (
        "Профиль Tendura\n"
        f"Статус: {_profile_status_label(profile.status)}\n"
        f"Часовой пояс: {profile.timezone}\n"
        f"Время уведомлений: {profile.notification_time:%H:%M}\n"
        f"Уведомления: {enabled}\n"
        f"Training Endurance: {_connection_status_text(status)}\n\n"
        "При подключении выберите «Профиль и настройки» — «Только чтение», "
        "«Тренировки и обсуждения» — «Чтение и запись».\n"
        "Переподключение заменяет текущее подключение. Если выбраны другие права, "
        "отключите Training Endurance и создайте подключение заново: повторный "
        "вход не открывает выбор прав."
    )


def _profile_keyboard(profile: Profile, status) -> InlineKeyboardMarkup:
    connected = status is not None and (
        status.state == "connected"
        or getattr(status, "connection_version", None) is not None
    )
    connect_label = (
        "Переподключить Training Endurance"
        if connected
        else "Подключить Training Endurance"
    )
    notify_label = (
        "Выключить уведомления"
        if profile.notifications_enabled
        else "Включить уведомления"
    )
    notify_action = "off" if profile.notifications_enabled else "on"
    rows = [
        [InlineKeyboardButton(connect_label, callback_data="ac:connect")],
        [InlineKeyboardButton("Проверить подключение", callback_data="ac:check")],
        [
            InlineKeyboardButton("Изменить время", callback_data="ac:time_hint"),
            InlineKeyboardButton("Изменить пояс", callback_data="ac:zone_hint"),
        ],
        [InlineKeyboardButton(notify_label, callback_data=f"ac:notify:{notify_action}")],
    ]
    if connected:
        rows.append(
            [
                InlineKeyboardButton(
                    "Отключить Training Endurance",
                    callback_data="ac:disconnect_request",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton("Удалить профиль", callback_data="ac:delete_request")]
    )
    return InlineKeyboardMarkup(rows)


def _connection_status_text(status) -> str:
    if status is None:
        return "не подключён"
    messages = {
        "connected": "подключён",
        "awaiting_confirmation": "ожидает подтверждения",
        "pending": "вход не завершён",
        "denied": "доступ не предоставлен",
        "expired": "срок входа истёк",
        "cancelled": "вход отменён",
        "revoked": "доступ отозван, требуется повторное подключение",
        "none": "не подключён",
    }
    if status.state == "failed":
        detail = status.error or "попробуйте снова"
        return f"ошибка входа: {detail}"
    return messages.get(status.state, "неизвестно")


def _profile_status_label(status: str) -> str:
    return {
        "active": "активен",
        "blocked": "заблокирован",
        "deleted": "удалён",
    }.get(status, status)


async def connect_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    active = await _require_active(update, context)
    if active is None:
        return
    profile, _, _, chat = active
    await _connect_active(update, context, profile, chat)


async def _connect_active(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    profile: Profile,
    chat,
) -> None:
    oauth = context.application.bot_data.get("te_oauth")
    if oauth is None:
        await _reply(update, "Подключение Training Endurance не настроено.")
        return
    _clear_confirmation(context)
    try:
        link = await oauth.start(profile.id, chat.id)
    except TrainingEnduranceOAuthError:
        await _reply(
            update,
            "Не удалось начать подключение Training Endurance. Попробуйте позже.",
        )
        return
    caption = (
        "Нажмите «Открыть Training Endurance». Выберите права как на фото и "
        "нажмите «Разрешить». Вернитесь в чат и нажмите «Проверить подключение»."
    )
    fallback_text = (
        "Нажмите «Открыть Training Endurance» и выберите права как на фото:\n"
        "• «Профиль и настройки» — «Только чтение».\n"
        "• «Тренировки и обсуждения» — «Чтение и запись».\n"
        "Нажмите «Разрешить», вернитесь в чат и нажмите «Проверить подключение»."
    )
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Открыть Training Endurance", url=link)],
            [
                InlineKeyboardButton(
                    "Проверить подключение", callback_data="ac:check"
                )
            ],
        ]
    )
    message = update.effective_message
    try:
        try:
            await message.reply_photo(
                photo=PERMISSIONS_IMAGE.read_bytes(),
                caption=caption,
                reply_markup=keyboard,
            )
        except (OSError, TelegramError):
            await _reply(update, fallback_text, keyboard)
    except TelegramError:
        await oauth.cancel(profile.id)


async def check_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    active = await _require_active(update, context)
    if active is None:
        return
    profile, _, _, chat = active
    await _check_active(update, context, profile, chat, existing=True)


async def _check_active(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    profile: Profile,
    chat,
    *,
    existing: bool = False,
) -> None:
    oauth = context.application.bot_data.get("te_oauth")
    if oauth is None:
        await _reply(update, "Подключение Training Endurance не настроено.")
        return
    if existing:
        status = await oauth.status(profile.id)
        if status.connection_version is None:
            token = await oauth.pending_confirmation(profile.id, chat.id)
            if token is not None:
                await _confirm_active(update, context, profile, chat, token)
                return
            await _reply(update, _oauth_status_message(status))
            return
    else:
        token = await oauth.pending_confirmation(profile.id, chat.id)
        if token is not None:
            await _confirm_active(update, context, profile, chat, token)
            return
        status = await oauth.status(profile.id)
        if status.state != "connected":
            await _reply(update, _oauth_status_message(status))
            return
    try:
        access = await oauth.access(profile.id)
    except TrainingEnduranceOAuthError as error:
        await _reply(update, _check_error_message(error))
        return
    client = TrainingEnduranceClient(bearer_token=access.access_token)
    try:
        external_id = await client.current_user_id()
    except TrainingEnduranceError:
        await _reply(
            update,
            "Не удалось проверить подключение Training Endurance. Повторите позже.",
        )
        return
    if external_id != access.external_id:
        await _reply(
            update,
            "Профиль Training Endurance не совпадает с подключением. "
            "Подключите аккаунт заново.",
        )
        return
    await _reply(
        update,
        "Training Endurance подключён.",
        _connection_menu_keyboard(context, profile, connected=True),
    )


def _check_error_message(error: TrainingEnduranceOAuthError) -> str:
    if isinstance(error, TrainingEnduranceOAuthNotConnectedError):
        return "Training Endurance не подключён. Подключите его командой /connect."
    if isinstance(error, TrainingEnduranceOAuthConnectionChangedError):
        return "Подключение Training Endurance изменилось. Начните проверку заново."
    if isinstance(error, TrainingEnduranceOAuthRevokedError):
        return (
            "Доступ Training Endurance отозван. "
            "Подключите аккаунт заново командой /connect."
        )
    if isinstance(error, TrainingEnduranceOAuthTemporaryError):
        return "Training Endurance временно недоступен. Повторите проверку позже."
    return "Не удалось проверить подключение Training Endurance. Попробуйте позже."


def _oauth_status_message(status) -> str:
    messages = {
        "pending": "Вход ещё не завершён. Откройте ссылку и завершите вход.",
        "connected": "Training Endurance подключён.",
        "denied": "Доступ Training Endurance не предоставлен. Начните подключение заново.",
        "expired": "Срок входа истёк. Начните подключение заново.",
        "cancelled": "Подключение отменено. Начните подключение заново.",
        "revoked": "Доступ Training Endurance отозван. Подключите его заново.",
        "awaiting_confirmation": "Подключение ожидает подтверждения.",
    }
    if status.state == "failed":
        detail = status.error or "повторите попытку."
        return f"Не удалось подключить Training Endurance: {detail}"
    return messages.get(
        status.state,
        "Подключение Training Endurance не начато. Нажмите «Подключить Training Endurance».",
    )


async def _confirm_active(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    profile: Profile,
    chat,
    token: str,
) -> None:
    oauth = context.application.bot_data.get("te_oauth")
    if oauth is None:
        await _reply(update, "Подключение Training Endurance не настроено.")
        return
    if await oauth.confirm(profile.id, chat.id, token):
        _clear_confirmation(context)
        _clear_drafts(context, profile.telegram_id, clear_current=True)
        await _reply(
            update,
            "✅ Training Endurance успешно подключён!\n" + SETTINGS_HINT,
            _connection_menu_keyboard(context, profile, connected=True),
        )
    else:
        await _reply(
            update,
            "Подтверждение недействительно или устарело. Начните подключение заново.",
        )


async def time_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    active = await _require_active(update, context)
    if active is None:
        return
    profile, store, _, _ = active
    args = context.args or []
    raw = args[0] if len(args) == 1 else ""
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", raw):
        await _reply(
            update, "Укажите время в формате ЧЧ:ММ, например: /time 07:30"
        )
        return
    hour, minute = (int(part) for part in raw.split(":"))
    store.update_profile_settings(
        profile.id,
        timezone=profile.timezone,
        notification_time=dt_time(hour, minute),
        notifications_enabled=profile.notifications_enabled,
    )
    await _reply(update, f"Время уведомлений: {raw}.")


async def timezone_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    active = await _require_active(update, context)
    if active is None:
        return
    profile, store, _, _ = active
    args = context.args or []
    raw = args[0] if len(args) == 1 else ""
    try:
        if not raw or raw.strip() != raw or any(char.isspace() for char in raw):
            raise ValueError
        ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError):
        await _reply(
            update,
            "Неизвестный часовой пояс. Укажите IANA, например: /timezone Europe/Moscow",
        )
        return
    store.update_profile_settings(
        profile.id,
        timezone=raw,
        notification_time=profile.notification_time,
        notifications_enabled=profile.notifications_enabled,
    )
    await _reply(update, f"Часовой пояс: {raw}.")


async def notifications_on_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await _set_notifications_command(update, context, True)


async def notifications_off_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await _set_notifications_command(update, context, False)


async def _set_notifications_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    enabled: bool,
) -> None:
    active = await _require_active(update, context)
    if active is None:
        return
    profile, store, _, _ = active
    await _set_notifications(update, store, profile, enabled)


async def _set_notifications(
    update: Update,
    store: ProfileStore,
    profile: Profile,
    enabled: bool,
) -> None:
    if profile.notifications_enabled == enabled:
        await _reply(
            update,
            "Уведомления уже включены." if enabled else "Уведомления уже отключены.",
        )
        return
    store.update_profile_settings(
        profile.id,
        timezone=profile.timezone,
        notification_time=profile.notification_time,
        notifications_enabled=enabled,
    )
    await _reply(
        update, "Уведомления включены." if enabled else "Уведомления отключены."
    )


async def disconnect_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    active = await _require_active(update, context)
    if active is None:
        return
    profile, _, _, _ = active
    await _confirm_keyboard(
        update,
        context,
        profile,
        action="disconnect",
        text="Отключить Training Endurance? Сохранённые токены и черновики будут удалены.",
        label="Отключить",
    )


async def delete_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    active = await _require_active(update, context)
    if active is None:
        return
    profile, _, _, _ = active
    await _confirm_keyboard(
        update,
        context,
        profile,
        action="delete",
        text="Удалить профиль Tendura? Токены и черновики будут удалены сразу, "
        "остальные данные — через 30 дней.",
        label="Удалить",
    )


async def _connection_version(
    context: ContextTypes.DEFAULT_TYPE, profile_id: int
) -> int | None:
    oauth = context.application.bot_data.get("te_oauth")
    if oauth is None:
        return None
    status = await oauth.status(profile_id)
    return status.connection_version


def _create_confirmation(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    action: str,
    profile_id: int,
    connection_version: int | None,
) -> str:
    marker = secrets.token_urlsafe(16)
    context.user_data[CONFIRMATION_KEY] = {
        "marker": marker,
        "action": action,
        "profile_id": profile_id,
        "connection_version": connection_version,
        "expires_at": time.time() + CONFIRMATION_TTL,
    }
    return marker


def _consume_confirmation(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    action: str,
    profile_id: int,
    marker: str,
    connection_version: int | None,
    now: float,
) -> bool:
    data = context.user_data
    if not isinstance(data, MutableMapping):
        return False
    pending = data.get(CONFIRMATION_KEY)
    if not isinstance(pending, Mapping):
        return False
    stored_marker = pending.get("marker")
    if (
        not isinstance(stored_marker, str)
        or not isinstance(marker, str)
        or not stored_marker.isascii()
        or not marker.isascii()
        or not secrets.compare_digest(stored_marker, marker)
    ):
        return False
    data.pop(CONFIRMATION_KEY, None)
    expires_at = pending.get("expires_at")
    return (
        pending.get("action") == action
        and pending.get("profile_id") == profile_id
        and pending.get("connection_version") == connection_version
        and isinstance(expires_at, (int, float))
        and now < expires_at
    )


def _clear_confirmation(
    context: ContextTypes.DEFAULT_TYPE, telegram_id: int | None = None
) -> None:
    if telegram_id is None:
        _pop_keys(context.user_data, (CONFIRMATION_KEY,))
        return
    user_data = getattr(context.application, "user_data", None)
    if isinstance(user_data, Mapping):
        _pop_keys(user_data.get(telegram_id), (CONFIRMATION_KEY,))


async def _confirm_keyboard(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    profile: Profile,
    *,
    action: str,
    text: str,
    label: str,
) -> None:
    version = await _connection_version(context, profile.id)
    marker = _create_confirmation(
        context,
        action=action,
        profile_id=profile.id,
        connection_version=version,
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    label, callback_data=f"ac:{action}_yes:{marker}"
                ),
                InlineKeyboardButton(
                    "Отмена", callback_data=f"ac:{action}_no:{marker}"
                ),
            ]
        ]
    )
    await _reply(update, text, keyboard)


async def _disconnect_active(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    profile: Profile,
) -> None:
    oauth = context.application.bot_data.get("te_oauth")
    if oauth is not None:
        await oauth.disconnect(profile.id)
    _clear_confirmation(context)
    _clear_drafts(context, profile.telegram_id, clear_current=True)
    await _reply(
        update,
        "Training Endurance отключён. Сохранённые токены удалены.",
        _connection_menu_keyboard(context, profile, connected=False),
    )


async def _delete_active(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    profile: Profile,
) -> None:
    oauth = context.application.bot_data.get("te_oauth")
    if oauth is not None:
        await oauth.disconnect(profile.id)
    store: ProfileStore = context.application.bot_data["profile_store"]
    store.delete_profile_data(profile.id, deleted_at=time.time())
    _clear_confirmation(context)
    _clear_drafts(context, profile.telegram_id, clear_current=True)
    await _reply(
        update,
        "Профиль удалён. Секреты и черновики удалены; остальные данные будут "
        "удалены через 30 дней.",
    )


def _pop_keys(data, keys: tuple[str, ...]) -> None:
    if isinstance(data, MutableMapping):
        for key in keys:
            data.pop(key, None)


def _clear_drafts(
    context: ContextTypes.DEFAULT_TYPE,
    telegram_id: int,
    *,
    clear_current: bool,
) -> None:
    if clear_current:
        _pop_keys(context.user_data, DRAFT_KEYS)
    user_data = getattr(context.application, "user_data", None)
    if isinstance(user_data, Mapping):
        _pop_keys(user_data.get(telegram_id), DRAFT_KEYS)


async def _account_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None:
        return
    try:
        await query.answer()
    except NetworkError:
        pass
    data = query.data or ""
    if not data.startswith("ac:"):
        return
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "confirm":
        active = await _require_active(update, context)
        if active is None:
            return
        profile, _, _, chat = active
        token = parts[2] if len(parts) == 3 else ""
        await _confirm_active(update, context, profile, chat, token)
        return
    active = await _require_active(update, context)
    if active is None:
        return
    profile, store, _, chat = active
    if action == "profile":
        await _show_profile(update, context, profile)
    elif action == "connect":
        await _connect_active(update, context, profile, chat)
    elif action == "check":
        await _check_active(update, context, profile, chat)
    elif action == "time_hint":
        await _reply(
            update, "Отправьте время командой: /time ЧЧ:ММ, например /time 07:30."
        )
    elif action == "zone_hint":
        await _reply(
            update,
            "Отправьте пояс командой: /timezone Europe/Moscow (любой пояс IANA).",
        )
    elif action == "notify" and len(parts) == 3 and parts[2] in ("on", "off"):
        await _set_notifications(update, store, profile, parts[2] == "on")
    elif action == "disconnect_request":
        await disconnect_command(update, context)
    elif action == "delete_request":
        await delete_command(update, context)
    elif action in (
        "disconnect_yes",
        "disconnect_no",
        "delete_yes",
        "delete_no",
    ):
        marker = parts[2] if len(parts) == 3 else ""
        confirm_action = (
            "disconnect" if action.startswith("disconnect_") else "delete"
        )
        version = await _connection_version(context, profile.id)
        if not _consume_confirmation(
            context,
            action=confirm_action,
            profile_id=profile.id,
            marker=marker,
            connection_version=version,
            now=time.time(),
        ):
            await _reply(update, "Подтверждение недействительно или устарело.")
            return
        if action == "disconnect_yes":
            await _disconnect_active(update, context, profile)
        elif action == "disconnect_no":
            await _reply(update, "Отключение отменено.")
        elif action == "delete_yes":
            await _delete_active(update, context, profile)
        else:
            await _reply(update, "Удаление профиля отменено.")


async def _bot_username(context: ContextTypes.DEFAULT_TYPE) -> str | None:
    username = getattr(context.bot, "username", None)
    if username:
        return username
    try:
        me = await context.bot.get_me()
    except TelegramError:
        return None
    return getattr(me, "username", None)


async def _create_invitation(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    kind: str,
    permanent: bool = False,
) -> None:
    owner = await _require_owner(update, context)
    if owner is None:
        return
    _, store = owner
    username = await _bot_username(context)
    if not username:
        await _reply(update, "Не удалось определить имя бота.")
        return
    token = secrets.token_urlsafe(32)
    now = time.time()
    invitation = store.create_invitation(
        token,
        created_at=now,
        expires_at=math.inf if permanent else now + INVITATION_TTL,
        kind=kind,
    )
    duration = "бессрочно" if permanent else "на 24 часа"
    link = f"https://t.me/{username}?start={token}"
    label = (
        "Общая ссылка для нескольких участников:"
        if kind == "shared"
        else "Одноразовая ссылка:"
    )
    await _reply(
        update,
        f"Приглашение №{invitation.id} создано {duration}.\n"
        f"{label}\n{link}\n"
        f"Отозвать: /revoke {invitation.id}",
    )


async def invite_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await _create_invitation(update, context, kind="single")


async def invite_shared_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await _create_invitation(update, context, kind="shared")


async def invite_permanent_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await _create_invitation(update, context, kind="shared", permanent=True)


async def revoke_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    owner = await _require_owner(update, context)
    if owner is None:
        return
    _, store = owner
    args = context.args or []
    if len(args) != 1 or not args[0].isdigit() or int(args[0]) < 1:
        await _reply(update, "Укажите числовой ID приглашения: /revoke 1")
        return
    invitation_id = int(args[0])
    if store.revoke_invitation(invitation_id, now=time.time()):
        await _reply(update, f"Приглашение №{invitation_id} отозвано.")
    else:
        await _reply(
            update, f"Активное приглашение №{invitation_id} не найдено."
        )


def _invitation_status(invitation: Invitation, now: float) -> str:
    if invitation.revoked_at is not None:
        return "отозвано"
    if invitation.kind == "single" and invitation.claimed_by is not None:
        return "использовано"
    if now >= invitation.expires_at:
        return "истекло"
    return "активно"


async def status_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    owner = await _require_owner(update, context)
    if owner is None:
        return
    _, store = owner
    settings: Settings = context.application.bot_data["settings"]
    now = time.time()
    lines = []
    invitations = store.list_invitations()
    if invitations:
        lines.append("Приглашения:")
        for invitation in invitations:
            expires = "бессрочно"
            if invitation.expires_at != math.inf:
                expires = datetime.fromtimestamp(
                    invitation.expires_at, settings.timezone
                ).strftime("до %d.%m.%Y %H:%M")
            status = _invitation_status(invitation, now)
            if invitation.kind == "shared":
                status = f"{status}, участников: {invitation.claimed_count}"
            lines.append(f"№{invitation.id} — {status}, {expires}")
    else:
        lines.append("Приглашений нет.")
    profiles = store.list_profiles()
    if profiles:
        lines.append("")
        lines.append("Профили:")
        for profile in profiles:
            enabled = "вкл" if profile.notifications_enabled else "выкл"
            lines.append(
                f"ID {profile.id}, Telegram {profile.telegram_id} — "
                f"{_profile_status_label(profile.status)}, {profile.timezone}, "
                f"{profile.notification_time:%H:%M}, уведомления {enabled}"
            )
    else:
        lines.append("")
        lines.append("Профилей нет.")
    for chunk in _split_lines(lines):
        await _reply(update, chunk)


def _split_lines(lines: list[str], limit: int = MESSAGE_LIMIT) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    length = 0
    for line in lines:
        if current and length + 1 + len(line) > limit:
            chunks.append("\n".join(current))
            current = []
            length = 0
        if current:
            length += 1
        current.append(line)
        length += len(line)
    if current:
        chunks.append("\n".join(current))
    return chunks


async def block_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    owner = await _require_owner(update, context)
    if owner is None:
        return
    user, store = owner
    settings: Settings = context.application.bot_data["settings"]
    args = context.args or []
    if len(args) != 1 or not args[0].isdigit() or int(args[0]) < 1:
        await _reply(update, "Укажите Telegram ID: /block 123456789")
        return
    telegram_id = int(args[0])
    if telegram_id == settings.allowed_telegram_id:
        await _reply(update, "Нельзя заблокировать владельца.")
        return
    profile = store.get_profile_by_telegram_id(telegram_id)
    if profile is None:
        await _reply(update, "Профиль не найден.")
        return
    if profile.status == "deleted":
        await _reply(update, "Профиль удалён.")
        return
    store.set_profile_status(profile.id, "blocked")
    oauth = context.application.bot_data.get("te_oauth")
    if oauth is not None:
        await oauth.cancel(profile.id)
    _clear_confirmation(context, telegram_id)
    _clear_drafts(context, telegram_id, clear_current=False)
    await _reply(
        update, f"Профиль Telegram ID {telegram_id} заблокирован."
    )


async def unblock_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    owner = await _require_owner(update, context)
    if owner is None:
        return
    _, store = owner
    args = context.args or []
    if len(args) != 1 or not args[0].isdigit() or int(args[0]) < 1:
        await _reply(update, "Укажите Telegram ID: /unblock 123456789")
        return
    telegram_id = int(args[0])
    profile = store.get_profile_by_telegram_id(telegram_id)
    if profile is None:
        await _reply(update, "Профиль не найден.")
        return
    if profile.status == "deleted":
        await _reply(update, "Профиль удалён.")
        return
    if profile.status == "active":
        await _reply(update, "Профиль уже активен.")
        return
    store.set_profile_status(profile.id, "active")
    await _reply(update, f"Профиль Telegram ID {telegram_id} разблокирован.")
