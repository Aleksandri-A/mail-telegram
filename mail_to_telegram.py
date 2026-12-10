"""Forward new Exchange inbox mail to one configured private Telegram chat."""

import argparse
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import timedelta
from itertools import chain

import html2text
import requests
from exchangelib import (
    DELEGATE, NTLM, UTC, Account, Configuration, Credentials, EWSDateTime,
    FileAttachment, HTMLBody, ItemAttachment,
)
from exchangelib.errors import ErrorAccessDenied, ErrorItemNotFound, UnauthorizedError
from exchangelib.items.base import NEVER_OVERWRITE


ENDPOINT = "https://mail2.nstu.ru/EWS/Exchange.asmx"
CATEGORY = "Telegram"
CONFIG_NAME = "MailTelegram.Sync.v1"
MAX_FILE = 50 * 1024 * 1024
MAX_LETTERS = 20  # Remaining mail stays eligible for the next run.
MAIL_FIELDS = ("author", "sender", "subject", "datetime_received", "body", "attachments", "categories")


class PublicError(Exception):
    """Only fixed diagnostics safe for a public workflow log may go here."""


class TelegramError(PublicError):
    def __init__(self, status, description=None):
        self.status = status
        hint = {
            400: "Проверьте TELEGRAM_CHAT_ID и команду /start боту.",
            401: "Проверьте TELEGRAM_BOT_TOKEN.",
            403: "Откройте личный чат с ботом и нажмите /start.",
            404: "Проверьте TELEGRAM_BOT_TOKEN.",
            429: "Telegram временно ограничил частоту отправки.",
        }.get(status, "Попробуйте ещё раз позже.")
        if status == 403 and isinstance(description, str):
            # Report known Bot API reasons without echoing untrusted response text.
            hint = {
                "forbidden: bot was blocked by the user": "Бот заблокирован в указанном личном чате. Разблокируйте его и отправьте /start.",
                "forbidden: bot can't initiate conversation with a user": "Бот не может первым начать диалог. Отправьте /start именно этому боту и проверьте TELEGRAM_CHAT_ID.",
                "forbidden: bot can't send messages to bots": "Получатель — бот. В TELEGRAM_CHAT_ID нужен ID вашего личного аккаунта.",
                "forbidden: bots can't send messages to bots": "Получатель — бот. В TELEGRAM_CHAT_ID нужен ID вашего личного аккаунта.",
                "forbidden: user is deactivated": "Аккаунт получателя деактивирован. Проверьте TELEGRAM_CHAT_ID.",
            }.get(description.strip().casefold(), hint)
        super().__init__(f"Telegram: HTTP {status}. {hint}")


def secret(name):
    value = os.environ.get(name)
    if not value:
        raise PublicError(f"Не задан секрет {name}.")
    return value


def open_inbox(email, username, password):
    config = Configuration(
        service_endpoint=ENDPOINT, auth_type=NTLM,
        credentials=Credentials(username=username, password=password), max_connections=1,
    )
    return Account(
        primary_smtp_address=email, config=config, autodiscover=False,
        access_type=DELEGATE, default_timezone=UTC,
    ).inbox


