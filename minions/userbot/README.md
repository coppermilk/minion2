# Userbot (Telethon persona)

A **Telethon** userbot -- one real Telegram **user account** over MTProto, **not**
a Bot API bot -- that behaves like a person across several independent engines.
Link aggregation is just one of them:

| Engine | What it does |
|--------|--------------|
| **aggregator** | groups one Short's per-platform links and posts the collected message (with **premium / custom emoji**) to the target chat(s) |
| **reactions** | reacts to / replies to people who comment on the last posts, timed and chosen so it reads as a distracted human |
| **stories** | watches contacts' stories the way a person idly would (view + a small reaction), never a sweep |
| **greeter** | welcome / farewell DMs to channel subscribers |
| **comod** | the supporter "cabinet" (`/comod`): a named shelf per donor for a month |
| **users** | an opt-in SQLite record of the channel audience over time |
| **links** | keeps the video links in the channel's posts short (trackable), history and new posts alike; ships in dry mode |
| **tgedit** | applies the reviewed packages of the site's feed `/tgedit.json` to the channel (edit, delete, relink, description, new pin) |
| **grid** | adds a network that came out after the post to the post's "watch" grid, from the site's posts feed `/posts.json` |

`main.py` is only the **host**: it loads config, builds the active profile,
routes each incoming event to the engines, and runs the status/heartbeat loop.
Every engine's behaviour lives in its own module.

## Why a userbot and not a bot

Premium (custom) emoji can only be **sent** by a user account with Telegram
Premium; the Bot API cannot. So this uses Telethon with a **user session**, not a
bot token. `engines/premium_emoji.py` turns Bot-API-style `<tg-emoji
emoji-id="...">` markup into Telethon `MessageEntityCustomEmoji` entities
(measured in UTF-16 code units, as Telegram requires).

## Layout

```
minions/userbot/
  main.py                 # the Userbot host + entry point (python -m minions.userbot.main)
  login.py                # one-time interactive login -> the session file
  aggregator_constants.json, assets/   # editable texts + premium-emoji ids (UTF-8), cabinet template/fonts
  core/                   # pure building blocks, no Telethon
    models, matching, state (the store), statefile, render, config, codec,
    runtime, client, humanize, tasks, attachment, relationship, gridfill
  engines/                # domain brains (Telethon-free, unit-tested)
    reactions, stories, greeter, comod, users, premium_emoji
  glue/                   # the collaborators that DO touch Telethon
    aggregator (LinkAggregator), reactions (CommentWatch),
    stories (StoryWatch), comod (Cabinet), users (AudienceLog),
    links (LinkKeeper), tgedit (ChannelEditor), grid (GridKeeper),
    status (StatusReport), commands (CommandRouter), profiles (ServiceModes)
  dev/                    # developer tools, not the running bot
    dump_emoji_ids, tgedit_check
```

The principle: `core/` is pure logic/maths/IO, `engines/` are the domain brains,
`glue/` is everything that calls Telethon, `dev/` is helpers. The aggregation
brain (grouping, fuzzy title match, the re-post guard) lives in `core/matching.py`
+ `core/models.py`; its Telethon side is `glue/aggregator.py`.

**How the host is assembled.** `Userbot` is a plain object that HOLDS one
collaborator per service -- it does not inherit from them. Each service takes a
frozen `*Deps` naming everything it may reach, so what a service can touch is
its constructor signature, not "whatever is on `self`". The three host-level
helpers (`StatusReport`, `CommandRouter`, `ServiceModes`) hold the bot
explicitly instead. Two consequences worth knowing: a service cannot reach
another service's state by accident, and every collaborator can be constructed
in a test without a Telethon client.

## Configuration

Two sources, no overlap: the **env** carries only deploy knobs (credentials and
the chats); **`aggregator_constants.json`** carries all behaviour and content.

**env**

