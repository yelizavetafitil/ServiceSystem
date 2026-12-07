"""Жёсткие категории инструкций и видео."""
from __future__ import annotations

KB_CATEGORIES: tuple[str, ...] = (
    "ЭМСТПН",
    "ЭМСК",
    "Работа с модулями",
    "ZuluThermo",
    "SQL запросы и макросы",
)


def canonical_kb_category(value: str | None) -> str | None:
    raw = " ".join((value or "").split())
    if not raw:
        return None
    for name in KB_CATEGORIES:
        if raw.casefold() == name.casefold():
            return name
    return None


def stored_kb_category(value: str | None, previous: str | None = None) -> str | None:
    """Новое значение — только из списка. Прежняя подпись сохраняется, пока её не сменят."""
    canon = canonical_kb_category(value)
    if canon:
        return canon
    prev = " ".join((previous or "").split())
    posted = " ".join((value or "").split())
    if prev and posted == prev:
        return prev
    return None


def kb_category_tone(value: str | None) -> str:
    canon = canonical_kb_category(value)
    if not canon:
        return "0"
    return str(KB_CATEGORIES.index(canon) + 1)
