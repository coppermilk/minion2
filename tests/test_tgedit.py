# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The channel editor: parse, dry-run, limits, never-touch, apply, check.

Pure logic (core/tgedit), the worker over a fake account and a fake site
feed (glue/tgedit), and the dry check over a ``telegram`` snapshot
(dev/tgedit_check). The dry run is the heart of it: ``old`` that
matches the post's current text is applied, anything else is skipped and
said so.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Self
from typing import cast

import pytest

from minion_core.adapters import feed as feeds
from minion_core.adapters import userchat
from minions.userbot.core import config
from minions.userbot.core import relink
from minions.userbot.core import tgedit
from minions.userbot.dev import tgedit_check
from minions.userbot.glue import tgedit as worker
from tests.conftest import install_telethon_stub

CHAT = 't.me/da_eto_tyoma_chat'
WATCH = 'Watch'
GUARD = tgedit.Guard(urls=(CHAT,), link_texts=(WATCH,))
AUTHOR = 'audience-head'
CHANNEL = -100
NOW = 1_800_000_000.0
PACKAGE = '475-cleanup'
PAUSE = 10.0
CAT = '5359648353913167803'
"""A premium-emoji id the catalog knows (the first of the constants)."""
STRANGER = '1'
"""An id no catalog carries."""
FIRE = chr(0x1F525)
"""A non-BMP glyph: one character, two UTF-16 units."""
CONSTANT_EMOJI = (('love', CAT, FIRE),)
GUARD_EMOJI = tgedit.Guard(
    urls=(CHAT,), link_texts=(WATCH,), emoji=frozenset({CAT})
)
EMPTY = tgedit.Outcome(tgedit.Item(1, tgedit.EDIT, 'x'), tgedit.DRY_OK)


def _pkg(items: object, **over: object) -> dict[str, object]:
    """Return a package; ``over`` replaces top-level keys."""
    body = {'id': PACKAGE, 'author': AUTHOR, 'why': 'clean up', 'edits': items}
    return {**body, **over}


def _feed(*packages: object, **over: object) -> str:
    """Return the site feed's text; ``over`` replaces top-level keys."""
    rules = {'max_deletes': 15, 'min_pause_sec': 10, 'apply_once': True}
    body = {'version': 1, 'rules': rules, 'packages': list(packages)}
    return json.dumps({**body, **over})


def _parse(items: object, **over: object) -> tgedit.Package:
    """Parse one package with id PACKAGE."""
    return tgedit.parse(_pkg(items, **over))


Ent = tuple[int, int, str, str]
"""An entity: offset, length, kind, address ('' for a non-link)."""


def _post(text: str, *ents: Ent) -> tgedit.Post:
    """Return a pure post (id 7) with these entities."""
    return tgedit.Post(
        7,
        text,
        tuple((o, n) for o, n, _, _ in ents),
        tuple(kind for _, _, kind, _ in ents),
        tuple((i, url) for i, (_, _, _, url) in enumerate(ents) if url),
    )


def _edit(old: str, new: str = '') -> tgedit.Item:
    """Return an edit of post 7."""
    return tgedit.Item(7, tgedit.EDIT, old, new)


def _link(old: str, new: str) -> tgedit.Item:
    """Return a link change on post 7."""
    return tgedit.Item(7, tgedit.LINK, old, new)


def _status(plan: tgedit.PostPlan) -> list[tuple[str, str]]:
    """Return each outcome's (status, reason)."""
    return [(one.status, one.reason) for one in plan.outcomes]


# -------------------------------------------------------------- parsing


def test_a_package_block_parses_into_items() -> None:
    """Every action of the protocol reads; post 0 is the channel."""
    package = _parse(
        [
            {'post': 0, 'action': 'desc', 'new': '\nfor brands'},
            {'post': 0, 'action': 'pin_new', 'new': 'hello'},
            {'post': 1142, 'action': 'delete'},
            {'post': 1006, 'action': 'delete', 'only_if_empty': True},
            {'post': 944, 'action': 'edit', 'old': 'a', 'new': 'b'},
            {'post': 944, 'action': 'link', 'old': 'u', 'new': 'v'},
        ]
    )
    items = package.items
    assert (package.id, package.author, package.why) == (
        PACKAGE,
        AUTHOR,
        'clean up',
    )
    assert [one.action for one in items] == [
        'desc',
        'pin_new',
        'delete',
        'delete',
        'edit',
        'link',
    ]
    assert items[3].only_if_empty
    assert not items[2].only_if_empty


_DEL = [{'post': 1, 'action': 'delete'}]


@pytest.mark.parametrize(
    ('raw', 'says'),
    [
        (_pkg(_DEL, extra=1), 'unknown key'),
        (_pkg([]), 'non-empty list'),
        (_pkg(_DEL, author=' '), 'author'),
        (_pkg(_DEL, why='a\nb'), 'one line'),
        (_pkg([{'post': 1, 'action': 'move'}]), "action 'move'"),
        (_pkg([{'post': 1, 'action': 'delete', 'x': 1}]), 'edit 1: unknown'),
        (_pkg([{'post': 5, 'action': 'desc', 'new': 'x'}]), 'needs post 0'),
        (_pkg([{'post': 0, 'action': 'edit', 'old': 'x'}]), 'needs post >0'),
        (_pkg([{'post': 1, 'action': 'edit'}]), 'non-empty old/new'),
        (_pkg([{'post': -1, 'action': 'delete'}]), 'whole number'),
        (_pkg([{'post': True, 'action': 'delete'}]), 'whole number'),
    ],
)
def test_a_broken_package_is_refused_whole(
    raw: dict[str, object], says: str
) -> None:
    """A typo stops the package before anything is touched."""
    with pytest.raises(tgedit.PackageError, match=None) as caught:
        tgedit.parse(raw)
    assert says in str(caught.value)
    assert str(caught.value).startswith(PACKAGE)


def test_a_package_is_an_object() -> None:
    """A list where a package should be is refused."""
    with pytest.raises(tgedit.PackageError, match='JSON object'):
        tgedit.parse([])


@pytest.mark.parametrize(
    'name', ['cleanup', '475', '475-Cleanup', '475-', 475, None]
)
def test_a_package_id_is_a_number_dash_word(name: object) -> None:
    """The id is what ``tgedit.json`` remembers."""
    with pytest.raises(tgedit.PackageError, match='<number>-<word>'):
        tgedit.parse(_pkg(_DEL, id=name))


def test_fifteen_deletions_pass_sixteen_refuse_the_package() -> None:
    """At most 15 deletions a package; the config may not raise that."""
    fifteen = tuple(tgedit.Item(n, tgedit.DELETE) for n in range(1, 16))
    tgedit.check_limits(fifteen, 15)
    sixteen = (*fifteen, tgedit.Item(99, tgedit.DELETE))
    with pytest.raises(tgedit.PackageError, match='16 deletions'):
        tgedit.check_limits(sixteen, 99)


# ----------------------------------------------------------------- feed


def test_a_good_feed_reads_its_packages_in_order() -> None:
    """The site's feed: version 1, its rules, every package."""
    feed = tgedit.parse_feed(_feed(_pkg(_DEL), _pkg(_DEL, id='476-pin')))
    assert [one.id for one in feed.packages] == [PACKAGE, '476-pin']
    assert feed.rules == tgedit.Rules(15, 10.0)


def test_an_empty_feed_has_nothing_to_do() -> None:
    """No packages is a feed, not an error."""
    assert tgedit.parse_feed(_feed()).packages == ()


@pytest.mark.parametrize(
    ('text', 'says'),
    [
        ('{"version": ', 'does not parse'),
        ('<html>busy</html>', 'does not parse'),
        ('[]', 'not a JSON object'),
        (_feed(version=2), 'version 2'),
        (_feed(version='1'), "version '1'"),
        (_feed(version=True), 'version True'),
        (json.dumps({'packages': []}), 'version None'),
        (_feed(packages={}), 'no packages list'),
        (_feed(_pkg(_DEL), _pkg(_DEL)), 'more than once'),
        (_feed(_pkg(_DEL), _pkg([], id='476-x')), '476-x: edits'),
        (_feed(rules=[]), 'rules are not an object'),
        (_feed(rules={'max_deletes': 'all'}), 'max_deletes'),
        (_feed(rules={'min_pause_sec': None}), 'min_pause_sec'),
    ],
)
def test_a_broken_feed_is_refused_whole(text: str, says: str) -> None:
    """Broken, of another version, a bad package or one id twice: none."""
    with pytest.raises(tgedit.FeedError) as caught:
        tgedit.parse_feed(text)
    assert says in str(caught.value)


def test_the_feed_rules_only_tighten_ours() -> None:
    """The stricter of the feed and the engine; never past the hard ones."""
    strict = tgedit.Rules(max_deletes=3, min_pause_sec=30)
    assert strict.tighten(15, 10) == tgedit.Rules(3, 30.0)
    loose = tgedit.Rules(max_deletes=99, min_pause_sec=0)
    assert loose.tighten(15, 10) == tgedit.Rules(15, 10.0)
    assert loose.tighten(99, 1) == tgedit.Rules(15, 10.0)
    assert tgedit.Rules(-5).tighten(15, 10).max_deletes == 0
    rules = tgedit.parse_feed(_feed(rules={})).rules
    assert rules == tgedit.Rules()


# -------------------------------------------------------------- dry run


def test_an_exact_fragment_is_replaced_and_formatting_moves_with_it() -> None:
    """``old`` matched once: replaced; a bold span after it shifts."""
    post = _post(
        'aaa bad word. tail \U0001f929',
        (14, 4, 'other', ''),
        (19, 2, tgedit.EMOJI, ''),
    )
    plan = tgedit.plan_post(post, (_edit('bad word.', 'ok.'),), GUARD)
    assert _status(plan) == [(tgedit.DRY_OK, '')]
    assert plan.text == 'aaa ok. tail \U0001f929'
    assert plan.spans == ((8, 4), (13, 2))


def test_two_fragments_of_one_post_both_land_in_order() -> None:
    """The second item runs on the text the first one left."""
    post = _post('one two three \U0001f929', (14, 2, tgedit.EMOJI, ''))
    plan = tgedit.plan_post(
        post, (_edit('one ', ''), _edit('three', '3')), GUARD
    )
    assert plan.text == 'two 3 \U0001f929'
    assert plan.changes


@pytest.mark.parametrize(
    ('old', 'reason'),
    [
        ('missing', tgedit.NOT_FOUND),
        ('ab', tgedit.AMBIGUOUS),
        ('Ab', tgedit.NOT_FOUND),  # character for character, case included
    ],
)
def test_old_must_match_the_current_text_exactly_once(
    old: str, reason: str
) -> None:
    """No match, or two, is a skip -- never a guess."""
    plan = tgedit.plan_post(_post('ab ab'), (_edit(old, 'x'),), GUARD)
    assert _status(plan) == [(tgedit.SKIPPED, reason)]
    assert not plan.changes