| Env | Meaning |
|-----|---------|
| `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` | credentials (from <https://my.telegram.org>) |
| `TELEGRAM_PASSWORD` | optional 2FA/cloud password |
| `SOURCE_CHAT_ID` | the chat the per-platform JSON arrives in (monitoring) |
| `TARGET_CHAT_ID` | target chat(s) -- **comma-separated** to post to several |
| `TELEGRAM_SESSION_FILE` | session-file base path override (`.session` appended) |
| `AGGREGATOR_STATE_DIR` | state-dir override |
| `DRIVE` | library root; session + state default to `<DRIVE>/bots/aggregator/` |
| `SITE_BOARD_TOKEN` | the poster's role token on daetotyoma.com (role `userbot`): drafts go to the team board for approval; unset = drafts wait |

> The on-disk data dir keeps its historical name `bots/aggregator/` (and the
> `AGGREGATOR_STATE_DIR` env) so the live bot finds its session and state exactly
> where it always did -- only the **code** is now `minions.userbot`.

**`aggregator_constants.json`** -- six sections, one rule: **a setting lives
in the section of the engine that reads it.**

| Section | What is in it |
|---------|---------------|
| `persona` | one human: timezone, waking window, silent-day chance. Fanned into every engine at load, so you tune the person in one place |
| `runtime` | the process: watchdog, liveness probe, flood-sleep threshold |
| `engines` | one block per engine -- `aggregator` (platforms, timeouts, the dedup/flood guards, the incoming `fields` names), `reactions`, `stories`, `greeter`, `comod`, `users` |
| `post` | what a post looks like: author, announce lines, rows, labels, samples, `short_link_domain` (below) |
| `emoji` | the unified premium-emoji catalog, each entry tagged with its `type` |
| `texts` | what the operator sees: `/help`, the `/status` legend and glyphs, the words that suppress a sticker |

**Comment counts for the site.** The site's `telegram` tool reads the
channel's public page, which shows no comment counts. Every 30 minutes
`CommentCounter` (`glue/comments.py`) reads the channel's last 30 posts --
one history read, no thread opened -- and rewrites
`outbox/tg-comments.json`: `{v: 1, generated_at, discussion, posts:
{"<post id>": <comments>}}`; a post that takes no comments is left out, and
`discussion` is false when none does. nas-update relays the file to the
site's inbox (kind `tg-comments`) when a count changes. A failed or empty
read is a log line (`comments: ...`) and keeps the last file.

**The approver's yes on the team board (`engines.aggregator.approval`,
ships `true`; `engines.aggregator.review`).** A finished group -- every
network in, or the timeout run out -- is not published: the post itself
(same text, premium emoji, links and cover) goes to the site's team board
as a draft note (`texts.approval.board`): a ROOT `question` with
`review.tags`, which wake the approver role, naming thread `review.thread`
in its text. Root, not a reply: the board keeps replies one level deep, so
an answer under a draft posted as a reply would land in the review thread
instead of the draft's own. The poster
writes there with its OWN role token (`SITE_BOARD_TOKEN`) through the
site's MCP endpoint (`review.url`, `minion_core/adapters/siteboard.py`) and
reads each draft's thread every `review.poll_sec`. Only a reply under that
very note, signed by the server as `review.approver` (not a person:
`human` false), counts: its first word from `texts.approval.yes` publishes
the draft once, exactly as shown (the draft keeps the rendered text and
spans); a word from `no` ("no: reason") drops it and rejects the title, so
the video's other messages are not collected again. Silence publishes
nothing; a "yes" from another role, a person, under another draft, or
inside a sentence is talk (`core/review.py`). The draft's note must be the
poster's own root note, by the server's signature (`review.poster`, not a
person) -- never by its text, which the server normalises. A note that is
gone or not the poster's (a draft id of the old chat flow among them) is
posted anew, once per video per run, and its old answers count for
nothing. A board that does not answer ends the poll until the next tick. What came of a draft
(`posted`, `declined`, `failed`) is the poster's reply in its thread. A
network that arrives before the answer reopens the draft: the group
flushes again at once into a new, fuller draft, and the old thread gets
the `stale` line. No token or no board: the group waits and retries on its
timeout. Drafts are the poster's fourth register (`drafts` in `userbot.db`,
saved in one commit with `posted`, `pending` and `rejected`), survive a
restart, and their source messages are in the dedup set, so backfill does
not draft a video twice. `false` posts at once, as before. While approval
is on the grid keeper ships `dry`: an approved post is not edited after it
is out.

**Announce phrase.** A post opens with the author handle, one phrase from
`post.announce` and the love emoji. Phrases are drawn without replacement
(`PhraseBag` in `core/humanize.py`): a used phrase does not come back until
every phrase of the pool has been used once, and the phrase that closed a
round never opens the next one. The memory is one dedup mark per used phrase
(`announce:<hash>`) in the aggregator's rows of `userbot.db`, so it survives
restarts; editing the pool needs no migration -- a new line starts unused.
`/preview` shows posts without the phrase.

