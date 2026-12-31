# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The Telethon userbot host: wire the engines, dispatch events, run the loops.

One Telegram USER account behaving like a person across several engines:

    * aggregator -- publishes the posts the site composed and approved,
      each once, as written (``glue/aggregator.py`` + the pure logic in
      ``core/siteposts.py``);
    * reactions -- reacts to/replies to commenters
      (``engines/reactions.py``, ``glue/reactions.py``);
    * stories, greeter, comod, users -- story viewing, welcome DMs, the
      supporter cabinet, the audience DB.

This module is only the HOST. ``__init__`` loads the constants and builds the
active profile; ``_build_profile`` wires every engine to its own live/test
mode (``glue/profiles.py``); ``handle`` routes each incoming event to the
command dispatcher and the reaction engine; and the status loop publishes
the approved posts and runs the self-healing watchdog heartbeat. Each
engine's own behaviour lives in its module, not here.

Configuration is two sources with no overlap. The ENV carries only deploy
knobs -- credentials (TELEGRAM_API_ID/HASH, optional TELEGRAM_PASSWORD) and the
chats (SOURCE_CHAT_ID, comma-separated TARGET_CHAT_ID). Everything BEHAVIOURAL
lives in ``aggregator_constants.json`` (non-ASCII, so texts and emoji fit).
Runtime state persists per profile (``aggregator_state.json`` and the
per-engine ``*_state.json``) and is restored on start, so a restart loses
nothing. The session file and state default to ``<DRIVE>/bots/aggregator/``
(DRIVE is the library root: Google Drive on Windows, ``/data`` in the NAS
container); override with TELEGRAM_SESSION_FILE / AGGREGATOR_STATE_DIR.

Entry point: ``python -m minions.userbot.main``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sqlite3
import threading
import time
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from minion_core.adapters import userchat
from minions.userbot.core import codec
from minions.userbot.core import render
from minions.userbot.core import state
from minions.userbot.core.config import CONSTANTS_FILE
from minions.userbot.core.config import apply_persona
from minions.userbot.core.config import backup_base
from minions.userbot.core.config import load_config
from minions.userbot.core.config import load_constants
from minions.userbot.core.config import load_env
from minions.userbot.core.config import load_poster_params
from minions.userbot.core.config import load_runtime
from minions.userbot.core.config import read_json
from minions.userbot.core.config import resolve_session_backup
from minions.userbot.core.config import resolve_session_path
from minions.userbot.core.config import resolve_state_dir
from minions.userbot.core.draftfiles import LEDGER_FILE as DRAFT_FILES_LEDGER
from minions.userbot.core.drafttranscripts import (
    LEDGER_FILE as DRAFT_TRANSCRIPTS_LEDGER,
)
from minions.userbot.core.history import REQUEST_FILE
from minions.userbot.core.runtime import configure_logging
from minions.userbot.core.runtime import memory_report
from minions.userbot.core.runtime import touch_health
from minions.userbot.core.runtime import watchdog
from minions.userbot.core.state import Database
from minions.userbot.core.state import StateStore
from minions.userbot.engines import comod
from minions.userbot.engines import greeter
from minions.userbot.engines import reactions
from minions.userbot.engines import stories
from minions.userbot.engines import users
from minions.userbot.engines.premium_emoji import PremiumMessage
from minions.userbot.engines.premium_emoji import build_premium_message
from minions.userbot.glue.aggregator import PosterDeps
from minions.userbot.glue.aggregator import SitePoster
from minions.userbot.glue.commands import CommandRouter
from minions.userbot.glue.comments import CommentCounter
from minions.userbot.glue.comments import CounterDeps
from minions.userbot.glue.comod import Cabinet
from minions.userbot.glue.comod import CabinetDeps
from minions.userbot.glue.dmreplies import DmReplies
from minions.userbot.glue.dmreplies import ReplyDeps
from minions.userbot.glue.draftfiles import DraftFiles
from minions.userbot.glue.draftfiles import FileDeps
from minions.userbot.glue.drafts import DraftDeps
from minions.userbot.glue.drafts import DraftReader
from minions.userbot.glue.grid import JOURNAL_FILE as GRID_JOURNAL
from minions.userbot.glue.grid import GridDeps
from minions.userbot.glue.grid import GridKeeper
from minions.userbot.glue.grid import load_grid_params
from minions.userbot.glue.history import ExportDeps
from minions.userbot.glue.history import HistoryExport
from minions.userbot.glue.linkbook import BOOK_FILE
from minions.userbot.glue.linkbook import LinkBook
from minions.userbot.glue.links import STATE_FILE as LINKS_FILE
from minions.userbot.glue.links import LinkDeps
from minions.userbot.glue.links import LinkKeeper
from minions.userbot.glue.links import load_link_params
from minions.userbot.glue.nativesched import STATE_FILE as NATIVE_STATE
from minions.userbot.glue.nativesched import NativeDeps
from minions.userbot.glue.nativesched import NativeSchedule
from minions.userbot.glue.profiles import ServiceModes
from minions.userbot.glue.reactions import CommentDeps
from minions.userbot.glue.reactions import CommentWatch
from minions.userbot.glue.schedprobe import MARKER_FILE as PROBE_MARKER
from minions.userbot.glue.schedprobe import ProbeDeps
from minions.userbot.glue.schedprobe import ScheduleProbe
from minions.userbot.glue.status import STATUS_WARM_PEERS
from minions.userbot.glue.status import StatusReport
from minions.userbot.glue.stories import StoryDeps
from minions.userbot.glue.stories import StoryWatch
from minions.userbot.glue.tgedit import CATALOG_FILE as TGEDIT_CATALOG
from minions.userbot.glue.tgedit import JOURNAL_FILE as TGEDIT_JOURNAL
from minions.userbot.glue.tgedit import OUTBOX_DIR
from minions.userbot.glue.tgedit import REPORT_FILE as TGEDIT_REPORT
from minions.userbot.glue.tgedit import STATE_FILE as TGEDIT_FILE
from minions.userbot.glue.tgedit import ChannelEditor
from minions.userbot.glue.tgedit import EditDeps
from minions.userbot.glue.tgedit import load_edit_params
from minions.userbot.glue.tgedit import read_feed
from minions.userbot.glue.users import AudienceDeps
from minions.userbot.glue.users import AudienceLog