def test_a_fragment_cutting_across_formatting_is_skipped() -> None:
    """A cut over an entity's edge would move bold onto other letters."""
    post = _post('hello world', (3, 5, 'other', ''))
    plan = tgedit.plan_post(post, (_edit('llo w', ''),), GUARD)
    assert _status(plan) == [(tgedit.SKIPPED, tgedit.FORMATTING)]


def test_premium_emoji_are_never_touched() -> None:
    """A fragment over a custom emoji is protected (the watch buttons)."""
    post = _post('x \U0001f929 Watch', (2, 2, tgedit.EMOJI, ''))
    plan = tgedit.plan_post(post, (_edit('\U0001f929', '*'),), GUARD)
    assert _status(plan) == [(tgedit.SKIPPED, tgedit.PROTECTED)]


def test_the_chat_address_is_never_touched() -> None:
    """Neither an edit nor a link change may name the chat."""
    post = _post(f'come {CHAT}', (5, len(CHAT), relink.VISIBLE, CHAT))
    items = (_edit(CHAT, 'gone'), _link(CHAT, 'https://x'))
    plan = tgedit.plan_post(post, items, GUARD)
    assert _status(plan) == [(tgedit.SKIPPED, tgedit.PROTECTED)] * 2


def test_a_hidden_link_changes_only_its_address() -> None:
    """Every link with that address moves; the text stays."""
    old, new = 'https://youtube.com/@a', 'https://youtube.daetotyoma.com/x'
    post = _post(
        'on YT and me', (3, 2, relink.HIDDEN, old), (10, 2, relink.HIDDEN, old)
    )
    plan = tgedit.plan_post(post, (_link(old, new),), GUARD)
    assert _status(plan) == [(tgedit.DRY_OK, '')]
    assert plan.urls == {0: new, 1: new}
    assert plan.text == 'on YT and me'


def test_a_link_counts_every_address_it_moves() -> None:
    """Two links with the same ``old`` (post 1045): both move, count 2."""
    old, new = 'https://youtube.com/@a', 'https://youtube.daetotyoma.com/x'
    post = _post(
        'on YT and me', (3, 2, relink.HIDDEN, old), (10, 2, relink.HIDDEN, old)
    )
    plan = tgedit.plan_post(post, (_link(old, new),), GUARD)
    assert [one.count for one in plan.outcomes] == [2]
    applied = worker._landed(plan.outcomes, landed=True)
    assert [(one.status, one.count) for one in applied] == [
        (tgedit.APPLIED, 2)
    ]


def test_a_visible_link_changes_its_text_too() -> None:
    """A url entity IS its text: the text is replaced, the span grows."""
    old, new = (
        'https://vm.tiktok.com/Z/',
        'https://tiktok.daetotyoma.com/a94edx5',
    )
    post = _post(f'see {old}', (4, len(old), relink.VISIBLE, old))
    plan = tgedit.plan_post(post, (_link(old, new),), GUARD)
    assert plan.text == f'see {new}'
    assert plan.spans == ((4, len(new)),)


def test_a_watch_link_is_never_readdressed() -> None:
    """A link whose words are a protected label stays as it is."""
    url = 'https://tiktok.com/v/1'
    post = _post('Watch', (0, 5, relink.HIDDEN, url))
    plan = tgedit.plan_post(post, (_link(url, 'https://x'),), GUARD)
    assert _status(plan) == [(tgedit.SKIPPED, tgedit.PROTECTED)]


def test_a_link_that_is_not_there_is_skipped() -> None:
    """A link's ``old`` must be the address of one of its links."""
    post = _post('x', (0, 1, relink.HIDDEN, 'https://a'))
    plan = tgedit.plan_post(post, (_link('https://b', 'https://c'),), GUARD)
    assert _status(plan) == [(tgedit.SKIPPED, tgedit.NOT_FOUND)]


def test_deletions_check_the_post_first() -> None:
    """Missing, non-empty under only_if_empty, chat inside, or contradicted."""
    gone = tgedit.Item(7, tgedit.DELETE)
    empty_only = tgedit.Item(7, tgedit.DELETE, only_if_empty=True)
    assert tgedit.plan_post(_post('bye'), (gone,), GUARD).delete
    assert _status(tgedit.plan_post(None, (gone,), GUARD)) == [
        (tgedit.SKIPPED, tgedit.NO_POST)
    ]
    assert _status(tgedit.plan_post(_post('x'), (empty_only,), GUARD)) == [
        (tgedit.SKIPPED, tgedit.NOT_EMPTY)
    ]
    assert tgedit.plan_post(_post(''), (empty_only,), GUARD).delete
    assert _status(tgedit.plan_post(_post(CHAT), (gone,), GUARD)) == [
        (tgedit.SKIPPED, tgedit.PROTECTED)
    ]
    both = tgedit.plan_post(_post('x'), (gone, _edit('x', 'y')), GUARD)
    assert {one.reason for one in both.outcomes} == {tgedit.CONFLICT}


def test_a_description_append_never_passes_the_emoji_rule() -> None:
    """The about is plain text, so no append carries a premium emoji.

    The reasons before the rule still say what else is wrong: already
    there, or over 255 characters.
    """
    item = tgedit.Item(0, tgedit.DESC, new='\nfor brands')
    assert tgedit.plan_about('about', item, GUARD) == (
        '',
        tgedit.NO_PREMIUM_EMOJI,
    )
    assert tgedit.plan_about('about\nfor brands', item, GUARD)[1] == (
        tgedit.ALREADY
    )
    long = 'x' * tgedit.ABOUT_LIMIT
    assert tgedit.plan_about(long, item, GUARD)[1] == tgedit.TOO_LONG


def test_a_new_pin_goes_out_once() -> None:
    """The same text already among the newest posts is not posted again."""
    item = tgedit.Item(0, tgedit.PIN_NEW, new=f'for brands {_tag(CAT)}')
    assert tgedit.plan_pin(['other'], item, GUARD_EMOJI) == ''
    assert tgedit.plan_pin([f'for brands {FIRE} '], item, GUARD_EMOJI) == (
        tgedit.ALREADY
    )


def test_the_report_names_each_post_and_its_outcome() -> None:
    """``post N . action -> outcome (reason)``, labels from the config."""
    lines = tgedit.report(
        [
            tgedit.Outcome(_edit('x'), tgedit.APPLIED),
            tgedit.Outcome(_edit('y'), tgedit.SKIPPED, tgedit.NOT_FOUND),
        ],
        {'skipped': 'SKIP'},
    )
    assert lines == [
        'post 7 . edit -> applied',
        'post 7 . edit -> SKIP (not_found)',
    ]


def test_the_report_says_how_many_links_one_item_moved() -> None:
    """One replacement says nothing extra; two or more say the number."""
    item = _link('https://a', 'https://b')
    lines = tgedit.report(
        [
            tgedit.Outcome(item, tgedit.APPLIED, count=2),
            tgedit.Outcome(item, tgedit.APPLIED),
        ],
        {'replaced': 'N'},
    )
    assert lines == [
        'post 7 . link -> applied, N 2',
        'post 7 . link -> applied',
    ]


# ------------------------------------------- premium emoji in new text

BUNNY = chr(0x1F430)
"""A second non-BMP glyph, so two glyphs never make a fragment ambiguous."""


def _tag(ident: str, glyph: str = FIRE) -> str:
    """Return one ``<tg-emoji>`` tag."""
    return f'<tg-emoji emoji-id="{ident}">{glyph}</tg-emoji>'


def _units16(text: str) -> int:
    """Length of ``text`` in UTF-16 units, as the test counts it."""
    return len(text.encode('utf-16-le')) // 2


def test_an_edit_turns_a_tag_into_a_premium_emoji_over_its_glyph() -> None:
    """The glyph lands in the text, the entity over it in UTF-16 units."""
    post = _post(f'{FIRE} hi there')
    plan = tgedit.plan_post(
        post, (_edit('there', f'{_tag(CAT, BUNNY)} there'),), GUARD_EMOJI
    )
    assert plan.outcomes[0].status == tgedit.DRY_OK
    assert plan.text == f'{FIRE} hi {BUNNY} there'
    assert plan.emoji == ((_units16(f'{FIRE} hi '), 2, CAT),)


def test_an_id_outside_the_catalog_skips_the_edit() -> None:
    """An unknown id is never sent: not as an entity, not as a glyph."""
    plan = tgedit.plan_post(
        _post('hi there'), (_edit('there', _tag(STRANGER)),), GUARD_EMOJI
    )
    assert plan.outcomes[0].reason == tgedit.UNKNOWN_EMOJI
    assert not plan.changes
    assert plan.text == 'hi there'


@pytest.mark.parametrize(
    'new',
    [
        f'<tg-emoji emoji-id="{CAT}">{FIRE}',
        f'<tg-emoji>{FIRE}</tg-emoji>',
        f'<tg-emoji emoji-id="{CAT}"></tg-emoji>',
        f"<tg-emoji emoji-id='{CAT}'>{FIRE}</tg-emoji>",
        f'{FIRE}</tg-emoji>',
    ],
    ids=['unclosed', 'no-id', 'no-glyph', 'single-quotes', 'stray-close'],
)
def test_broken_markup_skips_the_edit(new: str) -> None:
    """A tag the reader cannot read is skipped, never sent as raw markup."""
    plan = tgedit.plan_post(
        _post('hi there'), (_edit('there', new),), GUARD_EMOJI
    )
    assert plan.outcomes[0].reason == tgedit.MARKUP
    assert not plan.changes


def test_an_added_emoji_moves_with_later_edits_and_is_then_locked() -> None:
    """Items apply in order: a later fragment shifts it, cannot touch it."""
    items = (
        _edit('end', f'end {_tag(CAT, BUNNY)}'),
        _edit('hi', 'hello'),
        _edit(BUNNY, 'x'),
    )
    plan = tgedit.plan_post(_post('hi, the end'), items, GUARD_EMOJI)
    assert [one.reason for one in plan.outcomes] == ['', '', tgedit.PROTECTED]
    assert plan.text == f'hello, the end {BUNNY}'
    assert plan.emoji == ((len('hello, the end '), 2, CAT),)


def test_a_pin_carries_its_emoji_and_is_compared_without_tags() -> None:
    """pin_new reads the tags; 'already out' compares the plain text."""
    item = tgedit.Item(0, tgedit.PIN_NEW, new=f'new {_tag(CAT)}')
    assert tgedit.plan_pin([], item, GUARD_EMOJI) == ''
    assert tgedit.plan_pin([f'new {FIRE}'], item, GUARD_EMOJI) == (
        tgedit.ALREADY
    )
    stranger = tgedit.Item(0, tgedit.PIN_NEW, new=_tag(STRANGER))
    assert tgedit.plan_pin([], stranger, GUARD_EMOJI) == tgedit.UNKNOWN_EMOJI
    new = tgedit.read_markup(item.new, GUARD_EMOJI.emoji)
    assert new.text == f'new {FIRE}'
    assert [(s.at, s.length, s.ref) for s in new.spans] == [(4, 1, CAT)]