class Bot:
    def __init__(self, token, chat_id):
        if not re.fullmatch(r"[1-9][0-9]{0,15}", chat_id):
            raise PublicError("TELEGRAM_CHAT_ID должен быть числовым ID личного чата.")
        self.chat_id = int(chat_id)
        self._base = f"https://api.telegram.org/bot{token}/"
        self.session = requests.Session()

    def call(self, method, fields=None, files=None):
        fields = {"chat_id": self.chat_id, **(fields or {})}
        for attempt in range(3):
            try:
                response = self.session.post(
                    self._base + method, data=fields, files=files,
                    timeout=(10, 100), allow_redirects=False,
                )
            except requests.RequestException:
                # The request URL contains the bot token. Never print the exception.
                raise PublicError("Нет ответа от Telegram. Проверьте подключение.") from None
            try:
                data = response.json()
            except ValueError:
                if response.status_code == 403:
                    raise PublicError("Telegram: HTTP 403 без ответа Bot API. Доступ к API с этого сервера отклонён.") from None
                raise TelegramError(response.status_code) from None
            if response.status_code == 200 and data.get("ok"):
                return data["result"]
            status = response.status_code
            delay = data.get("parameters", {}).get("retry_after")
            if status == 429 and attempt < 2 and isinstance(delay, int) and 0 < delay <= 60:
                time.sleep(delay)
                continue
            raise TelegramError(status, description=data.get("description"))

    def check_private(self):
        chat = self.call("getChat")
        if chat.get("type") != "private" or chat.get("id") != self.chat_id:
            raise PublicError("Получатель Telegram не подтверждён как заданный личный чат.")

    @staticmethod
    def reply(root):
        if root is None:
            return {}
        return {"reply_parameters": json.dumps({"message_id": root, "allow_sending_without_reply": True})}

    def text(self, value, root=None):
        return self.call("sendMessage", {
            **self.reply(root), "text": value, "link_preview_options": '{"is_disabled":true}',
        })["message_id"]

    def file(self, name, content, root):
        return self.call("sendDocument", self.reply(root), {
            "document": (name, content, "application/octet-stream"),
        })["message_id"]


def text_parts(text, limit=4000):
    """Bound even UTF-16 length, without splitting a Unicode code point."""
    start = units = 0
    for i, char in enumerate(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > limit:
            if text[start:i].strip():
                yield text[start:i]
            start, units = i, 0
        units += width
    if text[start:].strip():
        yield text[start:]


def render(mail):
    who = getattr(mail, "author", None) or getattr(mail, "sender", None)
    sender = " ".join(filter(None, (getattr(who, "name", None), getattr(who, "email_address", None))))
    date = mail.datetime_received.astimezone(UTC).strftime("%d.%m.%Y %H:%M UTC")
    body = mail.body or ""
    if isinstance(body, HTMLBody):
        converter = html2text.HTML2Text()
        converter.body_width = 0
        converter.ignore_images = True
        converter.ignore_emphasis = True
        body = converter.handle(str(body))
    return f"От: {sender or 'не указан'}\nТема: {mail.subject or '(без темы)'}\nДата: {date}\n\n{body}".strip()


def send_attachment(bot, attachment, root):
    name = (attachment.name or "attachment").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "_", name).strip()[:200] or "attachment"
    too_large = f"Вложение «{name}» превышает лимит Telegram. Оно осталось в почте."
    if (attachment.size or 0) > MAX_FILE:
        return bot.text(too_large, root)
    if isinstance(attachment, FileAttachment):
        with attachment.fp as stream:
            content = stream.read(MAX_FILE + 1)
    elif isinstance(attachment, ItemAttachment):
        content = getattr(attachment.item, "mime_content", None)
        if not name.lower().endswith(".eml"):
            name += ".eml"
    else:
        content = None
    if not content:
        return bot.text(f"Вложение «{name}» пустое или доступно только в почте.", root)
    if len(content) > MAX_FILE:
        return bot.text(too_large, root)
    try:
        return bot.file(name, content, root)
    except TelegramError as exc:
        if exc.status == 413:
            return bot.text(too_large, root)
        raise


@dataclass
class Checkpoint:
    since: EWSDateTime
    pending: str | None = None
    sent: int = 0
    root: int | None = None

    @classmethod
    def load(cls, inbox):
        try:
            data = inbox.get_user_configuration(CONFIG_NAME, properties="Dictionary").dictionary
        except ErrorItemNotFound:
            return None
        # A corrupt checkpoint must not silently reset the start date.
        return cls(EWSDateTime.from_string(data["since"]), data.get("pending"),
                   data.get("sent", 0), data.get("root"))

    def save(self, inbox, *, create=False):
        data = {"since": self.since.isoformat()}
        if self.pending is not None:
            data.update(pending=self.pending, sent=self.sent, root=self.root)
        store = inbox.create_user_configuration if create else inbox.update_user_configuration
        store(CONFIG_NAME, dictionary=data)

    def clear_pending(self, inbox):
        self.pending, self.sent, self.root = None, 0, None
        self.save(inbox)


