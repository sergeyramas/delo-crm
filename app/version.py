"""Версия сборки для подвала страницы.

Порядок: переменная окружения, файл, который пишет выкладка, .git/HEAD, иначе «dev».
Показываем только безопасную короткую строку: версия вида 1.2.3 или sha. Всё остальное,
в том числе всё, что похоже на секрет или не влезает в шаблон, превращается в «dev».
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_NAMES = ("DELO_VERSION", "APP_VERSION", "GIT_SHA", "COMMIT_SHA", "SOURCE_VERSION")
# файл в корне репо, затем файл рядом с каталогом кода (так лежит COMMIT у тестовой копии)
FILE_NAMES = ("VERSION", "COMMIT", "BUILD_SHA")
UNKNOWN = "dev"
_SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,31}")
_FULL_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def clean_version(raw: str | None) -> str:
    """Короткая безопасная версия или пустая строка."""
    text = (raw or "").strip()
    if not text:
        return ""
    first = text.splitlines()[0].strip()
    if _FULL_SHA.fullmatch(first.lower()):
        return first.lower()[:7]
    if _SAFE.fullmatch(first):
        return first
    return ""


def _read(path: Path) -> str:
    try:
        if path.is_file() and path.stat().st_size <= 4096:
            return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    return ""


def _git_head(root: Path) -> str:
    head = _read(root / ".git" / "HEAD").strip()
    if not head:
        return ""
    if head.startswith("ref:"):
        ref = head[4:].strip()
        if not re.fullmatch(r"refs/[A-Za-z0-9._/-]+", ref) or ".." in ref:
            return ""
        sha = _read(root / ".git" / ref).strip()
        if not sha:
            for line in _read(root / ".git" / "packed-refs").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    sha = parts[0]
                    break
        return sha
    return head


def detect_version(root: Path | None = None, environ=None) -> str:
    base = root or ROOT
    env = os.environ if environ is None else environ
    for name in ENV_NAMES:
        value = clean_version(env.get(name))
        if value:
            return value
    for folder in (base, base.parent):
        for name in FILE_NAMES:
            value = clean_version(_read(folder / name))
            if value:
                return value
    return clean_version(_git_head(base)) or UNKNOWN


@lru_cache(maxsize=1)
def get_version() -> str:
    """Версия считается один раз на процесс: выкладка перезапускает сервис."""
    return detect_version()