def test_a_description_cannot_carry_premium_emoji() -> None:
    """The about is plain text: a tag there is skipped, not appended raw."""
    item = tgedit.Item(0, tgedit.DESC, new=f' {_tag(CAT)}')
    assert tgedit.plan_about('about', item, GUARD_EMOJI) == ('', tgedit.MARKUP)


@dataclass
class _Glyph:
    """A vendor custom-emoji entity, as the adapter reads and copies it."""

    offset: int
    length: int
    document_id: int


@dataclass
class _Message:
    """A vendor message: text and entities, no media."""

    id: int
    message: str
    entities: list[object]
    date: object = None
    media: object = None


def test_an_edit_keeps_every_premium_emoji_of_the_post() -> None:
    """Three emoji, an edit between them: all three, same ids, same glyphs.

    Through the adapter's own read (``_linked``) and copy (``_reentities``),
    as the engine writes a post, plus one emoji the edit adds.
    """
    install_telethon_stub()
    text = f'{FIRE} one {FIRE} two {FIRE} {WATCH}'
    at = [_units16(text[:i]) for i, c in enumerate(text) if c == FIRE]
    raw = _Message(
        7,
        text,
        [
            _Glyph(o, 2, ident)
            for o, ident in zip(at, (11, 22, 33), strict=True)
        ],
    )
    read = userchat._linked(raw)
    plan = tgedit.plan_post(
        worker.to_post(read),
        (_edit('one', f'number one {_tag(CAT, BUNNY)}'),),
        GUARD_EMOJI,
    )
    assert plan.outcomes[0].status == tgedit.DRY_OK
    edit = userchat.Relinked(plan.text, plan.spans, plan.urls, plan.emoji)
    ents = userchat._reentities(read, edit)
    units = plan.text.encode('utf-16-le')
    shown = [
        units[e.offset * 2 : (e.offset + e.length) * 2].decode('utf-16-le')
        for e in cast('list[_Glyph]', ents)
    ]
    ids = [int(cast('_Glyph', e).document_id) for e in ents]
    assert ids == [11, int(CAT), 22, 33]
    assert shown == [FIRE, BUNNY, FIRE, FIRE]
    assert [e.document_id for e in raw.entities] == [11, 22, 33]  # type: ignore[attr-defined]


# ------------------------------------------------ a link on words

SITE = 'https://tiktok.daetotyoma.com/devochke-tsvety'


def _link_on(old: str, new: str, url: str = SITE) -> tgedit.Item:
    """Return an edit of post 7 that links its new words."""
    return tgedit.Item(7, tgedit.EDIT, old, new, link_to=url)


def test_link_to_reads_only_on_an_edit_with_new_words() -> None:
    """The key is an https address, on an edit that writes words."""
    ok = _parse([{'post': 7, 'action': 'edit', 'old': 'a', 'new': 'b'}])
    assert ok.items[0].link_to == ''
    one = _parse(
        [
            {
                'post': 7,
                'action': 'edit',
                'old': 'a',
                'new': 'a',
                'link_to': SITE,
            }
        ]
    ).items[0]
    assert one.link_to == SITE
    bad = [
        {'post': 7, 'action': 'edit', 'old': 'a', 'new': 'b', 'link_to': 'x'},
        {'post': 7, 'action': 'edit', 'old': 'a', 'new': 'b', 'link_to': 5},
        {
            'post': 7,
            'action': 'edit',
            'old': 'a',
            'new': 'b',
            'link_to': 'http://a.b',
        },
        {
            'post': 7,
            'action': 'edit',
            'old': 'a',
            'new': 'b',
            'link_to': 'https://a.b/ <x>',
        },
        {'post': 7, 'action': 'edit', 'old': 'a', 'link_to': SITE},
        {'post': 7, 'action': 'link', 'old': 'a', 'new': 'b', 'link_to': SITE},
        {'post': 0, 'action': 'pin_new', 'new': 'b', 'link_to': SITE},
    ]
    for edit in bad:
        with pytest.raises(tgedit.PackageError, match=r'link_to'):
            _parse([edit])


def test_an_edit_with_link_to_puts_a_link_over_its_new_words() -> None:
    """The words stay text; one link span (UTF-16) is planned over them."""
    post = _post(f'{FIRE} hi there, friend', (0, 2, 'emoji', ''))
    plan = tgedit.plan_post(post, (_link_on('there', 'TikTok'),), GUARD_EMOJI)
    assert plan.outcomes[0].status == tgedit.DRY_OK
    assert plan.text == f'{FIRE} hi TikTok, friend'
    assert plan.links == ((_units16(f'{FIRE} hi '), 6, SITE),)
    assert plan.urls == {}


def test_a_link_moves_with_later_edits_and_is_never_nested() -> None:
    """A later edit before it shifts it; another link on it is refused."""
    post = _post(f'{FIRE} hi there, friend', (0, 2, 'emoji', ''))
    plan = tgedit.plan_post(
        post,
        (
            _link_on('there', 'TikTok'),
            _edit('hi', 'hello'),
            _link_on('TikTok', 'TikTok', 'https://youtube.daetotyoma.com/x'),
        ),
        GUARD_EMOJI,
    )
    assert _status(plan) == [
        (tgedit.DRY_OK, ''),
        (tgedit.DRY_OK, ''),
        (tgedit.SKIPPED, tgedit.FORMATTING),
    ]
    assert plan.links == ((_units16(f'{FIRE} hello '), 6, SITE),)


def test_two_links_on_two_words_both_land() -> None:
    """Links on separate words of one post are two entities."""
    other = 'https://youtube.daetotyoma.com/x'
    plan = tgedit.plan_post(
        _post(f'{FIRE} see TikTok and YouTube', (0, 2, 'emoji', '')),
        (_link_on('TikTok', 'TikTok'), _link_on('YouTube', 'YouTube', other)),
        GUARD_EMOJI,
    )
    assert _status(plan) == [(tgedit.DRY_OK, '')] * 2
    assert plan.text == f'{FIRE} see TikTok and YouTube'
    assert [(o, n, u) for o, n, u in plan.links] == [
        (_units16(f'{FIRE} see '), 6, SITE),
        (_units16(f'{FIRE} see TikTok and '), 7, other),
    ]


@pytest.mark.parametrize(
    ('post', 'item', 'reason'),
    [
        # words that sit inside or touch a link of the post
        (
            _post(
                f'{FIRE} see here now',
                (0, 2, 'emoji', ''),
                (7, 4, 'text', 'https://a.b/'),
            ),
            _link_on('here', 'here'),
            tgedit.FORMATTING,
        ),
        (
            _post(
                f'{FIRE} see here now',
                (0, 2, 'emoji', ''),
                (7, 4, 'text', 'https://a.b/'),
            ),
            _link_on('see here', 'see here'),
            tgedit.FORMATTING,
        ),
        # a premium emoji inside the linked words
        (
            _post(f'{FIRE} see here', (0, 2, 'emoji', '')),
            _link_on('here', f'here {_tag(CAT)}'),
            tgedit.LINK_EMOJI,
        ),
        # a protected address
        (
            _post(f'{FIRE} see here', (0, 2, 'emoji', '')),
            _link_on('here', 'here', f'https://{CHAT}/x'),
            tgedit.PROTECTED,
        ),
        # an old that is not there once, as for any edit
        (
            _post(f'{FIRE} see here here', (0, 2, 'emoji', '')),
            _link_on('here', 'here'),
            tgedit.AMBIGUOUS,
        ),
        (
            _post(f'{FIRE} see here', (0, 2, 'emoji', '')),
            _link_on('there', 'there'),
            tgedit.NOT_FOUND,
        ),
    ],
)
def test_a_link_that_cannot_be_put_is_skipped(
    post: tgedit.Post, item: tgedit.Item, reason: str
) -> None:
    """Nothing is half done: the item is skipped with its reason."""
    plan = tgedit.plan_post(post, (item,), GUARD_EMOJI)
    assert _status(plan) == [(tgedit.SKIPPED, reason)]
    assert not plan.changes
    assert plan.links == ()


def test_a_link_goes_out_as_a_text_url_entity_not_as_text() -> None:
    """Through the adapter's copy (``_reentities``): an entity, plain words."""
    install_telethon_stub()
    text = f'{FIRE} hi there'
    raw = _Message(7, text, [_Glyph(0, 2, 11)])
    read = userchat._linked(raw)
    plan = tgedit.plan_post(
        worker.to_post(read), (_link_on('there', 'TikTok'),), GUARD_EMOJI
    )
    assert plan.outcomes[0].status == tgedit.DRY_OK
    edit = userchat.Relinked(
        plan.text, plan.spans, plan.urls, plan.emoji, links=plan.links
    )
    ents = userchat._reentities(read, edit)
    assert plan.text == f'{FIRE} hi TikTok'
    assert '<a' not in plan.text
    links = [e for e in ents if getattr(e, 'url', None)]
    assert len(links) == 1
    assert (links[0].offset, links[0].length, links[0].url) == (  # type: ignore[attr-defined]
        _units16(f'{FIRE} hi '),
        6,
        SITE,
    )


# ------------------------------------------- no text without premium emoji


def test_words_written_into_a_bare_post_are_skipped() -> None:
    """A post without premium emoji may not gain words that bring none."""
    plan = tgedit.plan_post(
        _post('hi there'), (_edit('there', 'you'),), GUARD_EMOJI
    )
    assert _status(plan) == [(tgedit.SKIPPED, tgedit.NO_PREMIUM_EMOJI)]
    assert not plan.changes
    assert plan.text == 'hi there'


def test_removing_words_from_a_bare_post_passes() -> None:
    """A removal writes nothing new, so the emoji rule does not stop it."""
    plan = tgedit.plan_post(_post('hi gov there'), (_edit('gov ', ''),), GUARD)
    assert _status(plan) == [(tgedit.DRY_OK, '')]
    assert plan.text == 'hi there'


def test_a_post_with_premium_emoji_takes_a_plain_fix() -> None:
    """Its emoji are locked, so a typo fix leaves the post with them."""
    post = _post('\U0001f929 helo', (0, 2, tgedit.EMOJI, ''))
    plan = tgedit.plan_post(post, (_edit('helo', 'hello'),), GUARD)
    assert _status(plan) == [(tgedit.DRY_OK, '')]


def test_a_new_pin_without_premium_emoji_is_skipped() -> None:
    """A pin is a whole new text: it must carry a tag of the catalog."""
    item = tgedit.Item(0, tgedit.PIN_NEW, new='for brands')
    assert tgedit.plan_pin([], item, GUARD_EMOJI) == tgedit.NO_PREMIUM_EMOJI


# ---------------------------------------------------------- the worker