if TYPE_CHECKING:
    from minions.userbot.core.models import Config

log = logging.getLogger('userbot')

# How often to log the pending videos and what each still awaits.
STATUS_INTERVAL = 60


class Userbot:
    """The Telethon userbot host: wires the services and runs the loops.

    A thin assembly. Every behaviour lives in an object this class holds --
    ``aggregator`` posts, ``comment_watch`` reacts, ``story_watch`` views,
    ``greeter`` DMs, ``audience`` records, ``cabinet`` runs /comod, ``modes``
    owns the live/test lifecycle and ``report`` renders /status. The host
    itself only builds them, routes each incoming event, and runs the
    status/heartbeat loop.
    """

    def __init__(self, account: userchat.Account, config: Config) -> None:
        """Load the constants and assemble every service."""
        here = Path(__file__)
        self.config = config
        self.consts = load_constants(here.with_name(CONSTANTS_FILE))
        self.settings = read_json(here.with_name(CONSTANTS_FILE))
        apply_persona(self.settings)  # one persona clock, shared by all
        # State is per PROFILE (live vs test): each mode has its OWN channel
        # AND its own state files (reactions, greeter, posted, dedup), so a
        # test run
        # never touches live state and any future stateful feature is isolated
        # for free. The active mode is a marker in the base state dir; live
        # uses that dir (unchanged), test a 'test/' subdir under it.
        self.modes = ServiceModes(self, resolve_state_dir(here.parent))
        self.report = StatusReport(self)
        self.router = CommandRouter(self)
        self._dbs: dict[Path, Database] = {}
        self.greeter_task: asyncio.Task[None] | None = None
        self.rescan_task: asyncio.Task[None] | None = None
        self.stories_task: asyncio.Task[None] | None = None
        self.links_task: asyncio.Task[None] | None = None
        self.tgedit_task: asyncio.Task[None] | None = None
        self.grid_task: asyncio.Task[None] | None = None
        self.comments_task: asyncio.Task[None] | None = None
        self.dm_replies_task: asyncio.Task[None] | None = None
        self.drafts_task: asyncio.Task[None] | None = None
        self.draft_files_task: asyncio.Task[None] | None = None
        self.history_task: asyncio.Task[None] | None = None
        self.probe_task: asyncio.Task[None] | None = None
        self.startup_task: asyncio.Task[None] | None = None
        rt = codec.section(self.settings, 'runtime')
        # One door to Telegram, one gate in front of it: every service this
        # host builds is handed the same account, so there is no second way
        # out and nothing that skips the pacing.
        self.account = account
        self._probe_timeout = codec.num(rt.get('probe_timeout_sec'), 30.0)
        # The liveness probe (get_me) is the only ALWAYS-ON Telegram request;
        # firing it every 60s status tick hammered the server for no reason.
        # Space it to its own gentler cadence -- still well inside the watchdog
        # window -- while the 60s tick keeps doing its LOCAL bookkeeping
        # (uptime learning, pending log) at full resolution.
        self._probe_interval = codec.num(rt.get('probe_interval_sec'), 300.0)
        self._last_probe = 0.0
        # Gentle-to-Drive backup: when a backup target exists (live state was
        # redirected off a synced Drive via LOCAL_STATE_DIR), the live DBs
        # coalesce their commits and a loop mirrors them to Drive this often.
        self._backup_base = backup_base()
        self._backup_interval = codec.num(
            rt.get('drive_backup_interval_sec'), 14400.0
        )
        # The one loop that did not publish its next run; /status shows it
        # beside the others so a stalled tick is visible, not inferred.
        self.next_tick = 0.0
        self.build_profile()

    def _db(self, where: Path) -> Database:
        """Return one profile directory's state database, opening it once.

        Keyed by DIRECTORY, because a service's directory follows its own
        mode: flipping stories to test must open the test file, while the
        live one stays open for whoever is still live. Older state files are
        folded in the first time a directory is opened.
        """
        db = self._dbs.get(where)
        if db is None:
            self._restore_profile(where)  # from Drive if local is empty
            state.adopt(where)  # fold any older shape in, once
            db = Database(where / state.DB_NAME)
            if self._backup_base is not None:
                db.set_coalesce(on=True)  # spare Drive: commit on a timer
            self._dbs[where] = db
        return db

    def _backup_dir(self, where: Path) -> Path | None:
        """Return the Drive backup dir mirroring live profile dir ``where``."""
        if self._backup_base is None:
            return None
        return (
            self._backup_base / where.name
            if where.name == 'test'
            else (self._backup_base)
        )

    def _restore_profile(self, where: Path) -> None:
        """Seed a cold local profile from its Drive backup, if any.

        Only when the live DB is absent (a fresh machine) and the Drive copy
        exists: the live disk always wins once it has a file, so a restore
        never overwrites newer local state.
        """
        bdir = self._backup_dir(where)
        if bdir is None:
            return
        live_db = where / state.DB_NAME
        backup_db = bdir / state.DB_NAME
        if live_db.exists() or not backup_db.exists():
            return
        where.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup_db, live_db)
        for extra in bdir.glob('*.json'):  # service modes etc.
            shutil.copy2(extra, where / extra.name)

    def backup_state(self, session_path: Path) -> None:
        """Mirror the live state (DBs, sidecar JSON, session) to Drive.

        Best-effort and consistent: each DB via SQLite's online backup, the
        small JSON sidecars by copy, the telethon session by a hot SQLite
        copy. A failure on one file is logged and skipped, never fatal.
        """
        if self._backup_base is None:
            return
        for where, db in list(self._dbs.items()):
            self._mirror_profile(where, db)
        sbackup = resolve_session_backup()
        if sbackup is not None:
            _backup_sqlite(
                Path(f'{session_path}.session'),
                Path(f'{sbackup}.session'),
            )

    def _mirror_profile(self, where: Path, db: Database) -> None:
        """Mirror one profile's DB + sidecar JSON to its Drive backup dir."""
        bdir = self._backup_dir(where)
        if bdir is None:
            return
        try:
            db.backup_to(bdir / state.DB_NAME)
        except (OSError, sqlite3.Error) as exc:
            log.warning('backup: state mirror failed for %s: %r', where, exc)
        for extra in where.glob('*.json'):
            try:
                shutil.copy2(extra, bdir / extra.name)
            except OSError as exc:
                log.warning('backup: %s not mirrored: %r', extra, exc)

    def flush_state(self) -> None:
        """Commit any coalesced writes across every open profile DB."""
        for db in list(self._dbs.values()):
            db.flush()

    def database(self, service: str) -> Database:
        """Return the state database of one service's profile directory.

        Public because identity is not per-service: /who reads ``actors``,
        which every service in that directory shares, so it needs the file
        rather than one service's view of it.
        """
        return self._db(self.modes.service_dir(service))

    def _store(self, service: str, where: Path | None = None) -> StateStore:
        """Return one service's view of its profile's state database.

        The view knows its own name, so nothing downstream passes it -- an
        engine reads and writes as though it owned the file.
        """
        pdir = self.modes.service_dir(service) if where is None else where
        return self._db(pdir).store(service)

    def build_profile(self) -> None:
        """(Re)bind every service to ITS OWN mode -- dir, enabled, channel.

        Each service is off/test/live independently (``self.modes``): test
        state lives in ``base/test``, live in ``base``, off builds it inert
        (``enabled=False``, the loop still runs but no-ops). The poster's
        containers and ``live_targets`` follow the aggregator's mode; the
        greeter's channel follows the greeter's. ``start_profile`` then
        hydrates each from its own files.
        """
        self.mode = self.modes.mode_of('aggregator')
        pdir = self.modes.service_dir('aggregator')
        # A service is enabled when its mode is not 'off'.
        # The params are frozen, so the flag is swapped via replace.
        reaction_params = replace(
            reactions.load_reaction_params(self.settings),
            enabled=self.modes.enabled('reactions'),
        )
        self.reactions = reactions.ReactionBrain(
            reaction_params, self._store('reactions')
        )
        self.comment_watch = CommentWatch(
            CommentDeps(
                account=self.account,
                brain=self.reactions,
                targets=self.live_targets,
                announce=self._send_status,
                glyphs=self.report.glyphs(),
                human_words=self.consts.human_words,
                rescan_sec=self.modes.rescan_interval(
                    self.modes.mode_of('reactions')
                ),
            )
        )
        # Story viewer: watches friends'/contacts' stories the way a person
        # does -- a glance now and then, no reactions -- with its own
        # per-service seen set and view log. Poll cadence follows its mode.
        story_params = replace(
            stories.load_story_params(
                self.settings, self.modes.mode_of('stories')
            ),
            enabled=self.modes.enabled('stories'),
        )
        self.stories = stories.StoryBrain(story_params, self._store('stories'))
        self.story_watch = StoryWatch(
            StoryDeps(
                account=self.account,
                brain=self.stories,
                source=self.config.source,
                learn=self._learn,
                name=self._name,
            )
        )
        # Audience log: its own SQLite file per mode, so live and test
        # audiences never mix. Config lives in the 'users' JSON section.
        ucfg = codec.engine(self.settings, 'users')
        self.audience = AudienceLog(
            AudienceDeps(
                account=self.account,
                source=self.config.source,
                store=users.UserStore(
                    self._db(self.modes.service_dir('users')).conn
                ),
                watched=lambda: {c for c, _ in self.reactions.posts},
                enabled=self.modes.enabled('users'),
                store_text=bool(ucfg.get('store_message_text', True)),
                enrich=bool(ucfg.get('enrich', True)),
            )
        )
        gchannel = self.modes.channel_for(self.modes.mode_of('greeter'))
        greeter_params = replace(
            greeter.load_greeter_params(
                self.settings, gchannel, self.modes.mode_of('greeter')
            ),
            enabled=self.modes.enabled('greeter'),
        )
        self.greeter = greeter.Greeter(
            self.account,
            greeter_params,
            greeter.GreeterIO(
                self._store('greeter'),
                self.audience.note_membership,
            ),
        )
        # The site composes and approves the post; the poster reads the
        # public feed and publishes it as written.
        poster_params = load_poster_params(self.settings)
        self.aggregator = SitePoster(
            PosterDeps(
                account=self.account,
                store=self._store('aggregator', pdir),
                targets=self.live_targets,
                on_posted=self.comment_watch.on_posted,
                feed=read_feed(poster_params.feed_url, site_token()),
                params=poster_params,
                mode=self.mode,
            )
        )
        # Share links looked up and short addresses that work: shared by the
        # link keeper and the scheduler, which compares texts through it.
        link_params = load_link_params(self.settings)
        book = LinkBook(pdir / BOOK_FILE, link_params.domain)
        book.load()
        # The posts planned ahead wait in Telegram's own scheduled messages
        # (site task 784); off until ``native_schedule`` is true.
        self.aggregator.native = NativeSchedule(
            NativeDeps(
                account=self.account,
                store=self.aggregator.deps.store,
                targets=self.live_targets,
                send=self.aggregator.send_post,
                state_file=pdir / NATIVE_STATE,
                enabled=poster_params.native_schedule,
                outbox=pdir / OUTBOX_DIR,
                canonical=book.canonical,
            )
        )
        # Link keeper: rewrites raw video links in the profile's channel to
        # trackable short ones. Its own off/dry/on mode lives in links.json
        # in the poster's dir and ships as dry (report only).
        self.links = LinkKeeper(
            LinkDeps(
                account=self.account,
                channel=lambda: self.live_targets()[0],
                say=self.say,
                path=pdir / LINKS_FILE,
                params=link_params,
                book=book,
            )
        )
        self.links.load()
        # Channel editor: applies the packages of the site's feed
        # (engines.tgedit.feed_url); engines.tgedit.mode says off/dry/on.
        tgedit_params = load_edit_params(self.settings)
        self.tgedit = ChannelEditor(
            EditDeps(
                account=self.account,
                channel=lambda: self.live_targets()[0],
                feed=read_feed(tgedit_params.feed_url),
                path=pdir / TGEDIT_FILE,
                journal=pdir / TGEDIT_JOURNAL,
                catalog=pdir / TGEDIT_CATALOG,
                params=tgedit_params,
                report=pdir / TGEDIT_REPORT,
                outbox=pdir / OUTBOX_DIR,
            )
        )
        self.tgedit.load()
        # Grid keeper: adds a network that came out after the post to its
        # "watch" grid, from the site's posts feed (engines.grid).
        grid_params = load_grid_params(self.settings)
        self.grid = GridKeeper(
            GridDeps(
                account=self.account,
                channel=lambda: self.live_targets()[0],
                feed=read_feed(grid_params.feed_url),
                journal=pdir / GRID_JOURNAL,
                params=grid_params,
            )
        )
        # Comment counter: the channel's per-post comment counts, written
        # to the outbox for the site (the public page the site reads has
        # none). Read-only, so it has no mode of its own.
        self.comments = CommentCounter(
            CounterDeps(
                account=self.account,
                channel=lambda: self.live_targets()[0],
                outbox=pdir / OUTBOX_DIR,
            )
        )
        # DM replies: what the addressees of the site's tg_dm answered,
        # written to the outbox for the site. Read-only; reads only the
        # chats the tg-edit journal shows a dm to.
        self.dm_replies = DmReplies(
            ReplyDeps(
                account=self.account,
                journal=pdir / TGEDIT_JOURNAL,
                outbox=pdir / OUTBOX_DIR,
            )
        )
        # Draft reader: Tema's half-ready posts from the closed @draft_tg,
        # written to the outbox for the site. Read-only, like the counter.
        # Their pictures go one at a time (glue/draftfiles.py): the next
        # one waits for the site's receipt in the poster's feed. The words
        # of a voice note or a circle come from Telegram Premium.
        self.draft_files = DraftFiles(
            FileDeps(
                account=self.account,
                feed=read_feed(poster_params.feed_url, site_token()),
                outbox=pdir / OUTBOX_DIR,
                ledger=pdir / DRAFT_FILES_LEDGER,
            )
        )
        self.drafts = DraftReader(
            DraftDeps(
                account=self.account,
                outbox=pdir / OUTBOX_DIR,
                on_read=self.draft_files.see,
                transcripts=pdir / DRAFT_TRANSCRIPTS_LEDGER,
            )
        )
        # History export: one read of the channel's past posts per request
        # file (task 741), written to the outbox. Read-only.
        self.history = HistoryExport(
            ExportDeps(
                account=self.account,
                channel=lambda: self.live_targets()[0],
                request=pdir / REQUEST_FILE,
                outbox=pdir / OUTBOX_DIR,
            )
        )
        # One-off /probe_schedule: Telegram's scheduled-message limits.
        self.probe = ScheduleProbe(
            ProbeDeps(
                account=self.account,
                say=self.say,
                outbox=pdir / OUTBOX_DIR,
                marker=pdir / PROBE_MARKER,
            )
        )
        # The cabinet ("shkaf"): command-only, so it rides the poster's dir.
        self.cabinet = Cabinet(
            CabinetDeps(
                account=self.account,
                chat=self.config.source,
                roster=comod.CabinetRoster(self._store('comod', pdir)),
                params=comod.load_comod_params(self.settings),
                work_dir=pdir,
            )
        )

    async def handle(self, msg: userchat.Msg) -> None:
        """Dispatch one message: a /command or a comment.

        Commands (/emojis, /status) work from ANY chat and for ANYONE and
        always render into the source chat; the reaction engine watches
        replies to our own posts (any chat).
        """
        text = msg.text.strip().lower()
        if await self._operator_command(msg, text) or await self.router.handle(
            text
        ):
            return
        if await self.router.nudge_unknown(msg, text):
            return
        self.audience.record_message(msg)
        if self.reactions.params.enabled:
            self.comment_watch.on_message(msg)

    async def _operator_command(self, msg: userchat.Msg, text: str) -> bool:
        """Run an operator-only command (the link keeper's), else False.

        /links_on edits the channel, so unlike /status it is not a word for
        anyone anywhere: only the source (control) chat may say it.
        """
        if msg.chat_id != self.config.source:
            return False
        return await self.links.command(text) or await self.probe.command(text)

    async def status_report(self) -> None:
        """Post the pending/posted/reaction diagnostics to the source chat."""
        await self._send_status(self.report.text(await self.peer_actors()))
        log.info('sent status report to %s', self.config.source)

    async def _send_status(self, text: str) -> None:
        """Send an operator report, rendering its premium-emoji markup.

        /status, /requeue and /reactnow embed `<tg-emoji>` tags for the
        chosen reactions/likes and the pool previews; build_premium_message
        turns them into custom-emoji spans, so the REAL premium emoji show
        (a non-premium viewer still sees the fallback glyph). Text without
        tags sends plain.
        """
        await self.show(build_premium_message(text))

    async def show(self, message: PremiumMessage) -> None:
        """Send an already-composed premium message to the operator."""
        await self.account.send(
            self.config.source,
            userchat.Text(message.text, message.spans),
        )

    async def say(self, text: str) -> None:
        """Send a plain operator line to the source chat."""
        await self.account.send(self.config.source, userchat.Text(text))

    async def peer_actors(self) -> dict[int, state.Actor]:
        """Return who everyone /status names is, resolving what we lack.

        The report is handed FIELDS, not display strings, and composes what
        each of its sections wants (``core/render.name`` for a list of
        people, ``tagged`` for the routing lines, which are read to
        configure chats and want the id). A single string could not serve
        both, which is why the id used to be baked in at resolve time and
        stripped back off at render time.
        """
        chats = {self.config.source, *self.config.targets}
        if self.config.test_target:
            chats.add(self.config.test_target)
        chats |= {chat for chat, _ in self.reactions.posts}
        chats |= {v.peer_id for v in self.story_watch.pending}
        for chat_id in chats:
            await self._learn(chat_id)
        people = await self._warm_people()
        return self._actors([*chats, *people])

    async def _warm_people(self) -> list[int]:
        """Resolve a FEW of the people /status is about to name; return all.

        The glance and the two warmth readouts list people we may never
        have opened, and resolving every one of them each minute is exactly
        the burst the request gate exists to prevent. A bounded handful per
        report, and a few reports in the whole list is known and costs
        nothing again.
        """
        shown: list[int] = []
        if self.reactions.params.enabled:
            shown += [w.peer_id for w in self.reactions.warmth()]
        if self.stories.params.enabled:
            shown += [w.peer_id for w in self.stories.warmth()]
            shown += [r.peer_id for r in self.stories.last_glance.peers]
        shown = list(dict.fromkeys(shown))
        known = self._actors(shown)
        for peer_id in [p for p in shown if p not in known][
            :STATUS_WARM_PEERS
        ]:
            await self._learn(peer_id)
        return shown

    def _actors(self, peer_ids: list[int]) -> dict[int, state.Actor]:
        """Return what every open profile database knows about these peers.

        Merged across the open databases because a service in test keeps its
        own file: the same person may be known in one and not the other, and
        who they are does not depend on which profile met them first.
        """
        found: dict[int, state.Actor] = {}
        for db in self._dbs.values():
            found.update(db.actors(peer_ids))
        return found

    async def _learn(self, chat_id: int) -> str:
        """Resolve a chat through Telegram, record WHO it is, and name it.

        Returns the readable name (empty when the peer cannot be reached).
        Writes to every open profile database: identity is the same fact
        wherever it is read, and each profile keeps its own copy of it.
        """
        peer = await self.account.peer(chat_id)
        if peer is None:
            return ''
        actor = state.Actor(
            peer_id=chat_id,
            kind='chat' if chat_id < 0 else 'user',
            username=peer.username,
            title=peer.title,
            first_name=peer.first_name,
            last_name=peer.last_name,
            phone=peer.phone,
        )
        for db in self._dbs.values():
            db.note_actor(actor)
        return render.name(actor)

    def _name(self, peer_id: int) -> str:
        """Return what we already know a peer as, without asking Telegram."""
        found = self._actors([peer_id]).get(peer_id)
        return render.name(found) if found is not None else ''

    async def status_loop(self) -> None:
        """Publish approved posts, learn uptime, beat the watchdog."""
        while True:
            self.next_tick = time.time() + STATUS_INTERVAL
            await asyncio.sleep(STATUS_INTERVAL)
            now = time.time()
            await self._maybe_probe(now)
            if self.reactions.params.enabled:
                self.reactions.mark_alive(now)  # learn actual on-hours
            await self.aggregator.poll(now)

    def next_probe(self) -> float:
        """Return when the liveness probe fires next (0 before the first)."""
        if not self._last_probe:
            return 0.0
        return self._last_probe + self._probe_interval

    async def _maybe_probe(self, now: float) -> None:
        """Probe Telegram only every _probe_interval, not every 60s tick.

        The liveness check is the sole always-on request, so spacing it stops
        it hammering the server while the stamp still lands well inside the
        watchdog window. The marker advances even on failure, so a wedged link
        is retried gently on the next interval, never in a tight loop.
        """
        if now - self._last_probe >= self._probe_interval:
            self._last_probe = now
            await self._heartbeat()

    def live_targets(self) -> tuple[int, ...]:
        """Post destination for the active profile.

        Test: TEST_CHAT_ID, or the source control chat if it is unset. Live:
        the configured targets. Every channel-touching part reads this, so
        the whole bot follows the profile.
        """
        if self.mode == 'test':
            return (self.config.test_target or self.config.source,)
        return self.config.targets

    async def _heartbeat(self) -> None:
        """Prove end-to-end liveness, then refresh the watchdog heartbeat.

        A cheap Telegram round-trip (``get_me``) under a timeout: on success we
        are both loop-alive AND actually talking to Telegram, so we stamp the
        health file. On a hang/timeout we skip the stamp, letting the file age
        until the watchdog thread restarts the process. Reaching this line at
        all already proves the event loop is not stalled.
        """
        try:
            alive = await asyncio.wait_for(
                self.account.me(), timeout=self._probe_timeout
            )
        except TimeoutError:
            alive = None
        if alive is None:
            log.warning('watchdog: liveness probe failed; heartbeat stale')
            return
        touch_health()


