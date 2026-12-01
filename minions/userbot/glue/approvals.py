# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The poster's way to the site's review: a file out, a public feed in.

No token and no board (daetotyoma.com task 404). The drafts that wait go
into ``outbox/post-drafts.json``; nas-update relays it to the site, where
the approver answers. The answers are read from the public feed
``review.feed_url``. Every failure is logged here and answered with
None, so the poster waits for its next tick and never reads "the site is
down" as "no".
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from minion_core.adapters import feed as feeds
from minion_core.kernel import atomic_write
from minions.userbot.core import review

if TYPE_CHECKING:
    from pathlib import Path

    from minions.userbot.core.review import ReviewParams

log = logging.getLogger('userbot')


@dataclass(frozen=True)
class SiteApprovals:
    """The outbox file the site reads and the feed it answers in."""

    params: ReviewParams
    outbox: Path  # outbox/ of the profile's state dir

    def write(self, body: dict[str, object]) -> None:
        """Rewrite the drafts file (nas-update relays it when it changes)."""
        data = json.dumps(body, ensure_ascii=False, indent=1)
        atomic_write(self.outbox / review.OUTBOX_FILE, data.encode('utf-8'))

    def published(self) -> list[review.Published]:
        """Return the published records the last file carried, if any.

        They live only in the file: after a restart the site keeps
        showing what went out, without a register of their own.
        """
        try:
            raw = (self.outbox / review.OUTBOX_FILE).read_text('utf-8')
            items = json.loads(raw).get('published')
        except (OSError, ValueError, AttributeError):
            return []
        if not isinstance(items, list):
            return []
        return [
            review.Published(
                str(p['id']),
                tuple(n for n in p['posts'] if isinstance(n, int)),
                str(p.get('at') or ''),
            )
            for p in items
            if isinstance(p, dict)
            and isinstance(p.get('id'), str)
            and isinstance(p.get('posts'), list)
        ]

    async def feed(self) -> review.Feed | None:
        """Read the answers; None (logged) when the feed is not readable."""
        if not self.params.ready:
            log.warning('review: no feed (engines.aggregator.review.feed_url)')
            return None
        try:
            raw = await asyncio.to_thread(feeds.read, self.params.feed_url)
            return review.parse_feed(raw)
        except feeds.FeedUnreachableError as exc:
            log.warning('review: %s', exc)
        except ValueError as exc:
            log.warning('review: %s: %s', self.params.feed_url, exc)
        return None