**Short links in the post.** With `post.short_link_domain` set (it ships as
`daetotyoma.com`), every video link in the published grid is rewritten to the
site shortener's trackable address -- `https://<network>.<domain>/<code>`,
where `<code>` is the first seven bytes of SHA-256 over `<network>:<id>` on a
31-letter alphabet without `0 1 i l o` (`core/shortlinks.py`). That is the
shortener's own naming rule, so the address is computed here offline: no
network call, no secret, and the worker resolves a code it has not stored
yet by hashing its own feeds the same way. The four video networks are
rewritten (tiktok, youtube, instagram, pinterest); an intermediary such as
`vm.tiktok.com`, a profile, a channel or any other address passes through
untouched, as does everything when the domain is blank. The posted log keeps
the URLs as they arrived.

## Link keeper (`links`, dry by default)

`glue/links.py` over the pure `core/relink.py`. Every `tick_sec`, inside the
persona's waking window, it reads the newest `page` posts of the profile's
channel (new and recently edited ones) plus the next page down the history,
and rewrites each raw TikTok / YouTube / Instagram / Pinterest video address
to its short one (`core/shortlinks.py`). The site's own addresses and `t.me`
are never touched; any other link is left as is and listed in the report.

- **Modes** `off` / `dry` / `on`, persisted in `links.json`. A fresh install
  is `dry`: nothing is edited, the operator gets `post N: old -> new` once
  per post. Only the operator, in the source chat, switches it:
  `/links_dry`, `/links_on`, `/links_off`; `/links` reports. A mode change
  restarts the history walk from the top.
- **Edits keep the post**: a hidden link changes only its address; a visible
  one is replaced in the text and every later or wrapping entity is shifted,
  so bold, underline and premium emoji stay where they were. The preview is
  kept when the post had one.
- **Gentle**: at most `cap_per_day` edits per local day, `pause_sec` apart, a
  post younger than `delay_sec` waits, and a strained write lane (FloodWait)
  ends the pass; the next tick resumes at the same post.
- **Idempotent**: a post whose links are already short plans nothing, so a
  second pass edits nothing. State is the mode, the history cursor and the
  day's edit count -- no per-post records.

Knobs: `engines.links` in `aggregator_constants.json` (`domain` blank =
`post.short_link_domain`).

## Channel editor (`tgedit`)

`glue/tgedit.py` over the pure `core/tgedit.py`: a worker that executes a
feed, so the channel's posts are cleaned up without the owner doing it by
hand. It reads one public address and talks to nobody but Telegram -- no
board, no token.

**The feed** is the site's `https://daetotyoma.com/tgedit.json`
(`engines.tgedit.feed_url`), built from the site repository's
`data/tgedit/<number>-<word>.json` (schema: `shared/tgedit.mjs` there, the
same as `core/tgedit.py` here). The engine reads it once a tick, in the
persona's waking hours:

```json
{"version": 1,
 "rules": {"max_deletes": 15, "min_pause_sec": 10,
           "apply_once": true, "old_must_match_once": true},
 "packages": [
  {"id": "475-cleanup", "author": "audience-head", "why": "one line",
   "edits": [
  {"post": 1167, "action": "edit", "old": "exact fragment", "new": "new one"},
  {"post": 1164, "action": "link", "old": "https://old", "new": "https://new"},
  {"post": 1142, "action": "delete"},
  {"post": 1006, "action": "delete", "only_if_empty": true},
  {"post": 0, "action": "desc", "new": "\nappended to the description"},
  {"post": 0, "action": "pin_new", "new": "a new post, pinned silently"}]}]}
```

A feed that cannot be read, does not parse, has another `version`, carries
a broken package or one id twice is refused WHOLE: one line in the log,
nothing read in the channel, nothing remembered; the next tick tries again.
The feed's `rules` can only tighten ours: the engine takes the stricter of
`rules` and `engines.tgedit` and never goes past 15 deletions a package or
under 10 s between writes. A package that left the feed is not applied.

`post` 0 is the channel itself (`desc`, `pin_new`). `edit` replaces a
fragment of the text (empty `new` removes it), `link` points every link
whose address is `old` at `new` (a visible address changes its text too;
the report says `replaced N` when it moved more than one).
More than `max_deletes` deletions refuses the WHOLE package (journaled,
remembered by id). The site build checks the same schema, so a typo fails
the site's CI before it reaches the feed.

