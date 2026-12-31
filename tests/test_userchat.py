# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The Telegram boundary: typed values in, typed values out, paced.

Runs against a fake client and never imports telethon -- which is itself
the point being tested. Every raw-request path is exercised elsewhere; here
we pin the three promises the adapter makes to everything above it: it
returns values rather than duck-typed objects, it degrades to an empty
answer instead of raising, and no request leaves without passing the gate.
"""

from __future__ import annotations

import ast
import asyncio
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from minion_core.adapters import userchat
from minion_core.pace import Gate
from minion_core.pace import Pace
from tests.conftest import install_telethon_stub

CHAT = -1001
MSG = 77
POST = 42
TWO = 2


@dataclass
class _Counting(Gate):
    """A gate that records what asked to pass, and never sleeps."""

    seen: list[str] = field(default_factory=list)

    async def wait(self, kind: str) -> None:
        """Record the kind instead of pacing it."""
        self.seen.append(kind)


def _gate() -> _Counting:
    """Return a gate that lets everything through, counting kinds."""
    return _Counting({}, Pace())


async def _answer(value: object) -> object:
    """Return ``value``, as an awaitable the fake client can hand back."""
    return value


async def _boom(_: object = None) -> object:
    """Fail the way an unreachable Telegram does."""
    msg = 'connection dead'
    raise OSError(msg)


def _account(**calls: object) -> userchat.Account:
    """Build an Account over a fake client exposing ``calls``."""
    return userchat.Account(SimpleNamespace(**calls), _gate())


def _message(**over: object) -> SimpleNamespace:
    """Return a Telethon-shaped message stub."""
    base = {
        'id': MSG,
        'chat_id': CHAT,
        'message': 'hi',
        'out': False,
        'sender_id': 5,
        'reply_to': SimpleNamespace(reply_to_msg_id=1, reply_to_top_id=9),
        'date': None,
        'reactions': None,
    }
    return SimpleNamespace(**{**base, **over})


# ------------------------------------------------------------- the values


def _id(value: int) -> SimpleNamespace:
    """Return a stub carrying just an id, as every send answer does."""
    return SimpleNamespace(id=value)


def test_the_sent_id_is_read_out_of_an_updates_envelope() -> None:
    """A raw send answers with an Updates envelope, not a Message.

    A convenience send hands back the Message; the raw request a THREADED
    reply needs hands back Updates, which has no id of its own -- the new
    id rides inside. Reading only the outer id would make a DELIVERED
    sticker report 0, which is the caller's signal that nothing landed,
    so the reply would go out a second time, flat.
    """
    inside = SimpleNamespace(updates=[SimpleNamespace(), _id(MSG)])
    nested = SimpleNamespace(updates=[SimpleNamespace(message=_id(MSG))])
    assert userchat._sent_id(_id(MSG)) == MSG
    assert userchat._sent_id(inside) == MSG
    assert userchat._sent_id(nested) == MSG
    assert userchat._sent_id(None) == 0


def test_a_send_that_did_not_go_out_reports_nothing() -> None:
    """A refused send answers 0, which is what re-queues the work."""
    account = _account(send_message=lambda *a, **k: _boom())
    assert asyncio.run(account.send(CHAT, userchat.Text('x'))) == 0


def test_a_first_level_comment_still_finds_its_post() -> None:
    """Msg.root falls back to reply_to_msg_id -- the common comment shape.

    A nested comment carries reply_to_top_id; a first-level one carries
    only reply_to_msg_id, and it names the same post. Reading just the
    first would root every top-level comment at 0, and the like engine
    matches a comment to a post BY that root -- so it would quietly stop
    answering exactly the comments people write most.
    """
    flat = _message(reply_to=SimpleNamespace(reply_to_msg_id=POST))
    account = _account(get_messages=lambda *a, **k: _answer([flat]))
    got = asyncio.run(account.history(CHAT, userchat.Slice(limit=1)))
    assert got[0].root == POST
    assert got[0].reply_to == POST


def test_a_message_that_answers_nothing_has_no_root() -> None:
    """A plain message roots at 0, so it can never match a tracked post."""
    account = _account(
        get_messages=lambda *a, **k: _answer([_message(reply_to=None)])
    )
    got = asyncio.run(account.history(CHAT, userchat.Slice(limit=1)))
    assert got[0].root == 0


def test_a_message_becomes_a_typed_msg() -> None:
    """The 16 getattr reads this replaces collapse into one conversion."""
    account = _account(get_messages=lambda *a, **k: _answer([_message()]))
    got = asyncio.run(account.history(CHAT, userchat.Slice(limit=1)))
    assert got == [
        userchat.Msg(
            id=MSG,
            chat_id=CHAT,
            text='hi',
            sender_id=5,
            reply_to=1,
            root=9,
        )
    ]


def test_our_own_reaction_is_read_from_the_tally() -> None:
    """chosen_order is the reliable "we already reacted here" signal.

    recent_reactions is capacity-capped, so it is only the fallback -- a
    popular comment pushes our entry out of it.
    """
    tally = SimpleNamespace(
        results=[SimpleNamespace(chosen_order=0)], recent_reactions=[]
    )
    assert userchat._mine(tally) is True
    old = SimpleNamespace(
        results=[SimpleNamespace(chosen_order=None)],
        recent_reactions=[SimpleNamespace(my=True)],
    )
    assert userchat._mine(old) is True
    assert userchat._mine(None) is False


def test_an_entity_becomes_a_typed_peer() -> None:
    """Missing name fields read as empty strings, never as None."""
    raw = SimpleNamespace(id=5, username='alice', title=None)
    account = _account(get_entity=lambda _: _answer(raw))
    got = asyncio.run(account.peer(5))
    assert got == userchat.Peer(id=5, username='alice')


def test_an_admin_log_row_becomes_a_member_event() -> None:
    """joined_invite counts as a join, as the greeter has always assumed."""
    row = SimpleNamespace(id=3, user_id=7, joined_invite=True, left=False)
    assert userchat._event(row) == userchat.MemberEvent(
        id=3, user_id=7, joined=True
    )


# --------------------------------------------------------- the degradation


def test_a_failed_read_is_an_empty_list_not_an_exception() -> None:
    """Callers deal in values; the transport's failure stops here."""
    account = _account(get_messages=lambda *a, **k: _boom())
    assert asyncio.run(account.history(CHAT, userchat.Slice())) == []


