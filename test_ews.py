"""Optional local login check; does not read messages or require a Telegram token."""

import sys
from getpass import getpass

from mail_to_telegram import open_inbox, safe_main


def check():
    email = input("Адрес почты: ").strip()
    username = input("Логин (Enter, если совпадает с адресом): ").strip() or email
    open_inbox(email, username, getpass("Пароль почты: "))


if __name__ == "__main__":
    sys.exit(safe_main(check))