**Premium emoji.** The `new` of an `edit` or a `pin_new` may carry
`<tg-emoji emoji-id="ID">glyph</tg-emoji>`: the glyph stays in the text and
a custom-emoji entity goes over it (UTF-16 offsets, as for every entity).
Only an id of the catalog passes; an unknown id or a tag that does not read
(`markup`) skips the item, so markup never reaches the channel as plain
text. `desc` takes no tags (a description has no entities). The emoji a
post already carries stay where they are, with the same ids.

**No channel text without a premium emoji** (the channel's rule: every
text carries an emoji of Tema's sets). A `pin_new` whose `new` has no tag,
and an `edit` that writes words into a post with no premium emoji while
bringing none, are skipped as `no_premium_emoji` -- in the log, the
journal and `tgedit_report.json`. An `edit` that only removes words (empty
`new`) passes, and so does a plain fix in a post that already has premium
emoji: those are locked, no edit can strip them. A `desc` can never carry
one, so every `desc` is skipped the same way: the description is changed
by hand. The catalog
is rebuilt once a day: the account's installed custom-emoji sets
(`messages.getEmojiStickers`), every custom emoji in the newest 200 posts
of the channel and the `emoji` of the constants (always there, so the dry
check knows them too). It is logged -- `tgedit: emoji catalog: N sets, M
emoji (set a, channel b, constants c)`, then one line per set -- and
written to `emoji_catalog.json` next to `tgedit.json`:
`{generated_at, sets_read, sets: [{short_name, title, count}], emoji:
[{id, fallback, source: [set|channel|constants], set?, type?}]}`.

**Approval is the merge.** A package arrives as a PR to the site; the
site's team lead reviews and merges it into `main`, the deploy puts it in
the feed, and the worker applies it on its next tick. No image rebuild,
nobody approves anything on the board.

**Dry check before the merge, without the NAS**: save the site MCP's
`telegram` answer (`limit` 1000) and run

```
python -m minions.userbot.dev.tgedit_check \
    https://daetotyoma.com/tgedit.json telegram.json
```

The feed is its address or a file (the site's `dist/tgedit.json`, to check
a package before its PR merges). It runs every item of every package through the engine's own planner against that
snapshot and prints `post N . action -> matched / old not found / old more
than once / no post` (in the words of `engines.tgedit.labels`). The
snapshot has no entity offsets beyond its links, no premium emoji and no
description, so an `edit` the premium-emoji rule would stop reads
"unchecked" (the post may carry emoji the view does not show) and a `desc`
reads as refused by the rule; the engine's dry run in Telegram has the last
word.

**Dry run first.** Every item is checked against the post as it is now:
`old` must occur in the text exactly once, character for character (none or
two: skipped), a link's `old` must be the address of one of its links (all
links with that address move). An
edit that cuts across formatting, swallows a whole link, or touches a
premium emoji is skipped rather than allowed to move a glyph onto the
wrong letter.

**Never touched**: an address in `protect_urls` (the chat), a link whose
words contain one of `protect_link_texts` (the "watch" row), every premium
emoji, and any post the package does not name -- those are never read.

**Modes** (`engines.tgedit.mode`, a reviewed change of the constants file,
not a chat command; ships `on`): `off` does nothing; `dry` dry-runs each
package once; `on` journals each post before changing it
(`tgedit_journal.jsonl`: text and Telegram's own entity dicts, enough to
undo by hand) and writes what passed at least `pause_sec` apart (never
under 10 s). Either way each item's outcome -- `post N . action -> applied
/ skipped (reason) / error` -- goes to the container log and, as an
`outcome` row, to the journal. A package is applied once (`tgedit.json`,
by id); a dry-reported one is still applied when the mode turns `on`; a
channel that cannot be read leaves it pending for the next tick. Rights
are read first (`edit`, `delete`, `pin`, `post`, `info` = change the
description): an item the account may not do is reported `no_rights`.

**The report for the site** (`tgedit_report.json`, next to the journal) is
the journal's digest, rebuilt from it at start and after every package:
`{v, generated_at, packages: [{id, mode, at, items: [[post, action,
status, reason?]], refused?}]}`, newest first, at most 3900 characters
(oldest packages dropped and counted in `dropped`). The engine holds no
site key and writes nothing to the site: nas-update (root, `[relay]` in
`apps/minion2.conf`) sends the file to the site's version reports
(`minion2-tgedit`) when it changes, and the site takes every package
handled `on` out of `/tgedit.json`: applied items go to the admin's
archive, skipped and failed ones stay listed with their reason.

## Grid keeper (`grid`)

`glue/grid.py` over the pure `core/gridfill.py`. The aggregator posts a
video when every network arrived or when `timeout_sec` (three hours) ran
out, so a network published later never reached the post. Every `tick_sec`
(15 minutes), in the persona's waking hours, the keeper reads the site's
public posts feed `https://daetotyoma.com/posts.json` (one sketch, its
short links by network; the site's own clustering decides what one sketch
is), the channel's newest `page` posts younger than `window_days` (14) and
the posts listed in `posts` (a one-off catch-up of older ones), and for a
post whose grid lacks a network the feed has, draws the grid again:

