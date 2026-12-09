"""Иконка карточки инструкции: частый набор или загруженный файл."""
from __future__ import annotations

from markupsafe import Markup

_SVG = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{body}</svg>'
)

# key, подпись, тело svg
KB_ICON_PRESETS: tuple[tuple[str, str, str], ...] = (
    (
        "doc",
        "Документ",
        '<path d="M7 3h7l5 5v13a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"/>'
        '<path d="M14 3v5h5M8 13h8M8 17h6"/>',
    ),
    (
        "book",
        "Книга",
        '<path d="M4 5a2 2 0 0 1 2-2h13v16H6a2 2 0 0 0-2 2z"/>'
        '<path d="M4 19a2 2 0 0 1 2-2h13"/>',
    ),
    (
        "wrench",
        "Настройка",
        '<path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L4 17l3 3 5.3-5.3a4 4 0 0 0 5.4-5.4L15 12l-3-3z"/>',
    ),
    (
        "calc",
        "Расчёт",
        '<rect x="5" y="3" width="14" height="18" rx="2"/>'
        '<path d="M8 7h8M8 12h.01M12 12h.01M16 12h.01M8 16h.01M12 16h.01M16 16h.01"/>',
    ),
    (
        "network",
        "Сеть",
        '<circle cx="6" cy="7" r="2"/><circle cx="18" cy="7" r="2"/>'
        '<circle cx="12" cy="17" r="2"/><path d="M8 7h8M7.2 8.6 11 15.2M16.8 8.6 13 15.2"/>',
    ),
    (
        "sql",
        "База",
        '<ellipse cx="12" cy="6" rx="7" ry="3"/>'
        '<path d="M5 6v6c0 1.7 3.1 3 7 3s7-1.3 7-3V6"/>'
        '<path d="M5 12v6c0 1.7 3.1 3 7 3s7-1.3 7-3v-6"/>',
    ),
    (
        "flame",
        "Тепло",
        '<path d="M12 3s5 4 5 9a5 5 0 0 1-10 0c0-2 1-3 2-4 0 2 2 2 2 0 0-2 1-3.5 1-5z"/>',
    ),
    (
        "layers",
        "Слои",
        '<path d="m12 3 9 5-9 5-9-5 9-5z"/><path d="m3 12 9 5 9-5"/><path d="m3 16 9 5 9-5"/>',
    ),
    (
        "alert",
        "Авария",
        '<path d="M12 4 3 19h18L12 4z"/><path d="M12 10v4M12 17h.01"/>',
    ),
    (
        "chart",
        "График",
        '<path d="M4 19V5M4 19h16"/><path d="M8 15v-3M12 15V8M16 15v-6"/>',
    ),
    (
        "map",
        "Карта",
        '<path d="M9 18 3 20V6l6-2 6 2 6-2v14l-6 2-6-2z"/>'
        '<path d="M9 4v14M15 6v14"/>',
    ),
    (
        "pin",
        "Объект",
        '<path d="M12 21s7-6.2 7-11a7 7 0 1 0-14 0c0 4.8 7 11 7 11z"/>'
        '<circle cx="12" cy="10" r="2.5"/>',
    ),
    (
        "home",
        "Здание",
        '<path d="M4 10.5 12 4l8 6.5V20a1 1 0 0 1-1 1h-5v-6H10v6H5a1 1 0 0 1-1-1z"/>',
    ),
    (
        "users",
        "Потребители",
        '<circle cx="9" cy="8" r="3"/><circle cx="17" cy="9" r="2"/>'
        '<path d="M3.5 19c.5-2.5 2.6-4 5.5-4s5 1.5 5.5 4"/>'
        '<path d="M16 15.2c1.6.2 3 .9 3.8 2.3"/>',
    ),
    (
        "thermo",
        "Температура",
        '<path d="M14 14.5V5a2 2 0 1 0-4 0v9.5a4 4 0 1 0 4 0z"/>'
        '<path d="M12 9v5"/>',
    ),
    (
        "drop",
        "Вода",
        '<path d="M12 3s6 6.2 6 10a6 6 0 0 1-12 0c0-3.8 6-10 6-10z"/>',
    ),
    (
        "bolt",
        "Энергия",
        '<path d="M13 2 4 14h7l-1 8 9-12h-7l1-8z"/>',
    ),
    (
        "list",
        "Список",
        '<path d="M9 6h11M9 12h11M9 18h11"/>'
        '<path d="M4 6h.01M4 12h.01M4 18h.01"/>',
    ),
    (
        "search",
        "Поиск",
        '<circle cx="11" cy="11" r="6"/><path d="m20 20-3.5-3.5"/>',
    ),
    (
        "screen",
        "Экран",
        '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>',
    ),
    (
        "folder",
        "Папка",
        '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    ),
    (
        "play",
        "Видео",
        '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m10 9 6 3-6 3z"/>',
    ),
)

_PRESET_BY_KEY = {key: (label, body) for key, label, body in KB_ICON_PRESETS}
ICON_UPLOAD_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
ICON_UPLOAD_MAX = 1024 * 1024


def kb_icon_presets() -> list[tuple[str, str]]:
    return [(key, label) for key, label, _body in KB_ICON_PRESETS]


def kb_icon_svg(key: str | None) -> Markup:
    row = _PRESET_BY_KEY.get(key or "")
    if not row:
        return Markup("")
    return Markup(_SVG.format(body=row[1]))


def cover_kind(value: str | None) -> str | None:
    kind, token = _split(value)
    if kind == "preset" and token in _PRESET_BY_KEY:
        return "preset"
    if kind == "file" and _safe_file_name(token):
        return "file"
    return None


def cover_token(value: str | None) -> str:
    _kind, token = _split(value)
    return token if cover_kind(value) else ""


def _split(value: str | None) -> tuple[str, str]:
    raw = (value or "").strip()
    if ":" not in raw:
        return "", ""
    kind, token = raw.split(":", 1)
    return kind, token


def _safe_file_name(name: str) -> bool:
    if not name or "/" in name or "\\" in name or ".." in name:
        return False
    dot = name.rfind(".")
    if dot <= 0:
        return False
    return name[dot:].lower() in ICON_UPLOAD_EXTS
