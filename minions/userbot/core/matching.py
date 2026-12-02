# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Pure text predicates over a comment. Stateless, unit-testable."""

from __future__ import annotations

_LINK_MARKERS = ('http://', 'https://', 't.me/', 'www.')


def needs_human(text: str, words: tuple[str, ...]) -> bool:
    """Whether a comment wants a real reply, not an auto sticker.

    A question, a link, or business/outreach wording is exactly where a canned
    reaction STICKER (a message-shaped reply) reads as a non-sequitur. The
    caller
    uses this to downgrade such comments to a plain REACTION (safe on anything)
    instead. It never blocks the reaction -- it only keeps message-stickers off
    comments a human would actually answer. This is the one light content gate;
    the engine is otherwise content-agnostic. ``words`` (from the JSON) carries
    the business terms and any non-ASCII marks.
    """
    low = text.lower()
    if '?' in text:
        return True
    if any(u in low for u in _LINK_MARKERS):
        return True
    return any(w in low for w in words)