@dataclass
class _Account:
    """A fake account: posts by id, and a log of every write."""

    posts_by_id: dict[int, userchat.Linked]
    granted: frozenset[str] | None = frozenset(
        {'post', 'edit', 'delete', 'pin', 'info'}
    )
    description: str = 'about'
    unreadable: bool = False
    writes: list[tuple[str, int]] = field(default_factory=list)
    sets: list[userchat.EmojiSet] | None = field(default_factory=list)
    edits: list[userchat.Relinked] = field(default_factory=list)
    sent: list[userchat.Text] = field(default_factory=list)
    dms: list[tuple[str, str]] = field(default_factory=list)

    async def emoji_sets(self) -> list[userchat.EmojiSet] | None:
        """Return the installed custom-emoji sets (None: unreadable)."""
        return self.sets

    async def rights(self, chat: int) -> frozenset[str] | None:
        """Return the granted rights."""
        return self.granted

    async def posts(
        self, chat: int, ids: list[int]
    ) -> dict[int, userchat.Linked] | None:
        """Return the asked posts that exist."""
        if self.unreadable:
            return None
        return {i: self.posts_by_id[i] for i in ids if i in self.posts_by_id}

    async def relink(
        self, chat: int, post: userchat.Linked, edit: userchat.Relinked
    ) -> bool:
        """Record an edit."""
        self.writes.append(('edit', post.id))
        self.edits.append(edit)
        self.posts_by_id[post.id] = userchat.Linked(
            post.id, edit.text, post.date, edit.spans, post.links
        )
        return True

    async def delete(self, chat: int, msg_id: int) -> bool:
        """Record a deletion."""
        self.writes.append(('delete', msg_id))
        return self.posts_by_id.pop(msg_id, None) is not None

    async def about(self, chat: int) -> str | None:
        """Return the description."""
        return self.description

    async def set_about(self, chat: int, about: str) -> bool:
        """Record a description change."""
        self.writes.append(('about', 0))
        self.description = about
        return True

    async def linked(self, chat: int, limit: int) -> list[userchat.Linked]:
        """Return the newest posts."""
        return list(self.posts_by_id.values())[:limit]

    async def send(self, chat: int, text: userchat.Text) -> int:
        """Record a new post."""
        self.writes.append(('send', 900))
        self.sent.append(text)
        self.posts_by_id[900] = userchat.Linked(900, text.body, NOW, (), ())
        return 900

    async def send_dm(self, username: str, text: userchat.Text) -> int:
        """Record a private message."""
        self.writes.append(('dm', 0))
        self.dms.append((username, text.body))
        return 901

    async def pin(self, chat: int, msg_id: int) -> bool:
        """Record a pin."""
        self.writes.append(('pin', msg_id))
        return True

    async def unpin(self, chat: int, msg_id: int) -> bool:
        """Record an unpin."""
        self.writes.append(('unpin', msg_id))
        return True


def _linked(ident: int, text: str) -> userchat.Linked:
    """Return an adapter post without entities."""
    return userchat.Linked(ident, text, NOW, (), (), kinds=())


ITEMS: list[dict[str, object]] = [
    {'post': 0, 'action': 'desc', 'new': '\nfor brands'},
    {'post': 0, 'action': 'pin_new', 'new': f'hello brands {_tag(CAT)}'},
    {'post': 1142, 'action': 'delete'},
    {'post': 1167, 'action': 'edit', 'old': 'gov and ', 'new': ''},
    {'post': 944, 'action': 'edit', 'old': 'not there', 'new': 'x'},
]


@dataclass
class _Site:
    """A fake site feed: its text, or a failure to reach it."""

    text: str
    down: bool = False
    reads: int = 0

    async def read(self) -> str:
        """Return the feed, or fail as the adapter does."""
        self.reads += 1
        if self.down:
            msg = 'https://site/tgedit.json: ConnectionError'
            raise feeds.FeedUnreachableError(msg)
        return self.text


def _world(items: object = None) -> tuple[_Account, _Site]:
    """Put one package in the feed; return the account and the site."""
    site = _Site(_feed(_pkg(ITEMS if items is None else items)))
    return _Account(
        {
            1142: _linked(1142, 'old tour'),
            1167: _linked(1167, 'it is gov and blog.'),
            944: _linked(944, 'support'),
            1000: _linked(1000, 'not in the package'),
        }
    ), site


def _editor(
    tmp_path: Path, world: tuple[_Account, _Site], mode: str
) -> tuple[worker.ChannelEditor, list[float]]:
    """Build an editor in ``mode``; return it and the pauses it took."""
    slept: list[float] = []

    async def sleep(sec: float) -> None:
        slept.append(sec)

    account, site = world
    params = worker.EditParams(
        mode=mode, pause_sec=PAUSE, guard=GUARD, emoji=CONSTANT_EMOJI
    )
    editor = worker.ChannelEditor(
        worker.EditDeps(
            account=cast('userchat.Account', account),
            channel=lambda: CHANNEL,
            feed=site.read,
            path=tmp_path / worker.STATE_FILE,
            journal=tmp_path / worker.JOURNAL_FILE,
            catalog=tmp_path / worker.CATALOG_FILE,
            params=params,
            sleep=sleep,
            report=tmp_path / worker.REPORT_FILE,
            outbox=tmp_path / worker.OUTBOX_DIR,
        )
    )
    editor.load()
    return editor, slept


def _journal(tmp_path: Path, what: str) -> list[dict[str, object]]:
    """Return the journal's rows of one kind."""
    path = tmp_path / worker.JOURNAL_FILE
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text('utf-8').splitlines()]
    return [row for row in rows if row['what'] == what]


def test_off_reads_nothing(tmp_path: Path) -> None:
    """Off reads neither the feed nor the channel, writes no journal."""
    world = _world()
    editor, _ = _editor(tmp_path, world, 'off')
    assert asyncio.run(editor.tick(NOW)) == 0
    assert world[0].writes == []
    assert world[1].reads == 0
    assert not (tmp_path / worker.JOURNAL_FILE).exists()


def test_dry_logs_and_journals_every_item_once_and_writes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Dry: every item's outcome goes to the log and the journal, once."""
    world = _world()
    editor, _ = _editor(tmp_path, world, 'dry')
    with caplog.at_level(logging.INFO, logger='userbot'):
        assert asyncio.run(editor.tick(NOW)) == 1
    assert world[0].writes == []
    assert f'{PACKAGE}: post 1167 . edit -> dry_ok' in caplog.text
    assert f'{PACKAGE}: post 944 . edit -> skipped (not_found)' in caplog.text
    rows = _journal(tmp_path, 'outcome')
    assert len(rows) == len(ITEMS)
    assert {row['mode'] for row in rows} == {'dry'}
    assert asyncio.run(editor.tick(NOW)) == 0
    assert len(_journal(tmp_path, 'outcome')) == len(ITEMS)


def test_on_applies_journals_paces_and_reports(tmp_path: Path) -> None:
    """On: what passed is written, 10 s apart, after its before-image."""
    world = _world()
    account = world[0]
    editor, slept = _editor(tmp_path, world, 'on')
    assert asyncio.run(editor.tick(NOW)) == 1
    assert account.writes == [
        ('delete', 1142),
        ('edit', 1167),
        ('send', 900),
        ('pin', 900),
    ]
    assert slept == [PAUSE] * (len(account.writes) - 1)
    assert account.posts_by_id[1167].text == 'it is blog.'
    assert account.posts_by_id[1000].text == 'not in the package'
    assert account.description == 'about'
    before = _journal(tmp_path, 'post')
    assert [row.get('text') for row in before] == [
        'old tour',
        'it is gov and blog.',
    ]
    outcomes = [
        (r['post'], r['status']) for r in _journal(tmp_path, 'outcome')
    ]
    assert outcomes.count((0, tgedit.APPLIED)) == 1
    assert (0, tgedit.SKIPPED) in outcomes
    assert (944, tgedit.SKIPPED) in outcomes
    assert len(outcomes) == len(ITEMS)


def test_a_package_id_is_applied_once_across_restarts(tmp_path: Path) -> None:
    """The same id again -- next tick or after a restart -- writes nothing."""
    world = _world()
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    writes = list(world[0].writes)
    assert asyncio.run(editor.tick(NOW)) == 0
    again, _ = _editor(tmp_path, world, 'on')
    assert asyncio.run(again.tick(NOW)) == 0
    assert world[0].writes == writes


def test_a_new_package_in_the_feed_is_the_only_one_handled(
    tmp_path: Path,
) -> None:
    """A feed that grows: only the new id runs; the old one stays done."""
    world = _world()
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    new = _pkg([{'post': 944, 'action': 'delete'}], id='476-tidy')
    world[1].text = _feed(_pkg(ITEMS), new)
    assert asyncio.run(editor.tick(NOW)) == 1
    assert world[0].writes[-1] == ('delete', 944)
    assert editor.state.done == {PACKAGE, '476-tidy'}


def test_a_package_gone_from_the_feed_is_not_applied(tmp_path: Path) -> None:
    """Dry-reported, then dropped from the feed: on never applies it."""
    world = _world()
    dry, _ = _editor(tmp_path, world, 'dry')
    asyncio.run(dry.tick(NOW))
    world[1].text = _feed()
    on, _ = _editor(tmp_path, world, 'on')
    assert asyncio.run(on.tick(NOW)) == 0
    assert world[0].writes == []


def test_a_dry_reported_package_is_still_applied_once_on(
    tmp_path: Path,
) -> None:
    """Dry, then on: the dry report does not count as applied."""
    world = _world()
    dry, _ = _editor(tmp_path, world, 'dry')
    asyncio.run(dry.tick(NOW))
    on, _ = _editor(tmp_path, world, 'on')
    assert asyncio.run(on.tick(NOW)) == 1
    assert world[0].writes
    assert worker.read_state(tmp_path / worker.STATE_FILE).done == {PACKAGE}


@pytest.mark.parametrize(
    'case',
    [
        ('', True, 'ConnectionError'),
        ('{', False, 'does not parse'),
        (_feed(version=2), False, 'version 2'),
        (_feed(_pkg(ITEMS), _pkg(ITEMS)), False, 'more than once'),
    ],
    ids=['unreachable', 'broken', 'version-2', 'id-twice'],
)
def test_a_feed_it_cannot_trust_skips_the_tick_and_says_so(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    case: tuple[str, bool, str],
) -> None:
    """Nothing read, written or remembered; one log line; next tick tries."""
    text, down, says = case
    world = _world()
    world[1].text, world[1].down = text, down
    editor, _ = _editor(tmp_path, world, 'on')
    with caplog.at_level(logging.WARNING, logger='userbot'):
        assert asyncio.run(editor.tick(NOW)) == 0
    assert 'feed skipped this tick' in caplog.text
    assert says in caplog.text
    assert world[0].writes == []
    assert not (tmp_path / worker.JOURNAL_FILE).exists()
    assert editor.state == worker.EditState()
    world[1].text, world[1].down = _feed(_pkg(ITEMS)), False
    assert asyncio.run(editor.tick(NOW)) == 1


def test_the_feed_rules_slow_the_writes_down(tmp_path: Path) -> None:
    """A feed asking for 30 s between writes gets 30 s, not our 10."""
    world = _world()
    world[1].text = _feed(_pkg(ITEMS), rules={'min_pause_sec': 30})
    editor, slept = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    assert slept
    assert set(slept) == {30.0}


