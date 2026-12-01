# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The site review's pure rules (core/review) and its file and feed."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import pytest

from minion_core.adapters import feed as feeds
from minions.userbot.core import review
from minions.userbot.core.models import Draft
from minions.userbot.core.models import Group
from minions.userbot.core.models import Item
from minions.userbot.glue import approvals

if TYPE_CHECKING:
    from pathlib import Path

# A post as the poster renders it: blank lines and a trailing space are
# part of the text the approver reads and the feed hands back.
TEXT = 'Sketch  \n\n\u25b6 watch\n'
URL = 'https://site.example/post-approvals.json'


def _draft(draft_id: int = 1764600000, text: str = TEXT) -> Draft:
    """Return a draft of 'Sketch' from source messages 3 and 7."""
    items = {
        'tiktok': Item(
            'tiktok', 'tiktok', 'Sketch', 'https://t.example/1', '', '30', 3
        ),
        'youtube': Item(
            'youtube', 'youtube', 'Sketch', 'ftp://bad', '', '30', 7
        ),
    }
    group = Group(title='Sketch', msg_ids={7, 3}, items=items)
    return Draft(draft_id, group, text, (), 'https://i.example/c.jpg')


def _feed(approved: dict[str, str], declined: list[str]) -> str:
    """Return the site's /post-approvals.json for these answers."""
    return json.dumps(
        {
            'version': 1,
            'generated_at': '2026-12-01T17:00:00Z',
            'approved': [
                {'id': k, 'text': t, 'at': 'x'} for k, t in approved.items()
            ],
            'declined': declined,
        }
    )


def test_the_key_is_the_first_message_and_the_draft_number() -> None:
    """A newer draft of the same video has a new key."""
    assert review.key_of(_draft()) == '3-1764600000'
    assert review.key_of(_draft(1764600001)) != review.key_of(_draft())


def test_a_draft_number_never_repeats() -> None:
    """Two drafts in one second still get two numbers."""
    now = 1764600000.7
    assert review.next_draft_id(now, []) == int(now)
    assert review.next_draft_id(now, [int(now)]) == int(now) + 1
    late = 9_999_999_999
    assert review.next_draft_id(now, [late]) == late + 1


@pytest.mark.parametrize(
    ('approved', 'declined', 'expected'),
    [
        ({'3-1764600000': TEXT}, [], review.YES),
        ({'3-1764600000': TEXT.strip()}, [], review.MISMATCH),
        ({'3-1764600000': 'other'}, [], review.MISMATCH),
        ({}, ['3-1764600000'], review.NO),
        ({'3-1': TEXT}, ['3-2'], review.WAIT),
        ({}, [], review.WAIT),
    ],
)
def test_only_a_yes_to_this_very_text_publishes(
    approved: dict[str, str], declined: list[str], expected: str
) -> None:
    """Yes needs the key AND the text, character for character."""
    feed = review.parse_feed(_feed(approved, declined))
    assert review.verdict(feed, _draft()) == expected


@pytest.mark.parametrize(
    'raw', ['[]', '{"version": 2}', '{"approved": []}', 'not json']
)
def test_a_feed_that_is_not_the_sites_is_refused(raw: str) -> None:
    """A wrong document is an error, never "nothing approved"."""
    with pytest.raises(ValueError, match=r'.'):
        review.parse_feed(raw)


def test_the_outbox_carries_the_post_exactly_and_only_https() -> None:
    """Text as is; links and cover only over https, as the site accepts."""
    published = [review.Published('1-1', (812,), '2026-12-01T10:00:00Z')]
    body, left = review.outbox_body([_draft()], published, 'now')
    assert left == []
    assert body == {
        'v': 1,
        'generated_at': 'now',
        'drafts': [
            {
                'id': '3-1764600000',
                'title': 'Sketch',
                'text': TEXT,
                'links': {'tiktok': 'https://t.example/1'},
                'thumb': 'https://i.example/c.jpg',
            }
        ],
        'published': [
            {'id': '1-1', 'posts': [812], 'at': '2026-12-01T10:00:00Z'}
        ],
    }


def test_drafts_over_the_sites_limits_wait_oldest_first() -> None:
    """Count, text and body limits: the newest wait for room, named."""
    many = [_draft(n) for n in range(1, review.DRAFTS_CAP + 3)]
    body, left = review.outbox_body(many, [], 'now')
    assert len(body['drafts']) == review.DRAFTS_CAP  # type: ignore[arg-type]
    assert left == ['3-11', '3-12']
    too_long = _draft(5, 'x' * (review.TEXT_LIMIT + 1))
    _, left = review.outbox_body([_draft(1), too_long], [], 'now')
    assert left == ['3-5']
    big = [_draft(n, 'y' * 4000) for n in range(1, 6)]
    body, left = review.outbox_body(big, [], 'now')
    assert review.js_length(body) <= review.BODY_LIMIT
    assert left == ['3-4', '3-5']


def test_the_body_is_counted_as_the_site_counts_it() -> None:
    """UTF-16 units: an emoji outside the BMP is two."""
    assert review.js_length({'t': '\U0001f600'}) == len('{"t":""}') + 2


def test_the_file_and_its_published_records_survive(tmp_path: Path) -> None:
    """The outbox file is written whole and its records read back."""
    site = approvals.SiteApprovals(review.ReviewParams(URL), tmp_path)
    published = [review.Published('3-1', (901, 902), 'at')]
    body, _ = review.outbox_body([_draft()], published, 'now')
    site.write(body)
    raw = (tmp_path / review.OUTBOX_FILE).read_text('utf-8')
    assert json.loads(raw) == body
    assert site.published() == published
    (tmp_path / review.OUTBOX_FILE).write_text('broken', 'utf-8')
    assert site.published() == []


def test_an_unreadable_feed_decides_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Down, refused or not the feed: None, so the drafts wait."""
    site = approvals.SiteApprovals(review.ReviewParams(URL), tmp_path)

    def down(url: str) -> str:
        raise feeds.FeedUnreachableError(url)

    monkeypatch.setattr(feeds, 'read', down)
    assert asyncio.run(site.feed()) is None
    monkeypatch.setattr(feeds, 'read', lambda _url: '{"version": 2}')
    assert asyncio.run(site.feed()) is None
    monkeypatch.setattr(feeds, 'read', lambda _url: _feed({'3-1': TEXT}, []))
    got = asyncio.run(site.feed())
    assert got is not None
    assert got.approved == {'3-1': TEXT}
    no_url = approvals.SiteApprovals(review.ReviewParams(), tmp_path)
    assert asyncio.run(no_url.feed()) is None