def site_token() -> str:
    """Return the userbot's site role token ('' when unset: anonymous reads).

    Read when the poster is built, after ``load_env``.
    """
    return os.environ.get('SITE_BOARD_TOKEN', '').strip()


def _login(session: Path, api_id: str, api_hash: str) -> userchat.Login:
    """Build the session credentials, flood knob included."""
    rt = load_runtime()
    threshold = codec.num(
        rt.get('flood_sleep_threshold_sec'), userchat.DEFAULT_FLOOD_SLEEP
    )
    return userchat.Login(session, int(api_id), api_hash, threshold)


def _backup_sqlite(src: Path, dst: Path) -> None:
    """Hot-copy a SQLite file ``src`` to ``dst`` (best-effort).

    Used for the telethon session, which telethon owns and writes live: a
    read-only connection plus the online backup API gives a consistent copy
    without locking the writer. Any failure is logged and skipped, a lock
    that never clears included (see ``state.snapshot``).
    """
    if not src.exists():
        return
    try:
        source = sqlite3.connect(f'file:{src}?mode=ro', uri=True)
        try:
            state.snapshot(source, dst)
        finally:
            source.close()
    except (OSError, sqlite3.Error) as exc:
        log.warning('backup: session mirror failed: %r', exc)


def _restore_session(session_path: Path) -> None:
    """Seed a cold local session from its Drive backup, if any.

    Only when the live session is absent and the Drive copy exists, so a
    restore never clobbers a newer local session.
    """
    sbackup = resolve_session_backup()
    if sbackup is None:
        return
    live = Path(f'{session_path}.session')
    backup = Path(f'{sbackup}.session')
    if live.exists() or not backup.exists():
        return
    _backup_sqlite(backup, live)