- **What moves**: only the grid. Existing cells keep their premium emoji
  ids, label and underline; a new cell takes its network's `platform`
  emoji of the constants and copies the first cell's link formatting with
  the feed's address. Rows follow `post.rows`, separators line up exactly
  as `compose` draws them; the text before and after (the footer line)
  shifts with its entities. A cell is never removed.
- **Never guessed**: the post matches the feed's sketch whose links hold
  one of its cell addresses; no sketch or two, foreign formatting inside
  the grid, or a network without an emoji -- the post is left (logged for
  the catch-up posts).
- **Modes** (`engines.grid.mode`, a reviewed change of the constants):
  `off`; `dry` logs `grid dry: post N + network`; `on` journals the
  post to `grid_journal.jsonl` (text and Telegram's own entities, enough to
  undo by hand), edits it, and logs `grid: post N + network -> applied`.
  At most `per_tick` posts a tick, `pause_sec` (never under 10 s) apart.
- **Only the journal as state**: a complete post plans nothing, so the
  next tick edits nothing. An edit Telegram refused (`-> error` in the log
  and the journal) is not tried again while the post's plan -- the
  networks it adds -- is the same, so failing posts never take the
  `per_tick` slots of the rest; the failures are read back from
  `grid_journal.jsonl`, a restart keeps them, and a new network in the
  feed gives the post one more try. To retry by hand, delete the post's
  `error` outcome rows. A feed that cannot be read or parsed skips the
  tick with one log line (`grid: posts feed skipped this tick`).

## State on disk

Two shapes, because two things behave differently. Per-peer data grows with
the audience and is written one row at a time; cursors are a bounded handful
of scalars and are the only part worth reading by eye.

```
<DRIVE>/bots/aggregator/       (live; test/ mirrors it under the same dir)
  telethon.session             the MTProto session (SQLite, WAL)
  peers.db                     per-peer ledger + dedup marks, both engines
  cursors.json                 mood, session marks, daily counters, queues
  aggregator_state.json        the posted log + groups still collecting
  greeter_state.json           the admin-log cursor and DM budget
  comod.json                   who is on which shelf
  links.json                   link keeper: mode, history cursor, edits today
  tgedit.json                  channel editor: package ids applied / dry-run
  tgedit_journal.jsonl         channel editor: before-images and outcomes
  tgedit_report.json           channel editor: every package's outcomes, for the site
  grid_journal.jsonl           grid keeper: before-images and outcomes
  users.db                     the opt-in audience DB (PII, off by default)
```

`peers.db` is the source of truth; `cursors.json` is rebuilt from what the
store holds rather than written per event -- at a thousand peers the old
single-file design reached 652 KB and 47 000 lines and was rewritten on
every comment. `users.db` stays separate on purpose: it is opt-in and holds
PII, which the always-on ledger does not.

## Run (without Docker)

```bash
pip install -e '.[tg]'            # from the repo root
cp .env.example .env              # fill in TELEGRAM_API_ID / TELEGRAM_API_HASH
python -m minions.userbot.login   # once, interactive -- writes the session file
python -m minions.userbot.main    # silent from the saved session, every run after
```

## Run in Docker (this project's shared image)

The userbot rides the **one shared image** (`telethon` is baked in via the `tg`
extra). Compose (the `userbot` service) mounts `${DRIVE_NAS}:/data`, sets
`TELEGRAM_SESSION_FILE=/data/bots/aggregator/telethon`, and reads `.env`.

```bash
docker compose run --rm userbot     # 1) first login, interactive, once
docker compose up -d userbot        # 2) silent from the saved session
docker compose logs -f userbot
```

## Self-healing + gentle on Telegram

`restart: always` brings the container back after any exit. A **hang** (process
alive but wedged) is caught by an in-process **watchdog**: the status loop stamps
a heartbeat file only after a successful Telegram probe (`get_me`); a daemon
thread `os._exit(1)`s if that heartbeat goes stale past `runtime.watchdog_sec`
(default 600s), turning the hang into an exit the policy recovers.

