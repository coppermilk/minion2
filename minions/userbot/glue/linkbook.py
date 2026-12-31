# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""What the link keeper has to ask the network about, remembered.

Two questions ``core/shortlinks`` cannot answer offline:

* where a TikTok share link (``vt.tiktok.com``, ``vm.tiktok.com``) leads --
  it names no video, so its redirect is followed once and kept in
  ``share-links.json``;
* whether a short address leads anywhere -- the shortener knows the videos
  of the site's feeds and those somebody added; for any other one (a
  collab on another account, a video minutes old) it answers 404, and a
  long link that works beats a short one that does not.

A question without an answer is asked again after ``RETRY_SEC``. The
scheduler compares texts through the same book, so a share link shortened
in the queue is still the site's own text to it.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING

from minion_core.adapters import feed as feeds
from minion_core.kernel import atomic_write
from minions.userbot.core import relink
from minions.userbot.core import shortlinks

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable
    from collections.abc import Iterable
    from pathlib import Path

BOOK_FILE = 'share-links.json'
RETRY_SEC = 1800.0
HOPS = 3
"""Redirects followed from a share link, all within tiktok.com."""


async def look(url: str) -> str:
    """Return where ``url`` redirects, off the event loop; '' = nowhere."""
    return await asyncio.to_thread(feeds.location, url)


@dataclass
class LinkBook:
    """Share links and the videos behind them; short addresses that work."""

    path: Path
    domain: str
    look: Callable[[str], Awaitable[str]] = look
    videos: dict[str, str] = field(default_factory=dict)
    # In memory: a restart asks again.
    alive: set[str] = field(default_factory=set)
    asked: dict[str, float] = field(default_factory=dict)

    def load(self) -> None:
        """Read the known share links; an unreadable file knows none."""
        try:
            raw = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
            self.videos = {str(k): str(v) for k, v in raw.items()}

    def full(self, url: str) -> str:
        """Return the video behind a known share link, else ``url``."""
        return shortlinks.expand(url, self.videos)

    def canonical(self, text: str) -> str:
        """Return a text as it is compared: its video links shortened."""
        return relink.canonical(text, self.domain, self.videos)

    async def learn(self, urls: Iterable[str], now: float) -> None:
        """Ask about every address not answered yet."""
        for url in urls:
            key = shortlinks.share_key(url)
            if key and key not in self.videos and self._due(key, now):
                await self._follow(key)
            short = relink.rewrite(self.full(url), self.domain)
            if (
                short
                and short not in self.alive
                and self._due(short, now)
                and await self.look(short)
            ):
                self.alive.add(short)

    def _due(self, what: str, now: float) -> bool:
        """Whether to ask now; the time of asking is noted."""
        last = self.asked.get(what)
        if last is not None and now - last < RETRY_SEC:
            return False
        self.asked[what] = now
        return True

    async def _follow(self, key: str) -> None:
        """Follow a share link to its video and remember it."""
        url = f'https://{key}/'
        for _ in range(HOPS):
            url = await self.look(url)
            if not shortlinks.is_tiktok(url):
                return
            if shortlinks.source_of(url):
                self.videos[key] = url.partition('?')[0]
                body = json.dumps(self.videos, indent=2, sort_keys=True)
                atomic_write(self.path, body.encode('utf-8'))
                return
