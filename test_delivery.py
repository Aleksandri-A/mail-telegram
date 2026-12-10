import io
import os
import unittest
from contextlib import redirect_stderr
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from exchangelib import EWSDateTime, FileAttachment, HTMLBody, UTC
from exchangelib.errors import ErrorItemNotFound

import mail_to_telegram as app


class FixtureFile(FileAttachment):
    @property
    def fp(self):
        return io.BytesIO(self.content)


class Inbox:
    """In-memory mailbox that survives simulated runner restarts."""

    def __init__(self):
        self.data = None
        self.mail = {}

    def get_user_configuration(self, name, properties):
        if self.data is None:
            raise ErrorItemNotFound("No configuration")
        return SimpleNamespace(dictionary=self.data.copy())

    def create_user_configuration(self, name, dictionary):
        assert self.data is None
        self.data = dictionary.copy()

    def update_user_configuration(self, name, dictionary):
        assert self.data is not None
        self.data = dictionary.copy()

    def add(self, subject, received, attachments=()):
        record = SimpleNamespace(
            id=subject, subject=subject, datetime_received=received, body=HTMLBody("<p>Здравствуйте!</p>"),
            categories=["Работа"], attachments=attachments, is_read=False, save=Mock(),
        )
        self.mail[record.id] = record
        return record

    def all(self):
        query = Mock()
        query.only.return_value.get.side_effect = lambda id: self.mail[id]
        return query

    def filter(self, datetime_received__gte, datetime_received__lt):
        rows = [m for m in self.mail.values() if datetime_received__gte <= m.datetime_received < datetime_received__lt]
        query = Mock()
        query.only.return_value.order_by.return_value = sorted(rows, key=lambda m: m.datetime_received)
        return query


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.inbox = Inbox()
        self.bot = Mock()
        self.bot.text.side_effect = range(1001, 1200)
        self.now = EWSDateTime.now(tz=UTC)

    def test_schedule_recovers_after_blocked_bot_without_backfilling_history(self):
        old = self.inbox.add("old", self.now - timedelta(days=1))
        self.bot.text.side_effect = [app.TelegramError(403), 1001, 1002, 1003]
        secrets = dict.fromkeys(("EWS_EMAIL", "EWS_USERNAME", "EWS_PASSWORD", "TELEGRAM_BOT_TOKEN"), "example")
        with (patch.dict(os.environ, {**secrets, "TELEGRAM_CHAT_ID": "123"}),
              patch.object(app, "open_inbox", return_value=self.inbox),
              patch.object(app, "Bot", return_value=self.bot)):
            with self.assertRaises(app.TelegramError):
                app.run("start")
            self.assertIsNone(app.Checkpoint.load(self.inbox))
            self.bot.reset_mock()
            app.run("poll")  # The owner has now pressed Start in the private chat.
            since = app.Checkpoint.load(self.inbox).since
            app.run("start")  # Code updates must not reset the cutoff.
            self.bot.text.assert_called_once()
            self.bot.reset_mock()
            for subject in ("first", "second"):  # Equal received timestamps.
                self.inbox.add(subject, since + timedelta(seconds=1))
            for _ in range(2):
                app.sync(self.inbox, self.bot, app.Checkpoint.load(self.inbox), since + timedelta(days=3))
        self.assertEqual(self.bot.text.call_count, 2)
        self.assertTrue(all("Здравствуйте!" in c.args[0] for c in self.bot.text.call_args_list))
        self.assertEqual(old.categories, ["Работа"])
        self.assertFalse(any(m.is_read for m in self.inbox.mail.values()))
        self.assertEqual(self.inbox.mail["second"].categories, ["Работа", "Telegram"])

    def test_resume_after_failed_attachment_does_not_repeat_delivered_parts(self):
        files = [FixtureFile(name=f"{n}.pdf", content=b"%PDF-example", size=12) for n in (1, 2)]
        mail = self.inbox.add("subject", self.now, files)
        app.Checkpoint(self.now).save(self.inbox, create=True)
        self.bot.file.side_effect = [1002, app.TelegramError(503), 1003]
        until = self.now + timedelta(hours=1)
        with self.assertRaises(app.TelegramError):
            app.sync(self.inbox, self.bot, app.Checkpoint.load(self.inbox), until)
        self.assertNotIn(app.CATEGORY, mail.categories)
        self.assertEqual(app.Checkpoint.load(self.inbox).since, self.now)
        app.sync(self.inbox, self.bot, app.Checkpoint.load(self.inbox), until)
        self.bot.text.assert_called_once()
        self.assertEqual([c.args[0] for c in self.bot.file.call_args_list], ["1.pdf", "2.pdf", "2.pdf"])
        self.assertEqual(self.bot.file.call_args.args, ("2.pdf", b"%PDF-example", 1001))
        self.assertIsNone(app.Checkpoint.load(self.inbox).pending)
        self.assertEqual(mail.categories, ["Работа", "Telegram"])
        self.assertEqual(mail.save.call_args.kwargs["update_fields"], ["categories"])

    def test_emoji_and_long_unbroken_text_roundtrip(self):
        original = "Ж" * 3999 + "😀" * 2200 + "\nТест"
        parts = list(app.text_parts(original))
        self.assertEqual("".join(parts), original)
        self.assertTrue(all(len(p.encode("utf-16-le")) // 2 <= 4096 for p in parts))

    def test_oversize_file_not_downloaded_and_next_letter_can_be_delivered(self):
        huge = FileAttachment(name="large.zip", size=app.MAX_FILE + 1)
        first = self.inbox.add("first", self.now, [huge])
        second = self.inbox.add("next", self.now)
        state = app.Checkpoint(self.now)
        state.save(self.inbox, create=True)
        app.sync(self.inbox, self.bot, state, self.now + timedelta(minutes=2))
        self.assertTrue(any("large.zip" in c.args[0] for c in self.bot.text.call_args_list))
        self.bot.file.assert_not_called()
        self.assertTrue(all(app.CATEGORY in m.categories for m in (first, second)))

    def test_group_not_accepted_and_exception_text_not_logged(self):
        with self.assertRaises(app.PublicError):
            app.Bot("dummy", "-100123")
        bot = app.Bot("dummy", "123")
        with (patch.object(bot, "call", return_value={"id": 123, "type": "group"}),
              self.assertRaises(app.PublicError)):
            bot.check_private()
        stream = io.StringIO()
        with redirect_stderr(stream):
            result = app.safe_main(Mock(side_effect=RuntimeError("private message content")))
        self.assertEqual(result, 1)
        self.assertNotIn("private message content", stream.getvalue())

    def test_api_denial_explains_block_without_logging_arbitrary_response(self):
        bot = app.Bot("dummy", "123")
        for description, hint in (
            ("Forbidden: bot was blocked by the user", "Разблокируйте"),
            ("Forbidden: bot can't send messages to bots", "Получатель — бот"),
            ("unexpected private response", "HTTP 403"),
        ):
            with self.subTest(hint=hint):
                response = Mock(status_code=403)
                response.json.return_value = {"ok": False, "description": description}
                with (patch.object(bot.session, "post", return_value=response),
                      self.assertRaisesRegex(app.TelegramError, hint) as exc):
                    bot.check_private()
                self.assertNotIn(description, str(exc.exception))


if __name__ == "__main__":
    unittest.main()
