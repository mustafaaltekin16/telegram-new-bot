"""Mesaj altı düğmeler. Düğmeler veritabanında ve kod içinde sade sözlükler olarak taşınır:
satırlar listesi, her düğme {"text", "url" | "data" | "copy" | "inline", isteğe bağlı "style"}.

Özel sohbetteki kalıcı alt klavye de aynı biçimdedir: düğmeleri {"text", "reply": true}. Dokununca
düğmenin metni mesaj olarak gönderilir. Bir mesaj ya mesaj altı düğme ya alt klavye taşıyabilir."""

from __future__ import annotations

import json

Buttons = list[list[dict]]
STYLES = ("primary", "success", "danger")
MAX_DATA_BYTES = 64  # Telegram'ın callback_data sınırı


def url_button(text: str, url: str) -> dict:
    return {"text": text, "url": url}


def action_button(text: str, data: str, style: str | None = None) -> dict:
    if len(data.encode("utf-8")) > MAX_DATA_BYTES:
        raise ValueError(f"düğme verisi {MAX_DATA_BYTES} baytı aşıyor: {data!r}")
    return {"text": text, "data": data, **({"style": style} if style else {})}


def inline_button(text: str, query: str = "") -> dict:
    """Dokununca bu sohbette "@bot <sorgu>" yazımını açan düğme (sohbet içi arama)."""
    return {"text": text, "inline": query}


def reply_button(text: str) -> dict:
    """Özel sohbetin altındaki kalıcı klavyenin düğmesi; dokununca metni mesaj olarak gönderilir."""
    return {"text": text, "reply": True}


def is_reply_keyboard(buttons: Buttons | None) -> bool:
    return bool(buttons) and all(button.get("reply") for row in buttons for button in row)


def dump(buttons: Buttons | None) -> str | None:
    return json.dumps(buttons, ensure_ascii=False) if buttons else None


def load(value: str | None) -> Buttons | None:
    return json.loads(value) if value else None


def to_markup(buttons: Buttons | None):
    """aiogram klavyesine çevirir; düğme yoksa None."""
    if not buttons:
        return None
    if is_reply_keyboard(buttons):
        from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

        return ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text=button["text"]) for button in row] for row in buttons],
            is_persistent=True, resize_keyboard=True, input_field_placeholder="Link, kelime ya da bir düğme…",
        )
    from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

    rows = []
    for row in buttons:
        built = []
        for button in row:
            extra = {"style": button["style"]} if button.get("style") in STYLES else {}
            if "url" in button:
                built.append(InlineKeyboardButton(text=button["text"], url=button["url"], **extra))
            elif "inline" in button:
                built.append(InlineKeyboardButton(text=button["text"], switch_inline_query_current_chat=button["inline"], **extra))
            elif "copy" in button:
                built.append(InlineKeyboardButton(text=button["text"], copy_text=CopyTextButton(text=button["copy"]), **extra))
            else:
                built.append(InlineKeyboardButton(text=button["text"], callback_data=button["data"], **extra))
        rows.append(built)
    return InlineKeyboardMarkup(inline_keyboard=rows)