The client is built to respect Telegram rather than hammer it (`core/client.py`):

- **`runtime.flood_sleep_threshold_sec`** (default 3600) -- on a FloodWait the
  client patiently sleeps it off and retries instead of erroring, the single most
  account-friendly behaviour under sustained automation.
- **`runtime.probe_interval_sec`** (default 300) -- the always-on liveness probe
  fires every 5 min, not every 60s status tick, so it stops adding constant
  background load.
- The SQLite **session runs in WAL mode**, so the watchdog's hard exit can no
  longer corrupt the `.session` file (the crash that forced a re-login every
  couple of weeks).

## Reactions engine (was "cats")

The account **reacts** to people who **comment on the last posts** with a chosen
premium emoji -- the glyph shows as a **reaction pill on the comment itself**,
**once per (post, commenter)** -- timed and chosen so it reads as a distracted
human. The engine is Telethon-free (`engines/reactions.py`, unit-tested in
`tests/test_reactions.py`) and driven from the `reactions` section of the JSON.
The reaction glyphs are simply the `type: "reaction"` entries of the unified
`emoji` array -- put cats there, or daisies; the code is content-neutral.

**Persona label (optional).** The commands are neutral: `/reactnow` fires the
queue now, `/reactions_on` / `/reactions_off` toggle the engine. Set
`reactions.label` (e.g. `"cat"`) and the engine ALSO answers under a friendly
name -- `/catnow`, `/cat_on|off|test|live` -- so a persona keeps its own
vocabulary without hard-coding it. Empty (the default) = neutral commands only.

> Custom-emoji reactions need a **Premium** account and a chat that **allows
> custom-emoji reactions**. If off, the send is logged and skipped -- nothing
> crashes.

## Human-like story viewing (`stories`, opt-in)

Reads Telegram's own active-stories feed (contacts / followed peers), views only
**unseen** stories past a persisted per-peer seen set, in small sessions with
human dwell/gaps, quiet hours and the odd silent day. It shares the timing kit
(`core/humanize.py`) with the reactions engine. Read the log with `/stories`;
turn it off with `/stories_off`.

## Users database (`users`, opt-in, off by default)

A per-profile **SQLite** DB (`users.db`) recording the channel audience over time
(membership timeline, identity, seen messages). It collects PII, so it is off by
default and lives only on your own state disk. Read it with `/users`.

## Reading `/status`

Two sections answer the questions that used to need the log.

**Stories** lists everyone who has stories up right now -- the same people you
see in Telegram, archived feed included -- grouped by what the bot decided:

    . glance 4m 10s ago . 4 with stories (1 archived)
    . viewing (1):
        @alice . 3 of 5 up . 80% . 25% . in ~3m 10s
    . passed this glance (2):
        @bob . 4 new . 45% . 0%
        @carol (archived) . 2 new . first time
    . nothing new (1): @dave

One row per person, one place. The two percentages are that peer's ALL-TIME
record: how much of what they offered we opened, and how much of what we opened
we reacted to -- the two fractions the Berlyne control steers. `first time` says
we have no history at all with them, which reads very differently from a steady
0% and used to be indistinguishable from it.

A held session names its reason ONCE, in the group header (`cooldown 4949s (3):`)
rather than against every person: the cooldown is a property of the session, not
of the people. `nothing new` collapses to a single line of names, because there
is no decision to show.

It is a snapshot from the last poll with its age beside it, on purpose: the
report never re-reads the feed, because two story requests behind every `/status`
is exactly the traffic the request gate exists to prevent.

An archived peer is watched on the same maths as anyone else; the `(archived)`
marker says where we saw them, not that they are treated differently.

**Schedule** collects every background loop's next run -- host tick, liveness
probe, reactions rescan, stories poll, greeter check -- plus the request gate:
when each lane may fire next, and how far a lane has been widened after a
FloodWait. That widening is the only place Telegram's "slow down" is visible
without reading the log.

## Commands

From **any** chat, rendered back into the source chat: `/help` (or `/start`),
`/status`, `/preview`, `/emojis`, `/reactnow`, `/requeue`, `/greetnow`,
`/stories`, `/users`, `/comod ...`, `/propiska_shkaf_month`, `/test` / `/live`
(switch the whole bot's profile), `/features` and `/services` (both render the
whole `/status`, which is where the service table lives), and per-service
toggles `/<name>_on|off|test|live` (`name` in `aggregator, reactions, stories,
users, greeter`). A toggle **persists** to `aggregator_mode.json` and takes
effect at once.