def test_the_feed_rules_cap_deletions_lower(tmp_path: Path) -> None:
    """A feed allowing one deletion refuses a package with two."""
    two = [
        {'post': 1142, 'action': 'delete'},
        {'post': 944, 'action': 'delete'},
    ]
    world = _world(two)
    world[1].text = _feed(_pkg(two), rules={'max_deletes': 1})
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    assert world[0].writes == []
    assert '2 deletions' in str(_journal(tmp_path, 'refused')[0]['why'])


def test_too_many_deletions_refuse_the_package(tmp_path: Path) -> None:
    """Sixteen deletions: refused whole, journaled, nothing deleted."""
    many = [{'post': n, 'action': 'delete'} for n in range(1, 17)]
    world = _world(many)
    world[1].text = _feed(_pkg(many), rules={'max_deletes': 99})
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    assert world[0].writes == []
    assert '16 deletions' in str(_journal(tmp_path, 'refused')[0]['why'])


def test_without_rights_every_item_says_so(tmp_path: Path) -> None:
    """An account that may not edit the channel edits nothing."""
    world = _world()
    world[0].granted = frozenset()
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    assert world[0].writes == []
    reasons = [row['reason'] for row in _journal(tmp_path, 'outcome')]
    assert reasons == [tgedit.NO_RIGHTS] * len(ITEMS)


def test_an_unreadable_channel_retries_later(tmp_path: Path) -> None:
    """A failed read is no 'post gone': the package stays pending."""
    world = _world()
    world[0].unreadable = True
    editor, _ = _editor(tmp_path, world, 'on')
    with pytest.raises(worker.ChannelUnreadableError):
        asyncio.run(editor.tick(NOW))
    assert editor.state.done == set()
    world[0].unreadable = False
    assert asyncio.run(editor.tick(NOW)) == 1


def test_an_old_state_file_with_board_ids_reads_empty(tmp_path: Path) -> None:
    """Board note numbers from the old engine never match a package id."""
    path = tmp_path / worker.STATE_FILE
    path.write_text('{"done": [475], "dry": [475]}', 'utf-8')
    assert worker.read_state(path) == worker.EditState()


# ------------------------------------------------------- configuration


def test_the_shipped_constants_keep_the_editor_safe() -> None:
    """Hard limits hold, the chat and the watch links are protected."""
    params = worker.load_edit_params(config.read_json(config.CONSTANTS_PATH))
    assert params.mode in worker.MODES
    assert params.max_deletes == tgedit.MAX_DELETES
    assert params.pause_sec >= tgedit.MIN_PAUSE_SEC
    assert CHAT in params.guard.urls
    assert params.guard.link_texts
    assert params.feed_url == worker.FEED_URL
    assert worker.load_edit_params({}).feed_url == worker.FEED_URL


def test_the_hard_limits_cannot_be_loosened() -> None:
    """A constants file cannot raise the deletions cap or shorten the pause."""
    loose = {'engines': {'tgedit': {'max_deletes': 99, 'pause_sec': 1}}}
    params = worker.load_edit_params(loose)
    assert params.max_deletes == tgedit.MAX_DELETES
    assert params.pause_sec == tgedit.MIN_PAUSE_SEC
    assert worker.load_edit_params({}).mode == 'off'


def test_the_engine_has_no_door_to_the_board() -> None:
    """Approval is the merge: neither half of the engine reads a board."""
    for module in (tgedit, worker, feeds, tgedit_check):
        source = Path(str(module.__file__)).read_text('utf-8').lower()
        assert 'board' not in source, module.__name__


# ------------------------------------------------------- the dry check


def _snapshot(*posts: dict[str, object]) -> str:
    """Return a ``telegram`` answer as the MCP's JSON-RPC envelope."""
    body = json.dumps({'channel': 'c', 'posts': list(posts)})
    text = f'{len(posts)} posts\n\n{body}'
    return json.dumps(
        {'result': {'content': [{'type': 'text', 'text': text}]}}
    )


def _snap(ident: int, text: str, *links: dict[str, str]) -> dict[str, object]:
    """Return one snapshot post with text links."""
    rows = [{**one, 'kind': one.get('kind', 'text')} for one in links]
    return {'id': ident, 'text': text, 'links': rows, 'video': False}


def test_the_snapshot_reads_as_envelope_or_text_and_refuses_the_rest() -> None:
    """The curl answer and the tool's text read alike; a stranger raises."""
    envelope = _snapshot(_snap(1, 'a'))
    text = json.loads(envelope)['result']['content'][0]['text']
    assert tgedit_check.read_snapshot(envelope)[0]['id'] == 1
    assert tgedit_check.read_snapshot(text)[0]['id'] == 1
    with pytest.raises(tgedit_check.SnapshotError, match='no posts'):
        tgedit_check.read_snapshot('{"board": "admin"}')


def test_the_dry_check_says_matched_missing_twice_and_no_post() -> None:
    """Each item reads as the engine's planner would read it."""
    package = _parse(
        [
            {'post': 1, 'action': 'edit', 'old': 'gov', 'new': 'blog'},
            {'post': 2, 'action': 'edit', 'old': 'gone', 'new': 'x'},
            {'post': 3, 'action': 'edit', 'old': 'ha', 'new': 'x'},
            {'post': 4, 'action': 'delete'},
            {'post': 0, 'action': 'desc', 'new': 'x'},
            {'post': 0, 'action': 'pin_new', 'new': 'b'},
        ]
    )
    posts = tgedit_check.read_snapshot(
        _snapshot(_snap(1, 'gov'), _snap(2, 'b'), _snap(3, 'ha ha'))
    )
    got = tgedit_check.check(package, posts, GUARD)
    assert [(one.item.post, one.status, one.reason) for one in got] == [
        (1, tgedit_check.UNCHECKED, ''),
        (2, tgedit.SKIPPED, tgedit.NOT_FOUND),
        (3, tgedit.SKIPPED, tgedit.AMBIGUOUS),
        (4, tgedit.SKIPPED, tgedit.NO_POST),
        (0, tgedit.SKIPPED, tgedit.NO_PREMIUM_EMOJI),
        (0, tgedit.SKIPPED, tgedit.NO_PREMIUM_EMOJI),
    ]


def test_the_dry_check_keeps_links_and_their_protection() -> None:
    """A link moves by address; a watch row and a swallowed link do not.

    The last case is post 1155 of package #475: the fragment holds the
    whole link, so the engine would skip it and the check says so first.
    """
    watch = {'href': 'https://a', 'text': WATCH}
    ask = {'href': 'https://q', 'text': 'ask'}
    posts = tgedit_check.read_snapshot(
        _snapshot(
            _snap(1, 'see here', {'href': 'https://old', 'text': 'here'}),
            _snap(2, f'{WATCH} now', watch),
            _snap(3, 'hi\n\nask me', ask),
        )
    )
    package = _parse(
        [
            {'post': 1, 'action': 'link', 'old': 'https://old', 'new': 'n'},
            {'post': 2, 'action': 'link', 'old': 'https://a', 'new': 'n'},
            {'post': 3, 'action': 'edit', 'old': '\n\nask me', 'new': ''},
        ]
    )
    got = tgedit_check.check(package, posts, GUARD)
    assert [(one.status, one.reason) for one in got] == [
        (tgedit.DRY_OK, ''),
        (tgedit.SKIPPED, tgedit.PROTECTED),
        (tgedit.SKIPPED, tgedit.FORMATTING),
    ]


def test_a_post_with_media_is_not_empty() -> None:
    """only_if_empty spares a post that is only a video."""
    raw = {'id': 9, 'text': '', 'links': [], 'video': True, 'photos': 0}
    assert tgedit_check.to_post(raw).media