def test_a_failed_lookup_is_none() -> None:
    """An unresolvable peer is None, so the caller can show the raw id."""
    account = _account(get_entity=lambda _: _boom())
    assert asyncio.run(account.peer(5)) is None


def test_a_failed_send_reports_zero() -> None:
    """A post that did not go out returns 0, so the caller can re-queue."""
    account = _account(send_message=lambda *a, **k: _boom())
    assert asyncio.run(account.send(CHAT, userchat.Text('x'))) == 0


def _queued_edit(account: userchat.Account) -> bool:
    """Edit one scheduled message through ``account``; return its answer."""
    when = datetime(2027, 1, 6, 9, 12, tzinfo=UTC)
    text = userchat.Text('new words', schedule=when)
    return asyncio.run(account.edit_scheduled(CHAT, MSG, text))


def test_a_scheduled_edit_without_a_returned_message_still_took() -> None:
    """Telethon hands back None for an edit of a scheduled message.

    The answer carries UpdateNewScheduledMessage, which edit_message
    cannot map to a request without a random_id, so the edit that took
    returns no message. Reading that as a failure left the register with
    the old text, and the next pass took our own edit for the owner's.
    """
    account = _account(edit_message=lambda *a, **k: _answer(None))
    assert _queued_edit(account) is True


def test_a_scheduled_edit_that_raised_did_not_take() -> None:
    """Only an error says the edit was refused."""
    account = _account(edit_message=lambda *a, **k: _boom())
    assert _queued_edit(account) is False


def test_a_flood_widens_the_gate() -> None:
    """A FloodWait is fed back into the pace, not just logged."""

    async def flood(*_: object, **__: object) -> object:
        raise FloodWaitError

    class FloodWaitError(Exception):
        """Named as Telethon names it, since that is what is matched."""

    account = _account(get_entity=flood)
    asyncio.run(account.peer(5))
    assert account.gate.slack(userchat.READ) > 1.0


# ---------------------------------------------------------------- the gate


def test_every_request_kind_passes_the_gate() -> None:
    """Nothing leaves without asking first -- the whole point of one door."""
    account = _account(
        get_me=lambda: _answer(SimpleNamespace(id=1)),
        get_entity=lambda _: _answer(SimpleNamespace(id=1)),
        get_messages=lambda *a, **k: _answer([]),
        send_message=lambda *a, **k: _answer(SimpleNamespace(id=2)),
    )

    async def go() -> None:
        await account.me()
        await account.peer(5)
        await account.history(CHAT, userchat.Slice())
        await account.send(CHAT, userchat.Text('x'))
        await account.dm(5, userchat.Text('x'))

    asyncio.run(go())
    gate: _Counting = account.gate  # type: ignore[assignment]
    assert gate.seen == [
        userchat.PROBE,
        userchat.READ,
        userchat.READ,
        userchat.WRITE,
        userchat.DM,
    ]


