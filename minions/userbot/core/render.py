# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Render the /emojis catalog message and the report's small pieces.

Pure functions over the models and ``premium_emoji``; no client, no
state. The channel post itself is not rendered here: the site composes
it and ``core/siteposts`` turns its text into a message.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING

from minions.userbot.core.runtime import fmt_span
from minions.userbot.engines.premium_emoji import RichText

if TYPE_CHECKING:
    from collections.abc import Mapping

    from minions.userbot.core.models import Consts
    from minions.userbot.core.models import Emoji
    from minions.userbot.core.state import Actor
    from minions.userbot.engines.premium_emoji import PremiumMessage

# The order emoji types are grouped in for the /emojis catalog message.
_EMOJI_ORDER = ('love', 'lead', 'arrow', 'platform', 'reaction', 'like')


def name(actor: Actor) -> str:
    """Return how to CALL a peer: '@handle', '"Title"', or ''.

    Empty when we have never resolved them, which the caller turns into
    whatever it shows for a stranger -- usually the bare id.
    """
    if actor.username:
        return f'@{actor.username}'
    title = actor.title or f'{actor.first_name} {actor.last_name}'.strip()
    return f'"{title}"' if title else ''


def tagged(actor: Actor) -> str:
    """Return a peer's name WITH the raw id: '@handle (-1001234)'.

    Two forms exist because two readers want different halves. The routing
    section is read to CONFIGURE chats, where the id is the useful part; a
    list of people is read to recognise them, where it is noise. The name
    used to be STORED in this form and the people-list stripped the id back
    off by exact suffix -- one composer and one decomposer, disagreeing by
    construction. Now storage keeps fields and each reader composes what it
    needs.
    """
    got = name(actor)
    return f'{got} ({actor.peer_id})' if got else str(actor.peer_id)


@dataclass(frozen=True)
class Glyphs:
    """The report's wording that a service needs to render its own rows.

    The report's icons live in the constants JSON, so a service that renders
    a row of it (the queued reactions) is handed just these rather than the
    whole Consts -- it has no other business with the report's wording.

    ``units`` are the operator's letters for a duration, keyed by the ASCII
    unit ``fmt_span`` returns. They ride along because a queued row carries
    an eta, and a service formatting its own would be a second place that
    decides how long "17h" is written -- which is exactly the drift this
    bag exists to prevent for the bullet and the arrow.
    """

    bullet: str = '-'
    arrow: str = '->'
    units: Mapping[str, str] = field(default_factory=dict)

    def span(self, seconds: float) -> str:
        """Return a duration the one way the report writes one: '17h', '3d'.

        One unit, the coarsest that fits: the second one never changed a
        decision and made the same number read three ways across a report.
        """
        count, unit = fmt_span(seconds)
        return f'{count}{self.units.get(unit) or unit}'


def trim(title: str, width: int = 40) -> str:
    """Return a one-line, length-capped title for a report row."""
    flat = ' '.join(title.split())
    return flat if len(flat) <= width else flat[: width - 1] + '~'


def emoji_markup(emoji_id: str, fallback: str) -> str:
    """One `<tg-emoji>` tag so /status renders the real premium emoji.

    ``build_premium_message`` turns this into the custom-emoji entity (the
    fallback glyph shows for non-premium viewers).
    """
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


def _catalog_suffix(entry: Emoji) -> str:
    """Return the trailing id + platform / reaction tags for one entry."""
    parts = [entry.id or '?']
    if entry.name:
        parts.append(entry.name)
    if entry.tags:
        parts.append('[' + ','.join(entry.tags) + ']')
    return ' '.join(parts)


def render_constants(consts: Consts) -> PremiumMessage:
    """Render the whole unified emoji array for /emojis, grouped by type."""
    rich = RichText()
    rich.text(f'Premium emoji ({len(consts.emoji_all)})\n\n')
    by_type: dict[str, list[Emoji]] = {}
    for entry in consts.emoji_all:
        by_type.setdefault(entry.kind or 'other', []).append(entry)
    extra = [t for t in by_type if t not in _EMOJI_ORDER]
    for etype in (*_EMOJI_ORDER, *extra):
        items = by_type.get(etype)
        if not items:
            continue
        rich.text(f'{etype} ({len(items)}):\n')
        for entry in items:
            rich.emoji(entry).text(' ' + _catalog_suffix(entry) + '\n')
        rich.text('\n')
    return rich.build()