def test_the_dry_check_prints_a_block_per_package_of_the_feed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command prints each package's tally, then each of its items."""
    feed = tmp_path / 'tgedit.json'
    edit = [{'post': 1, 'action': 'edit', 'old': 'a', 'new': 'b'}]
    feed.write_text(_feed(_pkg(edit), _pkg(edit, id='476-x')), 'utf-8')
    snapshot = tmp_path / 'telegram.json'
    snapshot.write_text(_snapshot(_snap(1, 'a')), 'utf-8')
    assert tgedit_check.main([str(feed), str(snapshot)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith(f'{PACKAGE}: 1 items')
    assert out[2].startswith('476-x: 1 items')
    assert len(out) == 4  # noqa: PLR2004
    snapshot.write_text('not json', 'utf-8')
    assert tgedit_check.main([str(feed), str(snapshot)]) == 1
    snapshot.write_text(_snapshot(_snap(1, 'a')), 'utf-8')
    feed.write_text(_feed(version=2), 'utf-8')
    assert tgedit_check.main([str(feed), str(snapshot)]) == 1
    assert tgedit_check.main([str(tmp_path / 'none'), str(snapshot)]) == 1


def test_an_outcome_is_counted_by_status() -> None:
    """The report's first line counts outcomes by status."""
    assert tgedit.tally([EMPTY, EMPTY]) == {tgedit.DRY_OK: 2}


# ------------------------------------------------------ the feed door


@dataclass
class _Raw:
    """The body of a fake response, read in one go."""

    body: bytes

    def read(self, limit: int, *, decode_content: bool) -> bytes:
        """Return at most ``limit`` bytes."""
        assert decode_content
        return self.body[:limit]


@dataclass
class _Resp:
    """A fake ``requests`` response with a status and a body."""

    raw: _Raw
    status: int = 200

    def __enter__(self) -> Self:
        """Open the response."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the response."""

    def raise_for_status(self) -> None:
        """Fail on a non-2xx status, as requests does."""
        import requests

        if self.status >= 400:  # noqa: PLR2004 -- HTTP's error range
            raise requests.HTTPError(str(self.status))


def _serve(
    monkeypatch: pytest.MonkeyPatch, resp: _Resp | Exception
) -> list[dict[str, object]]:
    """Answer every ``requests.get`` with ``resp``; return the calls."""
    import requests

    calls: list[dict[str, object]] = []

    def get(url: str, **kw: object) -> _Resp:
        calls.append({'url': url, **kw})
        if isinstance(resp, Exception):
            raise resp
        return resp

    monkeypatch.setattr(requests, 'get', get)
    return calls


def test_the_feed_door_says_who_it_is_and_reads_utf8(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cloudflare turns the stdlib's client name away: ours is named."""
    calls = _serve(monkeypatch, _Resp(_Raw('{"a": "\u0451"}'.encode())))
    assert feeds.read('https://site/tgedit.json') == '{"a": "\u0451"}'
    headers = cast('dict[str, str]', calls[0]['headers'])
    assert headers['User-Agent'] == feeds.USER_AGENT
    assert calls[0]['timeout'] == feeds.TIMEOUT_SEC


def test_the_feed_door_sends_a_token_only_when_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plan ahead is for the userbot's role: no token, no header."""
    calls = _serve(monkeypatch, _Resp(_Raw(b'{}')))
    feeds.read('https://site/post-approvals.json')
    feeds.read('https://site/post-approvals.json', token='dt_abc')
    anon, signed = (cast('dict[str, str]', c['headers']) for c in calls)
    assert 'Authorization' not in anon
    assert signed['Authorization'] == 'Bearer dt_abc'


@pytest.mark.parametrize(
    ('resp', 'says'),
    [
        (_Resp(_Raw(b'busy'), status=503), 'HTTPError'),
        (_Resp(_Raw(b'x' * (feeds.LIMIT_BYTES + 1))), 'larger than'),
        (_Resp(_Raw(b'\xff')), 'not UTF-8'),
    ],
    ids=['http-503', 'too-big', 'not-utf8'],
)
def test_the_feed_door_raises_instead_of_reading_nothing(
    monkeypatch: pytest.MonkeyPatch, resp: _Resp, says: str
) -> None:
    """A failed read is an error naming the address, never an empty feed."""
    _serve(monkeypatch, resp)
    with pytest.raises(feeds.FeedUnreachableError, match=says) as caught:
        feeds.read('https://site/tgedit.json')
    assert 'https://site/tgedit.json' in str(caught.value)


def test_the_feed_door_turns_a_dead_network_into_its_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No network: the worker's error, with the address and the cause."""
    import requests

    _serve(monkeypatch, requests.ConnectionError('down'))
    with pytest.raises(feeds.FeedUnreachableError, match='ConnectionError'):
        feeds.read('https://site/tgedit.json')


# ------------------------------------------------------ the emoji catalog

PACK = userchat.EmojiSet('TyomaPack', 'Tyoma', (('777', BUNNY),))


def _catalog(tmp_path: Path) -> dict[str, object]:
    """Return the written emoji catalog."""
    path = tmp_path / worker.CATALOG_FILE
    return cast('dict[str, object]', json.loads(path.read_text('utf-8')))


def _with_emoji(text: str, ident: str) -> userchat.Linked:
    """Return a post whose first glyph is a custom emoji."""
    return userchat.Linked(
        5, text, NOW, ((0, 2),), (), kinds=('emoji',), refs=(ident,)
    )


def test_the_catalog_merges_sets_channel_and_constants(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """One row per id with every source; logged and written to a file."""
    world = _world(
        [{'post': 1167, 'action': 'edit', 'old': 'gov', 'new': 'x'}]
    )
    world[0].sets = [PACK]
    world[0].posts_by_id[5] = _with_emoji(f'{FIRE} hi', CAT)
    editor, _ = _editor(tmp_path, world, 'dry')
    with caplog.at_level(logging.INFO, logger='userbot'):
        asyncio.run(editor.tick(NOW))
    body = _catalog(tmp_path)
    assert body['sets'] == [
        {'short_name': 'TyomaPack', 'title': 'Tyoma', 'count': 1}
    ]
    assert body['sets_read'] is True
    assert body['emoji'] == [
        {
            'id': '777',
            'fallback': BUNNY,
            'source': ['set'],
            'set': 'TyomaPack',
        },
        {
            'id': CAT,
            'fallback': FIRE,
            'source': ['channel', 'constants'],
            'type': 'love',
        },
    ]
    assert 'emoji catalog: 1 sets, 2 emoji' in caplog.text
    assert 'emoji set TyomaPack "Tyoma": 1' in caplog.text
    assert editor.known == {'777', CAT}


def test_an_emoji_from_an_installed_set_goes_out_with_its_edit(
    tmp_path: Path,
) -> None:
    """On: the edit carries the added emoji to the account's write."""
    new = f'blog {_tag("777", BUNNY)}'
    world = _world(
        [{'post': 1167, 'action': 'edit', 'old': 'gov', 'new': new}]
    )
    world[0].sets = [PACK]
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    edit = world[0].edits[0]
    assert edit.text == f'it is blog {BUNNY} and blog.'
    assert edit.emoji == ((len('it is blog '), 2, '777'),)


def test_a_new_pin_is_sent_with_its_premium_emoji(tmp_path: Path) -> None:
    """The tags leave as spans over plain text, never as markup."""
    world = _world(
        [{'post': 0, 'action': 'pin_new', 'new': f'hi {_tag(CAT)}'}]
    )
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    sent = world[0].sent[0]
    assert sent.body == f'hi {FIRE}'
    assert [(s.kind, s.at, s.length, s.ref) for s in sent.spans] == [
        ('emoji', 3, 1, CAT)
    ]


def test_unreadable_sets_keep_the_constants_and_retry(tmp_path: Path) -> None:
    """A set's id is unknown until the sets read; the next tick retries."""
    new = _tag('777', BUNNY)
    world = _world(
        [{'post': 1167, 'action': 'edit', 'old': 'gov', 'new': new}]
    )
    world[0].sets = None
    editor, _ = _editor(tmp_path, world, 'dry')
    asyncio.run(editor.tick(NOW))
    assert _catalog(tmp_path)['sets_read'] is False
    assert editor.known == {CAT}
    reasons = [row['reason'] for row in _journal(tmp_path, 'outcome')]
    assert reasons == [tgedit.UNKNOWN_EMOJI]
    world[0].sets = [PACK]
    asyncio.run(editor.tick(NOW + 60))
    assert '777' in editor.known
    assert editor.catalog_at == NOW + 60


def test_no_installed_sets_is_said_in_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An account without sets says so: the question is then for a human."""
    editor, _ = _editor(tmp_path, _world(), 'dry')
    with caplog.at_level(logging.INFO, logger='userbot'):
        asyncio.run(editor.tick(NOW))
    assert 'no custom emoji sets installed' in caplog.text
    assert asyncio.run(editor.tick(NOW + 60)) == 0
    assert editor.catalog_at == NOW


def test_the_shipped_constants_are_the_first_catalog() -> None:
    """Every premium emoji of the constants may be used in a package."""
    params = worker.load_edit_params(config.read_json(config.CONSTANTS_PATH))
    assert len(params.emoji) == 39  # noqa: PLR2004 -- the shipped catalog
    assert {ident for _, ident, _ in params.emoji} == params.guard.emoji
    assert CAT in params.guard.emoji


def test_the_dry_check_matches_a_package_with_a_premium_emoji(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tag with a constants id reads as matched; an unknown one does not."""
    labels = worker.load_edit_params(
        config.read_json(config.CONSTANTS_PATH)
    ).labels
    edits = [
        {'post': 1, 'action': 'edit', 'old': 'a', 'new': f'a {_tag(CAT)}'},
        {'post': 2, 'action': 'edit', 'old': 'b', 'new': _tag(STRANGER)},
    ]
    feed = tmp_path / 'tgedit.json'
    feed.write_text(_feed(_pkg(edits)), 'utf-8')
    snapshot = tmp_path / 'telegram.json'
    snapshot.write_text(_snapshot(_snap(1, 'a'), _snap(2, 'b')), 'utf-8')
    assert tgedit_check.main([str(feed), str(snapshot)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[1] == f'{labels["post"]} 1 . edit -> {labels["dry_ok"]}'
    assert out[2].endswith(f'({labels["unknown_emoji"]})')


def _report(tmp_path: Path) -> dict[str, object]:
    """Return the report the editor wrote for the site."""
    path = tmp_path / worker.REPORT_FILE
    return cast('dict[str, object]', json.loads(path.read_text('utf-8')))


def _packages(body: dict[str, object]) -> list[dict[str, object]]:
    """Return a report's packages."""
    return cast('list[dict[str, object]]', body['packages'])


def test_an_applied_package_is_reported_item_by_item(tmp_path: Path) -> None:
    """On: the report names every item -- applied, or skipped and why."""
    editor, _ = _editor(tmp_path, _world(), 'on')
    asyncio.run(editor.tick(NOW))
    (one,) = _packages(_report(tmp_path))
    assert (one['id'], one['mode']) == (PACKAGE, 'on')
    assert one['at']
    items = cast('list[list[object]]', one['items'])
    assert [1167, 'edit', tgedit.APPLIED] in items
    assert [1142, 'delete', tgedit.APPLIED] in items
    assert [944, 'edit', tgedit.SKIPPED, tgedit.NOT_FOUND] in items
    assert len(items) == len(ITEMS)


def test_a_package_without_premium_emoji_writes_nothing(
    tmp_path: Path,
) -> None:
    """On: bare edit, pin and description are journalled and reported."""
    bare = [
        {'post': 1167, 'action': 'edit', 'old': 'gov', 'new': 'the'},
        {'post': 0, 'action': 'pin_new', 'new': 'hello brands'},
        {'post': 0, 'action': 'desc', 'new': '\nfor brands'},
    ]
    world = _world(bare)
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    assert world[0].writes == []
    reasons = [row['reason'] for row in _journal(tmp_path, 'outcome')]
    assert reasons == [tgedit.NO_PREMIUM_EMOJI] * len(bare)
    (one,) = _packages(_report(tmp_path))
    items = cast('list[list[object]]', one['items'])
    assert [1167, 'edit', tgedit.SKIPPED, tgedit.NO_PREMIUM_EMOJI] in items
    assert [0, 'pin_new', tgedit.SKIPPED, tgedit.NO_PREMIUM_EMOJI] in items


def test_the_shipped_labels_name_the_premium_emoji_rule() -> None:
    """The log says the rule in words, not as a bare code."""
    params = worker.load_edit_params(config.read_json(config.CONSTANTS_PATH))
    assert tgedit.NO_PREMIUM_EMOJI in params.labels


def test_the_on_pass_replaces_the_dry_one_in_the_report(
    tmp_path: Path,
) -> None:
    """A package dry-run then applied is reported as applied, once."""
    world = _world()
    dry, _ = _editor(tmp_path, world, 'dry')
    asyncio.run(dry.tick(NOW))
    assert [p['mode'] for p in _packages(_report(tmp_path))] == ['dry']
    live, _ = _editor(tmp_path, world, 'on')
    asyncio.run(live.tick(NOW))
    (one,) = _packages(_report(tmp_path))
    assert one['mode'] == 'on'
    assert len(cast('list[object]', one['items'])) == len(ITEMS)


def test_a_refused_package_is_reported_with_its_reason(tmp_path: Path) -> None:
    """Too many deletions: the report says refused and why."""
    many = [{'post': n, 'action': 'delete'} for n in range(1, 17)]
    editor, _ = _editor(tmp_path, _world(many), 'on')
    asyncio.run(editor.tick(NOW))
    (one,) = _packages(_report(tmp_path))
    assert one['refused']
    assert one['items'] == []


def test_the_report_is_rebuilt_from_the_journal_on_start(
    tmp_path: Path,
) -> None:
    """A journal from before the report (475-cleanup) is reported on load."""
    editor, _ = _editor(tmp_path, _world(), 'on')
    asyncio.run(editor.tick(NOW))
    (tmp_path / worker.REPORT_FILE).unlink()
    with (tmp_path / worker.JOURNAL_FILE).open('a', encoding='utf-8') as out:
        out.write('{torn line\n')
    _editor(tmp_path, _world(), 'on')
    assert [p['id'] for p in _packages(_report(tmp_path))] == [PACKAGE]


def test_the_report_goes_to_the_outbox_too(tmp_path: Path) -> None:
    """The shared NAS -> site channel gets the very same report."""
    editor, _ = _editor(tmp_path, _world(), 'on')
    asyncio.run(editor.tick(NOW))
    copy = tmp_path / worker.OUTBOX_DIR / worker.OUTBOX_REPORT
    assert copy.read_bytes() == (tmp_path / worker.REPORT_FILE).read_bytes()
    body = json.loads(copy.read_text('utf-8'))
    assert body['v'] == 1
    assert [p['id'] for p in _packages(body)] == [PACKAGE]
    assert [p.name for p in copy.parent.iterdir()] == [worker.OUTBOX_REPORT]


def test_the_report_fits_the_site_and_drops_the_oldest() -> None:
    """Past the site's limit the oldest packages go and are counted."""
    rows: list[dict[str, object]] = [
        {
            'at': NOW + n,
            'package': f'{n}-big',
            'what': 'outcome',
            'mode': 'on',
            'post': post,
            'action': 'delete',
            'status': tgedit.APPLIED,
        }
        for n in range(1, 40)
        for post in range(1000, 1010)
    ]
    body = tgedit.summary(rows, NOW)
    text = json.dumps(body, ensure_ascii=False, separators=(',', ':'))
    assert len(text) <= tgedit.REPORT_LIMIT
    ids = [p['id'] for p in _packages(body)]
    assert ids[0] == '39-big'
    assert cast('int', body['dropped']) == 39 - len(ids)


# ---------------------------------- pin an old post, replace the about


def _pin_item(post: int, state: str) -> tgedit.Item:
    """Return a ``pin`` item."""
    return tgedit.Item(post, tgedit.PIN, new=state)


def test_a_pin_takes_on_or_off_and_a_post() -> None:
    """Parsing: ``new`` is on or off, and the post is a real one (> 0)."""
    ok = _parse([{'post': 5, 'action': 'pin', 'new': 'on'}])
    assert ok.items == (_pin_item(5, 'on'),)
    for bad, why in (
        ({'post': 5, 'action': 'pin', 'new': 'yes'}, 'on'),
        ({'post': 5, 'action': 'pin'}, 'non-empty'),
        ({'post': 0, 'action': 'pin', 'new': 'on'}, 'needs post >0'),
    ):
        with pytest.raises(tgedit.PackageError, match=why):
            _parse([bad])


def test_an_about_needs_old_new_and_post_zero() -> None:
    """Parsing: the whole description is replaced, so old and new are due."""
    ok = _parse([{'post': 0, 'action': 'about', 'old': 'a', 'new': 'b'}])
    assert ok.items[0].action == tgedit.ABOUT
    for bad in (
        {'post': 0, 'action': 'about', 'new': 'b'},
        {'post': 0, 'action': 'about', 'old': 'a'},
        {'post': 3, 'action': 'about', 'old': 'a', 'new': 'b'},
    ):
        with pytest.raises(tgedit.PackageError):
            _parse([bad])


def test_pins_stay_out_of_the_post_groups() -> None:
    """A pin is written by its own step, not planned as an edit."""
    items = (_pin_item(5, 'on'), _edit('a', 'b'))
    assert list(tgedit.by_post(items)) == [7]


def test_an_about_replacement_is_judged_against_the_current_text() -> None:
    """Passes only when ``old`` is the description now and ``new`` fits."""

    def about(old: str, new: str) -> tgedit.Item:
        return tgedit.Item(0, tgedit.ABOUT, old=old, new=new)

    plan = tgedit.plan_about_set
    assert plan('now', about('now', 'next'), GUARD) == ''
    assert plan('now', about('then', 'next'), GUARD) == tgedit.NOT_FOUND
    assert plan('next', about('now', 'next'), GUARD) == tgedit.ALREADY
    assert plan('now', about('now', 'x' * 256), GUARD) == tgedit.TOO_LONG
    assert plan('now', about('now', 'x' * 255), GUARD) == ''
    assert plan('now', about('now', f'{CHAT}'), GUARD) == tgedit.PROTECTED
    tag = f'a {_tag(CAT)}'
    assert plan('now', about('now', tag), GUARD_EMOJI) == tgedit.MARKUP


def test_the_worker_replaces_the_about_and_keeps_the_old_one(
    tmp_path: Path,
) -> None:
    """On: the description is written whole; the journal has the old text."""
    world = _world(
        [{'post': 0, 'action': 'about', 'old': 'about', 'new': 'fresh'}]
    )
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    assert world[0].description == 'fresh'
    assert [row['about'] for row in _journal(tmp_path, 'about')] == ['about']
    assert [row['status'] for row in _journal(tmp_path, 'outcome')] == [
        tgedit.APPLIED
    ]


def test_the_worker_skips_an_about_that_moved_under_it(
    tmp_path: Path,
) -> None:
    """Someone changed the description since: nothing is written."""
    world = _world(
        [{'post': 0, 'action': 'about', 'old': 'older', 'new': 'fresh'}]
    )
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    assert world[0].writes == []
    assert [row['reason'] for row in _journal(tmp_path, 'outcome')] == [
        tgedit.NOT_FOUND
    ]


def test_the_worker_pins_and_unpins_an_existing_post(tmp_path: Path) -> None:
    """On: pin goes out for ``on``, unpin for ``off``; each is journalled."""
    world = _world(
        [
            {'post': 1167, 'action': 'pin', 'new': 'on'},
            {'post': 944, 'action': 'pin', 'new': 'off'},
        ]
    )
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    assert world[0].writes == [('pin', 1167), ('unpin', 944)]
    assert [(r['id'], r['was']) for r in _journal(tmp_path, 'pin')] == [
        (1167, 'on'),
        (944, 'off'),
    ]


def test_a_pin_of_a_missing_post_or_without_the_right_is_skipped(
    tmp_path: Path,
) -> None:
    """No post, no write; no ``pin`` right, no write."""
    world = _world([{'post': 5, 'action': 'pin', 'new': 'on'}])
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    assert world[0].writes == []
    assert [row['reason'] for row in _journal(tmp_path, 'outcome')] == [
        tgedit.NO_POST
    ]
    other = _world([{'post': 1167, 'action': 'pin', 'new': 'on'}])
    other[0].granted = frozenset({'edit'})
    (tmp_path / 'b').mkdir()
    editor, _ = _editor(tmp_path / 'b', other, 'on')
    asyncio.run(editor.tick(NOW))
    assert other[0].writes == []


def test_a_dry_run_pin_and_about_write_nothing(tmp_path: Path) -> None:
    """Dry: both would pass, neither is written."""
    world = _world(
        [
            {'post': 1167, 'action': 'pin', 'new': 'on'},
            {'post': 0, 'action': 'about', 'old': 'about', 'new': 'fresh'},
        ]
    )
    editor, _ = _editor(tmp_path, world, 'dry')
    asyncio.run(editor.tick(NOW))
    assert world[0].writes == []
    assert [row['status'] for row in _journal(tmp_path, 'outcome')] == [
        tgedit.DRY_OK,
        tgedit.DRY_OK,
    ]


def test_a_private_message_is_sent_once_and_journalled(tmp_path: Path) -> None:
    """On: a dm goes to the @username as plain text, with a before-row."""
    world = _world(
        [{'post': 0, 'action': 'dm', 'old': '@venue_team', 'new': 'Hello!'}]
    )
    world[0].granted = frozenset()
    editor, _ = _editor(tmp_path, world, 'on')
    asyncio.run(editor.tick(NOW))
    assert world[0].dms == [('@venue_team', 'Hello!')]
    assert [(r['to'], r['text']) for r in _journal(tmp_path, 'dm')] == [
        ('@venue_team', 'Hello!')
    ]
    asyncio.run(editor.tick(NOW))
    assert world[0].dms == [('@venue_team', 'Hello!')]


def test_a_dry_run_private_message_writes_nothing(tmp_path: Path) -> None:
    """Dry: the message would go, nothing is sent."""
    world = _world(
        [{'post': 0, 'action': 'dm', 'old': '@venue_team', 'new': 'Hello!'}]
    )
    editor, _ = _editor(tmp_path, world, 'dry')
    asyncio.run(editor.tick(NOW))
    assert world[0].dms == []
    assert [r['status'] for r in _journal(tmp_path, 'outcome')] == [
        tgedit.DRY_OK
    ]


def test_a_private_message_needs_a_username_and_plain_text() -> None:
    """A package whose dm has no @username or is too long is refused."""
    ok = {'post': 0, 'action': 'dm', 'old': '@venue_team', 'new': 'Hi'}
    assert tgedit.parse(_pkg([ok]))
    for bad in (
        {**ok, 'old': 'venue_team'},
        {**ok, 'old': '@ab'},
        {**ok, 'new': ''},
        {**ok, 'post': 5},
    ):
        with pytest.raises(tgedit.PackageError):
            tgedit.parse(_pkg([bad]))
    edge = {**ok, 'new': 'x' * tgedit.DM_LIMIT}
    assert tgedit.plan_dm(tgedit.parse(_pkg([edge])).items[0], GUARD) == ''
    over = tgedit.Item(
        0, tgedit.DM, '@venue_team', 'x' * (tgedit.DM_LIMIT + 1)
    )
    assert tgedit.plan_dm(over, GUARD) == tgedit.TOO_LONG
    tagged = tgedit.Item(
        0, tgedit.DM, '@venue_team', '<tg-emoji emoji-id="1">x</tg-emoji>'
    )
    assert tgedit.plan_dm(tagged, GUARD) == tgedit.MARKUP


# ------------------------------------------------ dropping a premium emoji

BUBBLES = '5413595874750148652'
"""Premium emoji no. 51, the one id ``drop_emoji`` may remove."""
HEART = chr(0x2764)
"""A BMP glyph: one UTF-16 unit."""


def _drop(ident: str = BUBBLES) -> tgedit.Item:
    """Return a ``drop_emoji`` of post 7."""
    return tgedit.Item(7, tgedit.DROP_EMOJI, ident)


def _emoji_post(text: str, *marks: tuple[str, str]) -> tgedit.Post:
    """Return post 7; each mark is (glyph, id) of an emoji found in text.

    Glyphs are searched left to right, so repeated glyphs pair in order.
    """
    spans: list[tuple[int, int]] = []
    refs: list[str] = []
    cursor = 0
    for glyph, ident in marks:
        at = text.index(glyph, cursor)
        spans.append((_units16(text[:at]), _units16(glyph)))
        refs.append(ident)
        cursor = at + len(glyph)
    return tgedit.Post(
        7,
        text,
        tuple(spans),
        (tgedit.EMOJI,) * len(spans),
        (),
        refs=tuple(refs),
    )


def _entities(plan: tgedit.PostPlan) -> list[tuple[int, int]]:
    """Return the spans written: the planned ones minus the dropped."""
    return [span for i, span in enumerate(plan.spans) if i not in plan.drop]


def test_drop_emoji_parses_with_an_id_and_nothing_else() -> None:
    """The item needs the id in ``old``, a post, and no ``new``."""
    item = _parse([{'post': 7, 'action': 'drop_emoji', 'old': BUBBLES}]).items[
        0
    ]
    assert item == _drop()
    for bad in (
        {'post': 0, 'action': 'drop_emoji', 'old': BUBBLES},
        {'post': 7, 'action': 'drop_emoji'},
        {'post': 7, 'action': 'drop_emoji', 'old': 'bubbles'},
        {'post': 7, 'action': 'drop_emoji', 'old': BUBBLES, 'new': 'x'},
    ):
        with pytest.raises(tgedit.PackageError):
            _parse([bad])


def test_drop_emoji_removes_the_glyph_and_the_space_before_it_once() -> None:
    """One occurrence: glyph and one space go, the rest shifts."""
    text = f'Which video? {FIRE}{HEART} ok'
    post = _emoji_post(text, (FIRE, BUBBLES), (HEART, CAT))
    plan = tgedit.plan_post(post, (_drop(),), GUARD)
    assert _status(plan) == [(tgedit.DRY_OK, '')]
    assert plan.text == f'Which video?{HEART} ok'
    assert plan.drop == frozenset({0})
    assert _entities(plan) == [(_units16('Which video?'), 1)]


def test_drop_emoji_removes_every_occurrence() -> None:
    """Twice in a post: both go, offsets of what is left stay right."""
    text = f'a {FIRE} b {FIRE} c {HEART}'
    post = _emoji_post(text, (FIRE, BUBBLES), (FIRE, BUBBLES), (HEART, CAT))
    plan = tgedit.plan_post(post, (_drop(),), GUARD)
    assert _status(plan) == [(tgedit.DRY_OK, '')]
    assert plan.text == f'a b c {HEART}'
    assert plan.drop == frozenset({0, 1})
    assert _entities(plan) == [(_units16('a b c '), 1)]


def test_drop_emoji_opening_a_line_takes_the_space_after_it() -> None:
    """No space before (a line start): the one after goes, no stray blank."""
    text = f'first\n{FIRE} more words {HEART}'
    post = _emoji_post(text, (FIRE, BUBBLES), (HEART, CAT))
    plan = tgedit.plan_post(post, (_drop(),), GUARD)
    assert plan.text == f'first\nmore words {HEART}'
    assert _entities(plan) == [(_units16('first\nmore words '), 1)]


def test_drop_emoji_at_the_start_has_no_space_to_take() -> None:
    """An emoji opening the text takes only its glyph."""
    post = _emoji_post(f'{FIRE}text {HEART}', (FIRE, BUBBLES), (HEART, CAT))
    plan = tgedit.plan_post(post, (_drop(),), GUARD)
    assert plan.text == f'text {HEART}'
    assert _entities(plan) == [(5, 1)]


def test_drop_emoji_of_an_id_the_post_lacks_is_not_found() -> None:
    """No such id in the post: skipped, nothing changes."""
    post = _emoji_post(f'x {HEART}', (HEART, CAT))
    plan = tgedit.plan_post(post, (_drop(),), GUARD)
    assert _status(plan) == [(tgedit.SKIPPED, tgedit.NOT_FOUND)]
    assert not plan.changes
    assert plan.text == f'x {HEART}'


def test_drop_emoji_never_removes_a_protected_id() -> None:
    """Only the listed id may go: the others stay locked."""
    post = _emoji_post(f'x {HEART} {FIRE}', (HEART, CAT), (FIRE, BUBBLES))
    plan = tgedit.plan_post(post, (_drop(CAT),), GUARD)
    assert _status(plan) == [(tgedit.SKIPPED, tgedit.PROTECTED)]
    assert plan.text == f'x {HEART} {FIRE}'


def test_drop_emoji_of_the_last_premium_emoji_is_skipped() -> None:
    """A post left without any premium emoji breaks the channel's rule."""
    post = _emoji_post(f'Which video? {FIRE}', (FIRE, BUBBLES))
    plan = tgedit.plan_post(post, (_drop(),), GUARD)
    assert _status(plan) == [(tgedit.SKIPPED, tgedit.NO_PREMIUM_EMOJI)]
    assert plan.text == f'Which video? {FIRE}'
    assert not plan.drop


def test_drop_emoji_inside_bold_keeps_the_bold_and_shrinks_it() -> None:
    """Bold around the cut stays; its length drops by the cut."""
    text = f'big {FIRE} words {HEART}'
    post = tgedit.Post(
        7,
        text,
        (
            (0, _units16(f'big {FIRE} words')),
            (_units16('big '), 2),
            (_units16(text) - 1, 1),
        ),
        ('other', tgedit.EMOJI, tgedit.EMOJI),
        (),
        refs=('', BUBBLES, CAT),
    )
    plan = tgedit.plan_post(post, (_drop(),), GUARD)
    assert _status(plan) == [(tgedit.DRY_OK, '')]
    assert plan.text == f'big words {HEART}'
    assert _entities(plan) == [
        (0, _units16('big words')),
        (_units16('big words '), 1),
    ]


def test_drop_emoji_across_a_link_edge_is_skipped() -> None:
    """A link the cut would clip (it ends on the space) is formatting."""
    text = f'go {FIRE}here {HEART}'
    post = tgedit.Post(
        7,
        text,
        ((3, 2), (0, 3), (_units16(text) - 1, 1)),
        (tgedit.EMOJI, relink.HIDDEN, tgedit.EMOJI),
        ((1, 'https://a'),),
        refs=(BUBBLES, '', CAT),
    )
    plan = tgedit.plan_post(post, (_drop(),), GUARD)
    assert _status(plan) == [(tgedit.SKIPPED, tgedit.FORMATTING)]
    assert plan.text == text


def test_a_drop_and_an_edit_of_one_post_both_land() -> None:
    """Items apply in order; the edit sees the text the drop left."""
    post = _emoji_post(
        f'old {FIRE} text {HEART}', (FIRE, BUBBLES), (HEART, CAT)
    )
    plan = tgedit.plan_post(post, (_drop(), _edit('old', 'new')), GUARD)
    assert _status(plan) == [(tgedit.DRY_OK, ''), (tgedit.DRY_OK, '')]
    assert plan.text == f'new text {HEART}'
    assert _entities(plan) == [(_units16('new text '), 1)]


def test_a_dropped_emoji_is_left_out_of_the_written_entities() -> None:
    """Through the adapter's read and copy: the id is gone, the rest keep."""
    install_telethon_stub()
    text = f'Which video? {FIRE} {FIRE} {WATCH}'
    at = [_units16(text[:i]) for i, c in enumerate(text) if c == FIRE]
    raw = _Message(
        7, text, [_Glyph(at[0], 2, int(BUBBLES)), _Glyph(at[1], 2, 33)]
    )
    read = userchat._linked(raw)
    plan = tgedit.plan_post(worker.to_post(read), (_drop(),), GUARD_EMOJI)
    assert _status(plan) == [(tgedit.DRY_OK, '')]
    edit = userchat.Relinked(
        plan.text, plan.spans, plan.urls, plan.emoji, drop=plan.drop
    )
    ents = userchat._reentities(read, edit)
    units = plan.text.encode('utf-16-le')
    assert plan.text == f'Which video? {FIRE} {WATCH}'
    assert [int(cast('_Glyph', e).document_id) for e in ents] == [33]
    one = cast('_Glyph', ents[0])
    assert (
        units[one.offset * 2 : (one.offset + one.length) * 2].decode(
            'utf-16-le'
        )
        == FIRE
    )


def test_the_dry_check_reads_a_drop_as_unchecked() -> None:
    """The snapshot shows no emoji, so the check cannot tell: unchecked."""
    gone = tgedit.Outcome(_drop(), tgedit.SKIPPED, tgedit.NOT_FOUND)
    assert tgedit_check._unseen(gone).status == tgedit_check.UNCHECKED
    kept = tgedit.Outcome(_edit('x'), tgedit.SKIPPED, tgedit.NOT_FOUND)
    assert tgedit_check._unseen(kept) is kept


def test_italic_reads_only_on_an_edit_with_new_words_and_no_link() -> None:
    """The key is a list of [offset, length] inside new, nothing else."""
    one = _parse(
        [
            {
                'post': 7,
                'action': 'edit',
                'old': 'a',
                'new': 'bcd',
                'italic': [[1, 2]],
            }
        ]
    )
    assert one.items[0].italic == ((1, 2),)
    base = {'post': 7, 'action': 'edit', 'old': 'a', 'new': 'bcd'}
    for extra in (
        {'italic': []},
        {'italic': [[0, 0]]},
        {'italic': [[-1, 1]]},
        {'italic': [[2, 2]]},
        {'italic': [[0]]},
        {'italic': 'x'},
        {'italic': [[0, 1]], 'link_to': SITE},
        {'italic': [[0, 1]], 'action': 'link'},
    ):
        with pytest.raises(tgedit.PackageError, match=r'italic'):
            _parse([{**base, **extra}])


def test_an_edit_with_italic_puts_italic_over_its_words_in_utf16() -> None:
    """The ranges count UTF-16 units of new and shift with later edits."""
    post = _post(f'{FIRE} LOUD title', (0, 2, 'emoji', ''))
    item = tgedit.Item(7, tgedit.EDIT, 'LOUD', 'quiet', italic=((0, 5),))
    plan = tgedit.plan_post(post, (item,), GUARD_EMOJI)
    assert plan.outcomes[0].status == tgedit.DRY_OK
    assert plan.text == f'{FIRE} quiet title'
    assert plan.italic == ((_units16(f'{FIRE} '), 5),)
    later = tgedit.plan_post(
        post, (item, _edit(FIRE, f'{FIRE}{FIRE}')), GUARD_EMOJI
    )
    assert _status(later)[0] == (tgedit.DRY_OK, '')


def test_a_later_edit_may_not_cut_across_the_new_italic() -> None:
    """Italic is an entity like any other: a cut over its edge is refused."""
    post = _post(f'{FIRE} LOUD title', (0, 2, 'emoji', ''))
    item = tgedit.Item(7, tgedit.EDIT, 'LOUD', 'quiet', italic=((0, 5),))
    plan = tgedit.plan_post(post, (item, _edit('et ti', 'X')), GUARD_EMOJI)
    assert _status(plan) == [
        (tgedit.DRY_OK, ''),
        (tgedit.SKIPPED, tgedit.FORMATTING),
    ]


def test_italic_becomes_a_telethon_italic_entity() -> None:
    """The written post carries a real italic entity, not marks in text."""
    from minion_core.adapters import userchat

    edit = userchat.Relinked('quiet title', (), italic=((0, 5),))
    post = userchat.Linked(1, 'LOUD title', (), (), (), (), ())
    ents = userchat._reentities(post, edit)
    assert [(type(e).__name__, e.offset, e.length) for e in ents] == [
        ('MessageEntityItalic', 0, 5)
    ]