async def backup_loop(bot: Userbot, session_path: Path) -> None:
    """Flush coalesced writes often, mirror state to Drive every interval.

    The flush tick keeps the local DB current within seconds; the slower
    interval is the only thing that actually touches the synced Drive.
    """
    interval = bot._backup_interval  # noqa: SLF001 -- same module, run() helper
    tick = min(5.0, interval)
    last = time.monotonic()
    while True:
        await asyncio.sleep(tick)
        bot.flush_state()
        if time.monotonic() - last >= interval:
            bot.backup_state(session_path)
            last = time.monotonic()


async def main() -> None:
    """Run the userbot: commands, reactions and the site's approved posts."""
    configure_logging()
    load_env()

    api_id = os.environ.get('TELEGRAM_API_ID')
    api_hash = os.environ.get('TELEGRAM_API_HASH')
    if not api_id or not api_hash:
        msg = 'Set TELEGRAM_API_ID and TELEGRAM_API_HASH.'
        raise SystemExit(msg)
    config = load_config()

    session_path = resolve_session_path()
    session_path.parent.mkdir(parents=True, exist_ok=True)
    _restore_session(session_path)  # from Drive if the local session is cold
    client = userchat.connect(_login(session_path, api_id, api_hash))
    account = userchat.Account(client, userchat.paces(load_runtime()))
    bot = Userbot(account, config)

    # Listen everywhere the account can see: the /emojis preview command works
    # from ANY chat and for ANYONE (it renders back into the source chat);
    # aggregation itself stays scoped to the source chat inside bot.handle.
    bot.account.on_message(bot.handle)

    # TELEGRAM_PASSWORD supplies the 2FA/cloud password non-interactively;
    # unset, Telethon prompts for it (getpass) only if the account has 2FA.
    start_kwargs: dict[str, object] = {}
    password = os.environ.get('TELEGRAM_PASSWORD')
    if password:
        start_kwargs['password'] = password
    log.info('Session store: %s.session', session_path)
    log.info('Start memory before login: %s', memory_report())
    await client.start(**start_kwargs)
    log.info('Start memory after login: %s', memory_report())
    # Hydrate the active profile (live or test) and start its loops. The
    # reaction
    # startup inside can fail without stopping the bot from listening.
    await bot.modes.start_profile()
    log.info(
        'Listening on %s; mode=%s posting to %s',
        config.source,
        bot.mode,
        ','.join(str(t) for t in bot.live_targets()),
    )
    log.info('Start memory when listening: %s', memory_report())
    status_task = asyncio.create_task(bot.status_loop())
    # Gentle-to-Drive mirror: only when LOCAL_STATE_DIR redirected live state
    # off the synced folder. Otherwise live already IS the shared dir and
    # there is nothing to back up.
    backup_task: asyncio.Task[None] | None = None
    if backup_base() is not None:
        backup_task = asyncio.create_task(backup_loop(bot, session_path))
    # Self-healing watchdog: seed the heartbeat now (so a cold start is not
    # instantly "stale"), then a daemon thread exits the process if the
    # heartbeat later goes stale -- a hang no restart: policy could catch --
    # so Docker's restart: always recreates the container.
    touch_health()
    watchdog_sec = codec.num(load_runtime().get('watchdog_sec'), 600.0)
    threading.Thread(
        target=watchdog, args=(watchdog_sec,), daemon=True
    ).start()
    await client.run_until_disconnected()
    await _shutdown(bot, status_task, backup_task, session_path)


async def _shutdown(  # noqa: PLR0913, PLR0917 -- the two tasks + bot + path read flat
    bot: Userbot,
    status_task: asyncio.Task[None],
    backup_task: asyncio.Task[None] | None,
    session_path: Path,
) -> None:
    """Stop the loops and take a final Drive snapshot before exit.

    Flush first so the window since the last periodic backup is committed,
    then mirror once more; a clean shutdown loses nothing.
    """
    status_task.cancel()
    if backup_task is not None:
        backup_task.cancel()
    bot.flush_state()
    if backup_base() is not None:
        with suppress(OSError, sqlite3.Error):
            bot.backup_state(session_path)
    await bot.modes.stop_profile()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info('Stopped.')
