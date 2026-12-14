"""Файл окружения кабинета Avromed — из аптечного, по белому списку.

Запускает install.sh от root системным интерпретатором в изолированном режиме
(`/usr/bin/python3 -I`): только стандартная библиотека, ничего из каталогов
учётки pm. Вызов: `make-env.py <аптечный файл> <новый файл> <база> <адрес сайта>`.
Роль PostgreSQL зовётся так же, как база.

Значения из аптечного файла никуда не печатаются. В вывод уходят две строки:
пароль новой роли PostgreSQL (install.sh заводит её через stdin psql и не
показывает) и новый пароль входа (его install.sh показывает владельцу один раз).

Учётка аптечной базы в файл кабинета НЕ переносится: у кабинета своя роль, и в
аптечной базе ей видны только колонки каталога (`mirror grants`). Кабинетом
пользуется конкурент клиента аптечного экземпляра, поэтому закупочные цены,
остатки и пользователи там не должны быть доступны даже процессу кабинета.
Из общего переносится только почта для отправки; `EMAIL_TO`, прокси, Sentry,
Telegram, ключи сторонних сервисов — нет.
"""

from __future__ import annotations

import os
import re
import secrets
import sys
from urllib.parse import urlsplit, urlunsplit

CARRIED = (
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASSWORD",
)
APP_NAME = "Avromed Price Monitor"


def read_env(path: str) -> dict[str, str]:
    """Строки `KEY=значение` файла окружения systemd; кавычки вокруг значения снимаются."""
    values: dict[str, str] = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.rstrip("\n")
            if not line or line.lstrip().startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key] = value
    return values


def password_hash(password: str) -> str:
    """bcrypt-хеш пароля — тот же вид, что проверяет вход (`$2b$…`)."""
    try:
        import bcrypt
    except ImportError:
        # Системный интерпретатор сервера без пакета bcrypt: тот же алгоритм
        # через libxcrypt.
        import crypt

        hashed = crypt.crypt(password, crypt.mksalt(crypt.METHOD_BLOWFISH))
        if not hashed or not hashed.startswith("$2"):
            raise RuntimeError("системная библиотека не умеет bcrypt") from None
        return hashed
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def main() -> int:
    source_path, target_path, database, site_url = sys.argv[1:5]
    source = read_env(source_path)

    raw_url = source.get("DATABASE_URL", "")
    if not raw_url:
        print("в аптечном файле окружения нет DATABASE_URL", file=sys.stderr)
        return 1
    parts = urlsplit(raw_url)
    current = parts.path.lstrip("/")
    if not current or "/" in current or current == database:
        print(
            "из адреса аптечной базы не удалось взять имя базы (или оно уже новое). Так бывает, "
            "когда в пароле стоит «/», «?» или «#» без кодирования: файл не создан",
            file=sys.stderr,
        )
        return 1
    if "@" not in parts.netloc or not parts.hostname:
        # Без адреса сервера (сокет) вход идёт по имени системной учётки, и
        # отдельная роль с паролем не подключится.
        print("в адресе аптечной базы нет учётки или сервера PostgreSQL", file=sys.stderr)
        return 1
    # Тот же сервер и параметры, своя роль со своим паролем. Пароль — из букв и
    # цифр: знаки, которые пришлось бы кодировать через «%», роняют миграции.
    role, role_password = database, secrets.token_hex(24)
    own = parts._replace(netloc=f"{role}:{role_password}@{parts.netloc.rsplit('@', 1)[1]}")

    lines = [
        "# Кабинет Avromed. Создан install.sh; аптечный файл — образец, не источник правды.",
        "PM_PROFILE=avromed",
        f"DATABASE_URL={urlunsplit(own._replace(path=f'/{database}'))}",
        # Откуда зеркалится каталог: аптечная база, но своей ролью — ей видны
        # только колонки каталога.
        f"MIRROR_SOURCE_DATABASE_URL={urlunsplit(own)}",
    ]
    redis = source.get("REDIS_URL", "")
    if redis:
        redis_parts = urlsplit(redis)
        index = redis_parts.path.strip("/")
        plain = redis_parts.scheme in {"redis", "rediss"} and not redis_parts.query
        if plain and (index.isdigit() or index == ""):
            # Своя база Redis: +1 занята экземпляром электроники.
            mine = (int(index) if index else 0) + 2
            lines.append(f"REDIS_URL={urlunsplit(redis_parts._replace(path=f'/{mine}'))}")
        # Адрес другого вида (сокет, параметры) не переписывается: без REDIS_URL
        # счётчики живут в памяти процесса, это безопаснее общей базы.
    for key in CARRIED:
        if source.get(key):
            lines.append(f"{key}={source[key]}")
    sender = source.get("SMTP_FROM", "")
    if sender:
        # Адрес отправителя общий, имя — своё: письма экземпляра не подписаны аптечным.
        address = re.search(r"<([^<>]+)>", sender)
        lines.append(
            f"SMTP_FROM={APP_NAME} <{address.group(1)}>" if address else f"SMTP_FROM={sender}"
        )

    password = secrets.token_urlsafe(15)
    lines += [
        f"JWT_SECRET={secrets.token_hex(32)}",
        f"PHARMACY_API_KEY={secrets.token_hex(24)}",
        f"ADMIN_PASSWORD_HASH={password_hash(password)}",
        f"PHARMACY_PUBLIC_URL={site_url}",
        # Сайт открывается только по HTTPS: кука сессии — с признаком Secure.
        "PHARMACY_COOKIE_SECURE=true",
    ]

    descriptor = os.open(target_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")

    print(role_password)
    print(password)
    return 0


if __name__ == "__main__":
    sys.exit(main())
