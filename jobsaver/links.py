"""Telegram link helpers shared by the CLI and the web UI."""

from __future__ import annotations

from urllib.parse import urlparse

TELEGRAM_HOSTS = {"t.me", "telegram.me", "telegram.dog"}


def telegram_deep_link(link: str | None, chat_id: int, message_id: int) -> str | None:
    """Turn a stored t.me link (or chat/message pair) into a ``tg://`` deep link.

    Public channel post:  ``tg://resolve?domain=<username>&post=<message_id>``
    Private channel post: ``tg://privatepost?channel=<internal_id>&post=<message_id>``

    Telegram Desktop opens these straight at the post.  ``None`` means we could
    not build a link (no stored link and no usable chat id).
    """
    if link:
        parsed = urlparse(link)
        if parsed.netloc.lower() in TELEGRAM_HOSTS:
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) >= 3 and parts[0].lower() == "c":
                return f"tg://privatepost?channel={parts[1]}&post={parts[2]}"
            if len(parts) >= 2:
                return f"tg://resolve?domain={parts[0]}&post={parts[1]}"

    # Fall back to the stored (chat_id, message_id) when there is no link.
    raw = str(chat_id)
    if raw.startswith("-100"):
        return f"tg://privatepost?channel={raw[4:]}&post={message_id}"
    if raw.startswith("-"):
        return f"tg://openmessage?chat_id={raw}&message_id={message_id}"
    return None