def forward_one(inbox, bot, state, item_id):
    try:
        mail = inbox.all().only(*MAIL_FIELDS).get(id=item_id)
    except ErrorItemNotFound:  # Moved/deleted by the owner.
        if state.pending == item_id:
            state.clear_pending(inbox)
        return
    if CATEGORY not in (mail.categories or ()):
        parts = chain(text_parts(render(mail)), mail.attachments or ())
        for i, part in enumerate(parts):
            if i < state.sent:
                continue
            delivered = (bot.text(part, state.root) if isinstance(part, str)
                         else send_attachment(bot, part, state.root))
            state.pending, state.sent = item_id, i + 1
            if state.root is None:
                state.root = delivered
            state.save(inbox)
        # Re-read categories so an edit in Outlook during an upload is preserved.
        try:
            fresh = inbox.all().only("categories").get(id=item_id)
            if CATEGORY not in (fresh.categories or ()):
                fresh.categories = [*(fresh.categories or ()), CATEGORY]
                fresh.save(update_fields=["categories"], conflict_resolution=NEVER_OVERWRITE)
        except ErrorItemNotFound:
            pass
    if state.pending == item_id:
        state.clear_pending(inbox)


def sync(inbox, bot, state, until):
    if state.pending:
        forward_one(inbox, bot, state, state.pending)
    items = inbox.filter(datetime_received__gte=state.since, datetime_received__lt=until)
    count = 0
    for item in items.only("categories").order_by("datetime_received"):
        if isinstance(item, Exception):
            raise item
        if CATEGORY not in (item.categories or ()):
            forward_one(inbox, bot, state, item.id)
            count += 1
            if count >= MAX_LETTERS:
                return
    # Overlap covers same-time deliveries and short Exchange indexing delays.
    # On downtime or failure the old cursor remains, including the whole backlog.
    newer = until - timedelta(minutes=10)
    if newer > state.since:
        state.since = newer
        state.save(inbox)


def run(mode):
    bot = Bot(secret("TELEGRAM_BOT_TOKEN").strip(), secret("TELEGRAM_CHAT_ID").strip())
    inbox = open_inbox(secret("EWS_EMAIL").strip(), secret("EWS_USERNAME").strip(), secret("EWS_PASSWORD"))
    if mode == "check":
        bot.check_private()
        bot.text("Проверка связи: GitHub Actions подключился к почте и к вашему личному чату.")
        return
    state = Checkpoint.load(inbox)
    if state is None:
        # A scheduled run can finish setup after the owner sends /start.
        bot.check_private()
        state = Checkpoint(EWSDateTime.now(tz=UTC))
        # Confirm delivery to this chat before activating the subscription.
        bot.text("Связь с почтой установлена. Для проверки отправьте себе новое письмо с вложением.")
        state.save(inbox, create=True)
    elif mode == "poll":
        bot.check_private()
        sync(inbox, bot, state, EWSDateTime.now(tz=UTC))
        print("Папка «Входящие» проверена.")


def safe_main(action):
    # Third-party SOAP/HTTP diagnostics can include the mailbox, URLs or content.
    logging.disable(logging.CRITICAL)
    try:
        action()
    except PublicError as exc:
        print(str(exc), file=sys.stderr)
    except (UnauthorizedError, ErrorAccessDenied):
        print("EWS: отказ в доступе. Проверьте логин, пароль и разрешение на EWS.", file=sys.stderr)
    except Exception as exc:
        print(f"Сбой ({type(exc).__name__}). Подробности скрыты для защиты переписки.", file=sys.stderr)
    else:
        print("Готово.")
        return 0
    return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("start", "check", "poll"))
    args = parser.parse_args()
    sys.exit(safe_main(lambda: run(args.mode)))
