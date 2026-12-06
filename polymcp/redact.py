"""Маскирование секретов в тексте, который уходит модели, в историю, в интерфейс или клиенту API.

Последняя линия защиты: серверы и так не получают ключей, а файлы с секретами не читаются.
Но если ключ всё же оказался в ответе сервера или в тексте ошибки, он будет заменён на [скрыто]
до того, как его увидит модель (и сможет переслать дальше) или он попадёт в историю.
"""

from __future__ import annotations

import os
import re

MASK = "[скрыто]"
MIN_SECRET_LEN = 8  # короткие значения (например, пароль demo-базы) маскировать бессмысленно и вредно

# Переменные, значения которых всегда секретны, и признаки секретности в имени переменной.
SECRET_ENV = ("AITUNNEL_API_KEY", "GIGACHAT_CREDENTIALS", "GITHUB_PERSONAL_ACCESS_TOKEN", "POLYMCP_API_KEY")
SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)", re.IGNORECASE)
NOT_SECRET_NAMES = {"POLYMCP_REASONING", "GIGACHAT_AUTH_URL", "GIGACHAT_SCOPE", "TOKENIZERS_PARALLELISM"}

# Узнаваемые форматы токенов — маскируются, даже если их нет в окружении.
TOKEN_PATTERNS = [
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
]
BEARER = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=\-]{16,}")
URL_PASSWORD = re.compile(r"(\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:)([^\s@/]+)(@)", re.IGNORECASE)


def secret_values() -> list[str]:
    values = set()
    for name, value in os.environ.items():
        if not value or len(value) < MIN_SECRET_LEN or name in NOT_SECRET_NAMES:
            continue
        if name in SECRET_ENV or SECRET_NAME.search(name):
            values.add(value)
        for match in URL_PASSWORD.finditer(value):  # пароль внутри строки подключения к базе
            if len(match.group(2)) >= MIN_SECRET_LEN:
                values.add(match.group(2))
    return sorted(values, key=len, reverse=True)


def redact(text: str) -> str:
    if not text:
        return text
    for value in secret_values():
        if value in text:
            text = text.replace(value, MASK)
    for pattern in TOKEN_PATTERNS:
        text = pattern.sub(MASK, text)
    text = BEARER.sub(lambda m: f"{m.group(1)} {MASK}", text)
    return URL_PASSWORD.sub(lambda m: m.group(1) + MASK + m.group(3), text)  # пароль в URL — всегда