def test_dm_is_paced_apart_from_ordinary_writes() -> None:
    """DMs from a user account are the top ban trigger, so they get a lane."""
    gate = userchat.paces({})
    assert gate.paces[userchat.DM].min_gap_sec > (
        gate.paces[userchat.WRITE].min_gap_sec
    )
    assert gate.paces[userchat.DM].per_minute < (
        gate.paces[userchat.WRITE].per_minute
    )


# ----------------------------------------------------- nothing slips past


def _account_methods() -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Every method defined on the Account class, from its source."""
    source = Path(userchat.__file__).read_text(encoding='ascii')
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef) and node.name == 'Account':
            return [
                child
                for child in node.body
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
    msg = 'Account class not found'
    raise AssertionError(msg)


def _touches_client(method: ast.AST) -> bool:
    """Whether a method reaches self.client anywhere in its body."""
    return any(
        isinstance(node, ast.Attribute)
        and node.attr == 'client'
        and isinstance(node.value, ast.Name)
        and node.value.id == 'self'
        for node in ast.walk(method)
    )


def _waits(method: ast.AST) -> bool:
    """Whether a method routes through _call, or waits on the gate itself."""
    return any(
        isinstance(node, ast.Attribute) and node.attr in {'_call', 'wait'}
        for node in ast.walk(method)
    )


def test_no_request_leaves_without_passing_the_gate() -> None:
    """Structural: every Account method that uses the client is paced.

    This is the property the whole adapter exists for, and it cannot be
    tested by calling things -- a new method that forgets the gate would
    simply work, and the account would quietly send at whatever rate the
    caller felt like. So it is checked by reading the code: touching
    self.client obliges a method to go through _call or await the gate.

    on_message is the one exception and is named here rather than
    excluded by a rule, because it REGISTERS a handler; Telegram pushes
    those to us, and pacing what someone else sends is meaningless.
    """
    unpaced = [
        method.name
        for method in _account_methods()
        if _touches_client(method) and not _waits(method)
    ]
    assert unpaced == ['on_message']


# ------------------------------------------------------ custom emoji sets


@dataclass
class _Sets:
    """A fake client answering the two emoji-set requests by their name."""

    answers: dict[str, object]
    asked: list[str] = field(default_factory=list)

    def __call__(self, request: object) -> object:
        """Answer one raw request; an unknown one fails as Telegram would."""
        name = type(request).__name__
        self.asked.append(name)
        if name not in self.answers:
            return _boom()
        return _answer(self.answers[name])


def _emoji_doc(ident: int, alt: str) -> SimpleNamespace:
    """Return a custom-emoji document with its fallback glyph."""
    attr = type('DocumentAttributeCustomEmoji', (), {'alt': alt})()
    return SimpleNamespace(id=ident, attributes=[attr])


def test_emoji_sets_reads_each_installed_set_glyph_by_glyph() -> None:
    """Every installed set comes back with its names and (id, glyph)."""
    install_telethon_stub()
    head = SimpleNamespace(id=1, access_hash=2, short_name='Pack', title='P')
    client = _Sets(
        {
            'GetEmojiStickersRequest': SimpleNamespace(sets=[head]),
            'GetStickerSetRequest': SimpleNamespace(
                documents=[_emoji_doc(777, 'x'), _emoji_doc(778, 'y')]
            ),
        }
    )
    account = userchat.Account(client, _gate())
    got = asyncio.run(account.emoji_sets())
    assert got == [
        userchat.EmojiSet('Pack', 'P', (('777', 'x'), ('778', 'y')))
    ]


def test_emoji_sets_is_none_when_any_read_fails() -> None:
    """A set that cannot be read makes the answer None, not a short list."""
    install_telethon_stub()
    head = SimpleNamespace(id=1, access_hash=2, short_name='Pack', title='P')
    client = _Sets({'GetEmojiStickersRequest': SimpleNamespace(sets=[head])})
    account = userchat.Account(client, _gate())
    assert asyncio.run(account.emoji_sets()) is None
    assert (
        asyncio.run(userchat.Account(_Sets({}), _gate()).emoji_sets()) is None
    )


def test_an_albums_thread_hangs_off_its_oldest_copy() -> None:
    """Telegram lists the copies newest first; only the oldest has replies."""
    install_telethon_stub()
    copies = [SimpleNamespace(id=n, chat_id=CHAT) for n in (903, 902, 901)]
    found = SimpleNamespace(messages=copies)
    client = _Sets({'GetDiscussionMessageRequest': found})
    account = userchat.Account(client, _gate())
    got = asyncio.run(account.discussion_thread(CHAT, POST))
    assert got == (CHAT, 901)
