from __future__ import annotations

import asyncio
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tendura.coros.client import CorosActivity
from tendura.core.models import CalendarActivity, Workout
from tendura.telegram.notifications import _daily_summary
from tendura.telegram.bot import (
    _cancel_comment,
    _comment_callback,
    _comment_coros,
    _confirm_comment,
    _edit_comment,
    _prepare_comment,
    _receive_comment_text,
    _reminder_callback,
    _summary_callback,
    _feedback_callback,
)
from tendura.training_endurance.client import TrainingEnduranceError


def make_workout(
    workout_id: str,
    day: date,
    title: str,
    *,
    comment: str | None = None,
    sort: int = 1,
) -> Workout:
    return Workout(
        workout_id,
        day,
        "user-1",
        title,
        "RUNNING",
        None,
        None,
        None,
        None,
        None,
        None,
        comment,
        sort,
    )


def buttons(markup) -> dict[str, str]:
    return {
        button.text: button.callback_data
        for row in markup.inline_keyboard
        for button in row
    }


class CommentFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.today = date(2026, 7, 21)
        self.morning = make_workout("workout-1", self.today, "Утренний кросс", sort=1)
        self.evening = make_workout("workout-2", self.today, "Вечерняя сила", sort=2)
        self.message = SimpleNamespace(text=None, reply_text=AsyncMock())
        self.settings = SimpleNamespace(
            allowed_telegram_id=1,
            training_endurance_user_id="user-1",
            timezone=timezone.utc,
        )
        self.training = AsyncMock()
        self.training.workouts.return_value = [self.morning, self.evening]
        self.coros = AsyncMock()
        self.context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={
                    "settings": self.settings,
                    "training_client": self.training,
                    "coros_client": self.coros,
                }
            ),
            user_data={},
            args=[],
        )
        self.now = datetime(2026, 7, 21, 9, tzinfo=timezone.utc)
        patcher = patch("tendura.telegram.bot.datetime")
        datetime_mock = patcher.start()
        datetime_mock.now.side_effect = lambda tz: self.now.astimezone(tz)
        self.addCleanup(patcher.stop)

    def update(self, query=None) -> SimpleNamespace:
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_message=self.message,
            callback_query=query,
        )

    def last_reply(self) -> tuple[str, object]:
        call = self.message.reply_text.await_args
        return call.args[0], call.kwargs.get("reply_markup")

    async def press(self, data: str) -> SimpleNamespace:
        query = SimpleNamespace(
            data=data, answer=AsyncMock(), edit_message_text=AsyncMock()
        )
        await _comment_callback(self.update(query), self.context)
        return query

    async def command(self, handler, *args: str) -> None:
        self.context.args = list(args)
        await handler(self.update(), self.context)

    async def start_voice(self):
        await self.command(_prepare_comment)
        await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])
        self.message.chat_id = 1
        self.message.voice = SimpleNamespace(duration=10, file_size=50000)
        self.context.application.create_task = asyncio.create_task
        with patch("tendura.telegram.bot.ASR_SOCKET"):
            await _receive_comment_text(self.update(), self.context)
        await asyncio.sleep(0)

    async def test_summary_links_only_missing_responses_in_previous_week(self) -> None:
        yesterday = self.today - timedelta(days=1)
        first = replace(self.morning, date=yesterday, title="<Бег>", feeling_score=55)
        last = replace(self.evening, date=self.today - timedelta(days=7), post_activity_comment="ок")
        done = replace(first, title="Готово", post_activity_comment="ок")
        entries = [
            self.morning, first, last, done,
            replace(first, date=self.today - timedelta(days=8), title="Старая"),
            CalendarActivity("rest", yesterday, "user-1", "Отдых", "REST"),
        ]
        summary = _daily_summary(entries, self.today)
        self.assertIn("20.07 · &lt;Бег&gt; — отчёт", summary["text"])
        self.assertIn("14.07 · Вечерняя сила — самочувствие", summary["text"])
        for title in ("Отдых", "Готово", "Старая"):
            self.assertNotIn(title, summary["text"])
        self.assertEqual(_daily_summary([self.morning, done], self.today),
                         _daily_summary([self.morning], self.today))
        self.assertEqual(list(buttons(summary["reply_markup"])), [
            "📝 Отчёт · 20.07 <Бег>", "💪 Самочувствие · 14.07 Вечерняя сила",
        ])

    async def test_old_summary_buttons_still_work(self) -> None:
        first = replace(self.morning, date=self.today - timedelta(days=1), feeling_score=55)
        last = replace(self.evening, date=self.today - timedelta(days=7), post_activity_comment="ок")
        done = replace(first, post_activity_comment="ок")
        options = {"Написать отчёт": "remind:comment:2026-07-20",
                   "Оценить самочувствие": "remind:feedback:2026-07-20"}
        self.training.workouts.return_value = [first, last, self.morning]
        for label, key, expected in (
            ("Написать отчёт", "comment_draft", first),
            ("Оценить самочувствие", "feedback_draft", last),
        ):
            query = SimpleNamespace(data=options[label], answer=AsyncMock())
            await _reminder_callback(self.update(query), self.context)
            self.assertEqual(self.context.user_data[key].workout, expected)
            self.assertEqual(self.training.workouts.await_args.kwargs["dates"][0], last.date)
        self.training.workouts.side_effect = TrainingEnduranceError("offline")
        await _reminder_callback(self.update(query), self.context)
        self.assertEqual(buttons(self.last_reply()[1])["Повторить"], query.data)
        self.training.workouts.side_effect = None
        self.training.workouts.return_value = [done]
        await _reminder_callback(self.update(query), self.context)
        self.assertIn("нечего заполнять", self.last_reply()[0])

    def test_summary_missing_both_and_only_comment(self) -> None:
        item = replace(self.morning, date=self.today - timedelta(days=1), post_activity_comment=" ")
        self.assertIn("отчёт и самочувствие", _daily_summary([item], self.today)["text"])
        summary = _daily_summary([replace(item, feeling_score=5)], self.today)
        self.assertEqual(list(buttons(summary["reply_markup"])), ["📝 Отчёт · 20.07 Утренний кросс"])

    async def test_summary_pages_and_direct_save(self) -> None:
        items = [
            replace(self.morning, id=str(n) * 80, title=f"Бег {n}",
                    date=self.today - timedelta(days=n))
            for n in (3, 2, 1)
        ]
        self.message.edit_text = AsyncMock()
        self.training.calendar_entries.return_value = items
        options = buttons(_daily_summary(items, self.today)["reply_markup"])
        self.assertEqual(len(options), 5)
        self.assertTrue(all(len(data.encode()) <= 64 for data in options.values()))
        self.assertEqual(next(iter(options)), "📝 Отчёт · 20.07 Бег 1")
        query = SimpleNamespace(data=options["Показать остальные"], answer=AsyncMock())
        await _summary_callback(self.update(query), self.context)
        self.message.reply_text.assert_not_awaited()
        remaining = buttons(self.message.edit_text.await_args.kwargs["reply_markup"])
        self.assertEqual(list(remaining), [
            "📝 Отчёт · 18.07 Бег 3", "💪 Самочувствие · 18.07 Бег 3", "К первым",
        ])
        query.data = remaining["📝 Отчёт · 18.07 Бег 3"]
        await _summary_callback(self.update(query), self.context)
        self.assertIn("Бег 3", self.last_reply()[0])
        self.message.text = "Отлично"
        await _receive_comment_text(self.update(), self.context)
        saved = replace(items[0], post_activity_comment="Отлично")
        self.training.calendar_entries.return_value = [saved, *items[1:]]
        await self.command(_confirm_comment)
        self.training.update_comment.assert_awaited_once_with(items[0], "Отлично")
        updated = buttons(self.message.edit_text.await_args.kwargs["reply_markup"])
        self.assertEqual(len(updated), 5)
        self.assertNotIn("📝 Отчёт · 18.07 Бег 3", updated)
        await _summary_callback(self.update(query), self.context)
        self.assertNotIn("comment_draft", self.context.user_data)
        query.data = updated["💪 Самочувствие · 18.07 Бег 3"]
        await _summary_callback(self.update(query), self.context)
        draft = self.context.user_data["feedback_draft"]
        self.assertEqual(draft.workout, saved)
        self.training.calendar_entries.return_value = [replace(saved, feeling_score=65)]
        for action in ("feeling:7", "exertion:5", "confirm"):
            query.data = f"feedback:{draft.token}:{action}"
            query.edit_message_text = AsyncMock()
            await _feedback_callback(self.update(query), self.context)
        self.training.update_feedback.assert_awaited_once_with(
            saved, feeling_score=65, exertion_score=5
        )
        self.assertNotIn("reply_markup", self.message.edit_text.await_args.kwargs)

    async def test_voice_restricted_to_sender_private_chat(self) -> None:
        await self.command(_prepare_comment)
        with patch("tendura.telegram.bot.ASR_SOCKET"), patch(
            "tendura.telegram.bot._allowed", return_value=True
        ):
            await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])
            self.message.voice = AsyncMock()
            for user, chat in [(1, -3), (2, 1)]:
                update = self.update()
                update.effective_user.id = user
                self.message.chat_id = chat
                await _receive_comment_text(update, self.context)
                self.assertNotIn("голосовым", self.last_reply()[0])
            self.message.voice.get_file.assert_not_awaited()

    async def test_voice_queue_separates_users_and_skips_cancelled_drafts(self):
        from copy import copy

        await self.command(_prepare_comment)
        await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])
        tasks = []
        app = self.context.application
        app.create_task = lambda coro: tasks.append(asyncio.create_task(coro))
        release = asyncio.Event()
        started = []

        async def recognize(voice):
            started.append(voice.user)
            await release.wait()
            return f"Текст {voice.user}"

        contexts = []
        with patch("tendura.telegram.bot.ASR_SOCKET"), patch(
            "tendura.telegram.bot._allowed", return_value=True
        ), patch("tendura.telegram.bot.transcribe", side_effect=recognize):
            for user in (1, 2, 3, 4):
                update = self.update()
                update.effective_user.id = user
                update.effective_message = SimpleNamespace(
                    chat_id=user, reply_text=AsyncMock(),
                    voice=SimpleNamespace(user=user, duration=5, file_size=500),
                )
                draft = copy(self.context.user_data["comment_draft"])
                ctx = SimpleNamespace(application=app, user_data={"comment_draft": draft})
                contexts.append(ctx)
                await _receive_comment_text(update, ctx)
                await asyncio.sleep(0)
            self.assertEqual(started, [1])
            contexts[2].user_data.clear()
            release.set()
            await asyncio.gather(*tasks)
        self.assertEqual(started, [1, 2, 4])
        for user in started:
            self.assertEqual(contexts[user-1].user_data["comment_draft"].text, f"Текст {user}")

    async def test_voice_requires_confirmation(self) -> None:
        with patch("tendura.telegram.bot.transcribe", return_value="Пульс 145"):
            await self.start_voice()
        self.assertIn("Пульс 145", self.last_reply()[0])
        self.training.update_comment.assert_not_awaited()

    async def test_failed_voice_allows_text(self) -> None:
        with patch("tendura.telegram.bot.transcribe", side_effect=TimeoutError):
            await self.start_voice()
        self.assertIn("Повторите", self.last_reply()[0])
        self.assertFalse(self.context.application.bot_data["voice_lock"].locked())
        self.message.voice = None
        self.message.text = "Лёгкий бег"
        await _receive_comment_text(self.update(), self.context)
        self.assertIn("Лёгкий бег", self.last_reply()[0])

    async def test_cancel_during_voice_discards_result(self) -> None:
        async def cancel(voice):
            self.context.user_data.pop("comment_draft")
            return "Пульс 145"

        with patch("tendura.telegram.bot.transcribe", side_effect=cancel):
            await self.start_voice()
        self.assertNotIn("Пульс 145", self.last_reply()[0])
        self.assertNotIn("comment_draft", self.context.user_data)

    async def test_manual_comment_is_saved_only_to_selected_workout(self) -> None:
        await self.command(_prepare_comment, "Ручной", "отчёт")

        text, markup = self.last_reply()
        self.assertIn("15.07–21.07", text)
        options = buttons(markup)
        self.assertIn("Сегодня · Утренний кросс", options)
        query = await self.press(options["Сегодня · Вечерняя сила"])
        preview = query.edit_message_text.await_args.args[0]
        self.assertIn("21.07.2026 «Вечерняя сила»", preview)
        self.assertIn("Ручной отчёт", preview)
        self.training.update_comment.assert_not_awaited()

        await self.command(_confirm_comment)

        self.training.update_comment.assert_awaited_once_with(self.evening, "Ручной отчёт")
        self.assertNotIn("comment_draft", self.context.user_data)
        self.assertEqual(
            [self.today - timedelta(days=offset) for offset in range(6, -1, -1)],
            self.training.workouts.await_args.kwargs["dates"],
        )

    async def test_coros_looks_up_old_workout_and_saves_chosen_activity(self) -> None:
        day = date(2026, 7, 10)
        old = make_workout("old", day, "Длительная")
        self.training.workouts.side_effect = [[self.morning], [old]]
        first = CorosActivity("first", 100, day, "Outdoor Run", duration_seconds=900)
        second = CorosActivity("second", 100, day, "Outdoor Run", duration_seconds=3600)
        self.coros.activities_on.return_value = [first, second]
        self.coros.activity_detail.return_value = CorosActivity(
            "second", 100, day, "Outdoor Run", report="Отчёт с часов"
        )

        await self.command(_comment_coros)
        self.coros.activities_on.assert_not_awaited()
        query = await self.press(buttons(self.last_reply()[1])["← Ранее"])
        options = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
        query = await self.press(options["10.07 · Длительная"])

        self.coros.activities_on.assert_awaited_once_with(day)
        self.coros.activity_detail.assert_not_awaited()
        options = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
        query = await self.press(options["2. Outdoor Run · 1:00:00"])
        self.coros.activity_detail.assert_awaited_once_with(second)
        preview = query.edit_message_text.await_args.args[0]
        self.assertIn("10.07.2026 «Длительная»", preview)
        self.assertIn("COROS «Outdoor Run» от 10.07.2026", preview)
        self.training.update_comment.assert_not_awaited()

        await self.command(_confirm_comment)
        self.training.update_comment.assert_awaited_once_with(old, "Отчёт с часов")

    async def test_single_coros_activity_opens_preview_after_workout_selection(self) -> None:
        activity = CorosActivity("first", 100, self.today, "Outdoor Run", report="Отчёт")
        self.coros.activities_on.return_value = [activity]
        self.coros.activity_detail.return_value = activity
        self.training.workouts.return_value = [self.morning]

        await self.command(_comment_coros)
        query = await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])

        self.assertIn("«Утренний кросс»", query.edit_message_text.await_args.args[0])
        self.assertIn("Отправить", buttons(query.edit_message_text.await_args.kwargs["reply_markup"]))
        self.coros.activity_detail.assert_awaited_once_with(activity)

    async def test_coros_without_activities_allows_choosing_another_workout(self) -> None:
        self.coros.activities_on.return_value = []
        await self.command(_comment_coros)
        query = await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])

        self.assertIn("за 21.07.2026 пока не найдена", query.edit_message_text.await_args.args[0])
        self.assertIn("Синхронизируйте", query.edit_message_text.await_args.args[0])
        retry = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])["🔄 Проверить снова"]
        query = await self.press(retry)
        self.assertEqual(2, self.coros.activities_on.await_count)
        self.coros.activities_on.assert_awaited_with(self.today)
        self.assertIn("Проверяю", query.edit_message_text.await_args_list[0].args[0])
        options = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
        query = await self.press(options["Другая тренировка"])
        self.assertIn("← Ранее", buttons(query.edit_message_text.await_args.kwargs["reply_markup"]))
        self.coros.activity_detail.assert_not_awaited()

    async def test_coros_retry_finds_single_activity_then_report(self) -> None:
        activity = CorosActivity("first", 100, self.today, "Outdoor Run")
        self.coros.activities_on.side_effect = [[], [activity]]
        self.coros.activity_detail.side_effect = [
            activity, CorosActivity("first", 100, self.today, "Outdoor Run", report="Готово")
        ]
        await self.command(_comment_coros)
        query = await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])
        query = await self.press(buttons(query.edit_message_text.await_args.kwargs["reply_markup"])["🔄 Проверить снова"])
        options = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
        self.assertNotIn("1. Outdoor Run", options)
        self.assertIn("Текстовый отчёт пока недоступен", query.edit_message_text.await_args.args[0])
        query = await self.press(options["🔄 Проверить снова"])
        self.assertIn("Готово", query.edit_message_text.await_args.args[0])
        self.assertIn("Отправить", buttons(query.edit_message_text.await_args.kwargs["reply_markup"]))

    async def test_missing_coros_report_keeps_activity_choices(self) -> None:
        first = CorosActivity("first", 100, self.today, "Outdoor Run")
        second = CorosActivity("second", 100, self.today, "Trail Run")
        self.coros.activities_on.return_value = [first, second]
        self.coros.activity_detail.return_value = first

        await self.command(_comment_coros)
        query = await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])
        options = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
        query = await self.press(options["1. Outdoor Run"])

        self.assertIn("Текстовый отчёт пока недоступен", query.edit_message_text.await_args.args[0])
        self.assertIn("Синхронизируйте", query.edit_message_text.await_args.args[0])
        updated = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
        retry = updated.pop("🔄 Проверить снова")
        self.assertEqual(options, updated)
        query = await self.press(retry)
        self.assertIn("Проверяю", query.edit_message_text.await_args_list[0].args[0])
        self.assertIn("пока недоступен", query.edit_message_text.await_args.args[0])
        await self.command(_confirm_comment)
        self.training.update_comment.assert_not_awaited()
        self.coros.activity_detail.return_value = CorosActivity(
            "first", 100, self.today, "Outdoor Run", report="После синхронизации"
        )
        query = await self.press(retry)
        self.coros.activity_detail.assert_awaited_with(first)
        self.coros.activities_on.assert_awaited_once_with(self.today)
        self.assertIn("После синхронизации", query.edit_message_text.await_args.args[0])
        self.training.update_comment.assert_not_awaited()

    async def test_comment_without_text_asks_text_after_selection(self) -> None:
        await self.command(_prepare_comment)
        query = await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])
        self.assertIn("Отправьте текст", query.edit_message_text.await_args.args[0])

        self.message.text = "Текст сообщением"
        await _receive_comment_text(self.update(), self.context)
        self.assertIn("Текст сообщением", self.last_reply()[0])
        await self.command(_confirm_comment)

        self.training.update_comment.assert_awaited_once_with(self.morning, "Текст сообщением")

    async def test_edit_keeps_selected_workout_and_shows_preview_again(self) -> None:
        await self.command(_prepare_comment, "Старый")
        await self.press(buttons(self.last_reply()[1])["Сегодня · Вечерняя сила"])

        await self.command(_edit_comment)
        self.message.text = "Новый текст"
        await _receive_comment_text(self.update(), self.context)

        text, _ = self.last_reply()
        self.assertIn("«Вечерняя сила»", text)
        self.assertIn("Новый текст", text)
        await self.command(_confirm_comment)
        self.training.update_comment.assert_awaited_once_with(self.evening, "Новый текст")

    async def test_cancel_and_restart_make_old_buttons_stale(self) -> None:
        await self.command(_prepare_comment, "Первый")
        old_options = buttons(self.last_reply()[1])
        await self.command(_cancel_comment)

        query = await self.press(old_options["Сегодня · Утренний кросс"])
        self.assertIn("неактуален", query.edit_message_text.await_args.args[0])

        await self.command(_prepare_comment, "Второй")
        query = await self.press(old_options["Сегодня · Утренний кросс"])
        self.assertIn("неактуален", query.edit_message_text.await_args.args[0])
        self.assertEqual("select", self.context.user_data["comment_draft"].stage)

        await self.command(_confirm_comment)
        self.assertIn("Нет подготовленного", self.last_reply()[0])
        self.training.update_comment.assert_not_awaited()

    async def test_unknown_workout_and_future_days_are_ignored(self) -> None:
        await self.command(_prepare_comment, "Текст")
        token = self.context.user_data["comment_draft"].token

        for data in (f"comment:{token}:pick:foreign", f"comment:{token}:days:2026-07-22"):
            query = await self.press(data)
            query.edit_message_text.assert_not_awaited()
        self.assertIsNone(self.context.user_data["comment_draft"].workout)
        self.assertEqual(1, self.training.workouts.await_count)

    async def test_repeated_pick_keeps_current_preview(self) -> None:
        await self.command(_prepare_comment, "Текст")
        pick = buttons(self.last_reply()[1])["Сегодня · Утренний кросс"]
        await self.press(pick)

        query = await self.press(pick)

        query.edit_message_text.assert_not_awaited()
        self.assertEqual("preview", self.context.user_data["comment_draft"].stage)

    async def test_single_workout_preview_allows_earlier_weeks(self) -> None:
        old = make_workout("workout-6", date(2026, 7, 10), "Длительная")
        self.training.workouts.side_effect = [[self.morning], [self.morning], [old]]

        await self.command(_prepare_comment, "Текст")
        self.assertIn("«Утренний кросс»", self.last_reply()[0])
        query = await self.press(buttons(self.last_reply()[1])["Другая тренировка"])
        options = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
        self.assertIn("Сегодня · Утренний кросс", options)
        query = await self.press(options["← Ранее"])
        options = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
        query = await self.press(options["10.07 · Длительная"])

        self.assertIn("10.07.2026 «Длительная»", query.edit_message_text.await_args.args[0])

    async def test_coros_start_invalidates_previous_preview(self) -> None:
        await self.command(_prepare_comment, "Ручной")
        await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])

        await self.command(_comment_coros)
        await self.command(_confirm_comment)

        self.assertIn("Нет подготовленного", self.last_reply()[0])
        self.training.update_comment.assert_not_awaited()

    async def test_coros_retry_keeps_workout_window(self) -> None:
        self.training.workouts.side_effect = [TrainingEnduranceError("boom"), [self.morning]]

        await self.command(_comment_coros)
        await self.press(buttons(self.last_reply()[1])["Повторить"])

        first, second = self.training.workouts.await_args_list
        self.assertEqual(first.kwargs["dates"], second.kwargs["dates"])
        self.assertEqual(7, len(second.kwargs["dates"]))
        self.coros.activities_on.assert_not_awaited()

    async def test_repeated_confirm_does_not_write_again(self) -> None:
        await self.command(_prepare_comment, "Текст")
        await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])

        await self.command(_confirm_comment)
        await self.command(_confirm_comment)

        self.training.update_comment.assert_awaited_once()
        self.assertIn("Нет подготовленного", self.last_reply()[0])

    async def test_save_error_allows_retry(self) -> None:
        await self.command(_prepare_comment, "Текст")
        await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])
        self.training.update_comment.side_effect = [TrainingEnduranceError("boom"), None]

        await self.command(_confirm_comment)
        self.assertIn("повторите отправку", self.last_reply()[0])
        await self.command(_confirm_comment)

        self.assertEqual(2, self.training.update_comment.await_count)
        self.assertEqual("Отчёт спортсмена сохранён.", self.last_reply()[0])

    async def test_load_error_keeps_text_for_retry(self) -> None:
        self.training.workouts.side_effect = [TrainingEnduranceError("boom"), [self.morning]]

        await self.command(_prepare_comment, "Сохранённый")
        text, markup = self.last_reply()
        self.assertIn("Текст отчёта сохранён", text)
        query = await self.press(buttons(markup)["Повторить"])
        options = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
        query = await self.press(options["Сегодня · Утренний кросс"])

        self.assertIn("Сохранённый", query.edit_message_text.await_args.args[0])

    async def test_existing_comment_is_marked_and_feedback_is_untouched(self) -> None:
        commented = make_workout("workout-5", self.today, "Кросс", comment="Было")
        self.training.workouts.return_value = [commented, self.evening]

        await self.command(_prepare_comment, "Стало")
        options = buttons(self.last_reply()[1])
        query = await self.press(options["Сегодня · Кросс · есть отчёт"])

        self.assertIn("будет перезаписан", query.edit_message_text.await_args.args[0])
        await self.command(_confirm_comment)
        self.training.update_comment.assert_awaited_once_with(commented, "Стало")
        self.training.update_feedback.assert_not_awaited()

    async def test_window_uses_user_timezone_across_month_and_week(self) -> None:
        self.settings.timezone = timezone(timedelta(hours=3))
        self.now = datetime(2026, 11, 1, 22, 30, tzinfo=timezone.utc)
        self.training.workouts.return_value = []

        await self.command(_prepare_comment, "Текст")

        dates = self.training.workouts.await_args.kwargs["dates"]
        self.assertEqual(date(2026, 10, 27), dates[0])
        self.assertEqual(date(2026, 11, 2), dates[-1])
        self.assertEqual(0, dates[-1].weekday())
        query = await self.press(buttons(self.last_reply()[1])["← Ранее"])
        dates = self.training.workouts.await_args.kwargs["dates"]
        self.assertEqual(date(2026, 10, 20), dates[0])
        self.assertEqual(date(2026, 10, 26), dates[-1])
        self.assertIn("20.10–26.10", query.edit_message_text.await_args.args[0])

    async def test_preview_buttons_edit_and_send(self) -> None:
        await self.command(_prepare_comment, "Старый")
        query = await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])
        preview_buttons = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])

        query = await self.press(preview_buttons["Изменить"])
        self.assertIn("Отправьте новый текст", query.edit_message_text.await_args.args[0])
        self.message.text = "Новый"
        await _receive_comment_text(self.update(), self.context)
        query = await self.press(buttons(self.last_reply()[1])["Отправить"])

        self.training.update_comment.assert_awaited_once_with(self.morning, "Новый")
        self.assertEqual("Отчёт спортсмена сохранён.", query.edit_message_text.await_args.args[0])
        self.assertNotIn("comment_draft", self.context.user_data)

        query = await self.press(buttons(self.last_reply()[1])["Отправить"])
        self.assertIn("неактуален", query.edit_message_text.await_args.args[0])
        self.training.update_comment.assert_awaited_once()

    async def test_send_button_error_keeps_preview_buttons(self) -> None:
        await self.command(_prepare_comment, "Текст")
        query = await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])
        send = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])["Отправить"]
        self.training.update_comment.side_effect = [TrainingEnduranceError("boom"), None]

        query = await self.press(send)
        self.assertIn("Не удалось сохранить", query.edit_message_text.await_args.args[0])
        retry = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
        query = await self.press(retry["Отправить"])

        self.assertEqual(2, self.training.update_comment.await_count)
        self.assertEqual("Отчёт спортсмена сохранён.", query.edit_message_text.await_args.args[0])

    async def test_send_from_outdated_preview_is_rejected(self) -> None:
        await self.command(_prepare_comment, "Первый")
        query = await self.press(buttons(self.last_reply()[1])["Сегодня · Утренний кросс"])
        first_send = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])["Отправить"]
        await self.command(_edit_comment)
        self.message.text = "Второй"
        await _receive_comment_text(self.update(), self.context)
        query = await self.press(buttons(self.last_reply()[1])["Другая тренировка"])
        options = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
        await self.press(options["Сегодня · Вечерняя сила"])

        query = await self.press(first_send)

        self.assertIn("устарел", query.edit_message_text.await_args.args[0])
        self.training.update_comment.assert_not_awaited()
        self.assertEqual("preview", self.context.user_data["comment_draft"].stage)


if __name__ == "__main__":
    unittest.main()
