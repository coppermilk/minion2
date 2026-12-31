# Userbot (Telethon persona)

A **Telethon** userbot -- one real Telegram **user account** over MTProto, **not**
a Bot API bot -- that behaves like a person across several independent engines.
Publishing the channel post about a new video is just one of them:

| Engine | What it does |
|--------|--------------|
| **aggregator** | publishes the posts about new videos that the site composed and approved -- each once, exactly as written (with **premium / custom emoji**) -- to the target chat(s) |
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
    aggregator (SitePoster), reactions (CommentWatch),
    stories (StoryWatch), comod (Cabinet), users (AudienceLog),
    links (LinkKeeper), history (HistoryExport), tgedit (ChannelEditor), grid (GridKeeper),
    status (StatusReport), commands (CommandRouter), profiles (ServiceModes)
  dev/                    # developer tools, not the running bot
    dump_emoji_ids, tgedit_check
```

The principle: `core/` is pure logic/maths/IO, `engines/` are the domain brains,
`glue/` is everything that calls Telethon, `dev/` is helpers. The poster's
pure half (the site's feed and the post's markup) is `core/siteposts.py`; its
Telethon side is `glue/aggregator.py`.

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
| `SOURCE_CHAT_ID` | the control chat: commands are answered and reports rendered here |
| `TARGET_CHAT_ID` | target chat(s) -- **comma-separated** to post to several |
| `TELEGRAM_SESSION_FILE` | session-file base path override (`.session` appended) |
| `AGGREGATOR_STATE_DIR` | state-dir override |
| `DRIVE` | library root; session + state default to `<DRIVE>/bots/aggregator/` |

> The on-disk data dir keeps its historical name `bots/aggregator/` (and the
> `AGGREGATOR_STATE_DIR` env) so the live bot finds its session and state exactly
> where it always did -- only the **code** is now `minions.userbot`.

**`aggregator_constants.json`** -- six sections, one rule: **a setting lives
in the section of the engine that reads it.**

| Section | What is in it |
|---------|---------------|
| `persona` | one human: timezone, waking window, silent-day chance. Fanned into every engine at load, so you tune the person in one place |
| `runtime` | the process: watchdog, liveness probe, flood-sleep threshold |
| `engines` | one block per engine -- `aggregator` (the site's feed of approved posts: `feed_url`, `poll_sec`, `max_age_sec`, `native_schedule`), `reactions`, `stories`, `greeter`, `comod`, `users` |
| `post` | the grid of a channel post as the grid and link keepers read it: `rows`, `column_separator`, `short_link_domain` (below). The post's wording is the site's |
| `emoji` | the unified premium-emoji catalog, each entry tagged with its `type` |
| `texts` | what the operator sees: `/help`, the `/status` legend and glyphs, the words that suppress a sticker |

**`/probe_schedule` (daetotyoma.com task 738, one-off).** Measures how far
ahead Telegram takes a scheduled message, from the control chat only. Each
probe is one message scheduled in **Saved Messages** (never a channel) and
deleted at once; the horizon is searched at 180 -> 365 -> 730 days, then
bisected to the day. The queue limit is not filled up to: the report prints
the queue length and any `schedul*` entry of Telegram's client configuration
(`help.getAppConfig`). Leftover probes are deleted at the end and the queue
is read back (`queue after cleanup` must equal `queue before`). Messages
that were queued before are never touched. Logic: `core/schedprobe.py`;
Telethon side: `glue/schedprobe.py`, `Account.place_scheduled`.

**Comment counts for the site.** The site's `telegram` tool reads the
channel's public page, which shows no comment counts. Every 30 minutes
`CommentCounter` (`glue/comments.py`) reads the channel's last 30 posts --
one history read, no thread opened -- and rewrites
`outbox/tg-comments.json`: `{v: 1, generated_at, discussion, posts:
{"<post id>": <comments>}}`; a post that takes no comments is left out, and
`discussion` is false when none does. nas-update relays the file to the
site's inbox (kind `tg-comments`) when a count changes. A failed or empty
read is a log line (`comments: ...`) and keeps the last file.

**One-off history export (daetotyoma.com task 741).** The site has no post
older than its public page reaches. Putting `history-request.json` --
`{"from": "2025-11-01", "to": "2026-01-31"}`, both days kept -- into the
service's state dir (next to `outbox/`) makes `HistoryExport`
(`glue/history.py` over `core/history.py`) read the channel's history back
to `from` once (pages of 100, paced by the gate, nothing sent to Telegram),
delete the request, and write `outbox/tg-history-1.json` ...
`tg-history-N.json` (N <= 6): `{v: 1, generated_at, complete, part, of,
posts: [{id, at, text, media, views, forwards, comments, reactions:
[{emoji | custom | paid, count}]}]}`, oldest first, no photo or video.
Each file is at most 16000 characters, nas-update's relay limit, so a long
period is several files; more than six is an error and writes nothing.
`complete` is false when the read ended before a post older than `from`
(channel start or a failed page), so a short file is never taken for a
whole period. It runs inside the bot because a second process on the same
session would share its auth key with the running one. The site's inbox
must name the kinds `tg-history-1` ... `tg-history-6` to take the files.

**Drafts from the closed channel @draft_tg (daetotyoma.com task 627).**
Tema's half-ready posts lie in `@draft_tg`. Every 10 minutes `DraftReader`
(`glue/drafts.py` over `core/tgdrafts.py`) reads its last 30 messages and
rewrites `outbox/tg-drafts.json`: `{v: 1, generated_at, messages: [{msg_id,
at, text, media, grouped_id, custom_emoji?}]}`, newest first, no author and no file --
Telegram keeps the photo. `custom_emoji` (only when the text has any)
is `[{offset, length, id}]`: character offsets into `text`, `id` the
document id of a premium emoji the glyph stands for. nas-update relays it (kind `tg-drafts`) when it
changes. When the site's feed item carries `draft: {chat: "draft_tg",
msg_id}`, the poster sends that message's media again with the site's text
(`Account.send_draft`): a message that sits in an album goes out as the
whole album, a loose one as itself. `draft: {..., single: true}` is the
site's word that the post takes this frame alone -- Telegram glues photos
dropped together into an album, and each may be meant for its own post --
so only the named message is sent (`Account.send_copy`), whatever album it
sits in. `draft: {..., single: true, more: [msg_id, ...]}` names further
messages of `@draft_tg` that the post takes with it: they go out as one
album in the feed's order, the draft first, wherever each of them sits
(two photos of one subject out of nine dropped together); a named frame
that is gone is left out, with one frame left the draft goes alone, and an
album is cut to ten frames. A userbot older than `more` sends the first
frame alone. The mark and the list are part of what a post queued in
Telegram cannot change (`nativesched.media_digest`): a post that turns
from album to frame, or back, or takes another set of frames, is removed
from the queue and placed again. A draft that cannot be
sent falls back to the cover, then to text. The account must see `@draft_tg`: an unreadable channel is a
log line (`drafts: ...`) and no file.

**The drafts' pictures (daetotyoma.com task 729).** The site's team must
see what a draft shows, so `DraftFiles` (`glue/draftfiles.py` over
`core/draftfiles.py`) hands the pictures of those same 30 messages to the
site: a photo and an image sent as a file in full, a video or a circle as
one frame (its largest Telegram thumbnail -- the video is not downloaded).
Each is turned upright, shrunk to at most 1280 px a side and about 300 KB
of JPEG without EXIF (`files.shrink_jpeg`, Pillow) and written to
`outbox/tg-draft-files.json`: `{v: 1, msg_id, mime: "image/jpeg", name,
content_base64}` -- one file per message, kind `tg-draft-files`. The site
stores it in its files storage and shows `file_id` on the draft.

Several pictures go in one body when the site says it takes them: its feed
carries `draft_files_batch`, how many files one body may hold (the bot
never packs more than 8), and the body is then `{v: 1, files: [{msg_id,
mime, name, content_base64}, ...]}` -- as many waiting pictures as fit the
600 000 characters of the kind, in the order they would have gone one by
one. The first that does not fit waits for the next body, its bytes kept
in memory so that it is not downloaded twice. A feed without the key means
a site older than the batch: one picture per body in the old format, so
the bot and the site can be updated in either order.

The outbox holds one file per kind, so the pictures take turns: every two
minutes the sender reads the site's public feed (`engines.aggregator`
`feed_url`, `/post-approvals.json`), whose `draft_files` lists the message
ids the site has a file for. What lies in the outbox stays there until
every id of it is on that list; only then are the next ones (the oldest
unsent) written. A feed that cannot be read, or has no `draft_files` key, moves
nothing: unknown is never taken for sent. A picture the site answers for
but does not confirm within an hour steps aside for the others and comes
round again an hour later; a failed download rests the same way. Only bytes
that are no image, or a picture still over 400 KB, are skipped for good.
What was offered and confirmed lives in `draft-files.json` in the state
dir, so a restart sends nothing twice; a lost ledger is refilled from the
site's list, and the site answers a repeated picture without storing a
second file. An edited message is not sent again. nas-update must allow
the kind its size (`OUTBOX_LIMITS['tg-draft-files'] = 600000` in its
`report.py`); until then it skips the file and the picture simply waits.
**The words of a voice draft (daetotyoma.com task 731).** A voice note or
a circle reaches the site as "a voice note, 40 seconds", so the reader of
the drafts also asks Telegram what was said: Telegram Premium's own
speech-to-text (`Account.transcribe`, `messages.transcribeAudio`) --
nothing is downloaded, nothing leaves Telegram, and the account must have
Premium. The words go into `tg-drafts` as `transcript` next to the
message's other facts; the site keeps up to 4096 characters. A read of the
channel asks about at most two messages, the newest first, and a message
is never asked about again once Telegram gave its final text -- what was
heard lives in `draft-transcripts.json` in the state dir
(`core/drafttranscripts.py`). While Telegram is still listening it answers
with what it has so far: that text is taken when it comes twice the same.
A request that fails (no Premium, Telegram busy, the message gone) is one
try of six; after the sixth the message is left alone, with whatever
partial text it had. The drafts never wait for the words: the file goes
out without `transcript` and is written again when the words arrive. The
kind's body limit is 64 000 characters, so when the transcripts would push
the file over it, the oldest ones are left out -- every draft keeps its
row.

**The site writes the post, the bot publishes it (`engines.aggregator`).**
The post about a new video is composed on daetotyoma.com -- the announce
phrase, the title, the short links of every network, the cover -- and
approved there by the site's approver (daetotyoma.com task 421). The bot
composes nothing and sends nothing back to the site. Every `poll_sec` (5
minutes) the poster (`glue/aggregator.py` over the pure
`core/siteposts.py`) reads the public feed `feed_url`
(`/post-approvals.json`, `{version: 2, posts: [{id, title, text, links,
cover, approved_at}]}` -- approved posts only) and publishes each `id` it
has not handled yet, oldest approval first, with `cover` as the photo
(text only when there is none or the photo fails). A post may name a
message of the owner's drafts channel (`draft`) whose photo goes out with it;
only such a post may have an empty `text`, and then the photo goes out with no
caption. If that photo cannot be sent, nothing is: there are no words to post.

- **Exactly as written.** `text` carries two tags: `<tg-emoji
  emoji-id="...">X</tg-emoji>` (a premium emoji) and `<a
  href="...">label</a>` (a hidden, underlined link); `&amp; &lt; &gt;`
  stand for the characters. A text with any other tag is not published.
- **Once.** A dedup mark `sitepost:<id>:` is written to `userbot.db` and
  flushed BEFORE the send, so a second poll or a kill mid-send cannot
  publish the post again. Only a send that delivered nothing takes the
  mark back, and the next poll tries again.
- **No replay.** A post approved more than `max_age_sec` (3 days) ago is
  never published: a bot that lost its state does not pour the feed's
  history into the channel.
- **A feed that cannot be read** (the site is down, another document)
  publishes nothing and forgets nothing; it is a log line (`poster: ...`)
  and the next tick reads again. An empty `feed_url` switches the poster
  off.
- Whether a post went out, the site sees for itself in the channel; a post
  approved but missing there is shown to the approver on the site.
- **Planned ahead, in Telegram's own queue** (site task 784, off until
  `engines.aggregator.native_schedule` is `true`). A post the feed lists in
  `scheduled` (approved, hour ahead; polls and posts with a first comment
  stay with the site's clock) is queued in the channel with Telegram's
  `schedule_date`, so the owner sees it in "Scheduled messages"
  (`glue/nativesched.py`, decisions in `core/nativesched.py`). The same
  `sitepost:` mark is written first, so the poster never sends it again
  when its hour comes. A text or hour edited on the site is an
  `edit_message`; a changed picture is a delete and a new queue entry; a
  post withdrawn on the site is deleted unsent; a post whose hour has come
  is never touched. The queue is the judge of an edit, not the request's
  answer (Telethon returns no message for an edit of a scheduled one): the
  queue is read again and the register takes the new text only when the
  message says it. What the owner changed or deleted by hand in Telegram
  is not written over: it is reported as `drift` in `outbox/tg-scheduled.json`
  (kind `tg-scheduled` on the site), together with the queue (`items`)
  and the number of messages in it that are not ours (`foreign`). A
  difference is the owner's only while the queue also differs from what
  the site wants now: a message that already says the site's text at the
  site's hour is ours, the register adopts it and no drift is reported.
  Each item carries `head` (the first 60 characters the register holds)
  and `queue_head` (the same of what Telegram holds; empty when the
  message is not in the queue, or is a photo with no words: then `head` is
  empty too, and `behind` tells the two apart), and `behind: true` while a post the site
  plans is queued with other words or another hour than the site wants
  (an edit that has not landed, or the owner's hand; the first characters
  alone cannot show an edit further down). The report is cut to the site's
  body limit (16000 characters): the farthest posts leave `items` first,
  the queue itself is not touched. A drifted post the site withdrew stays
  queued (the owner's hand is not ours to delete) and its drift entry
  carries `withdrawn: true`, so the site can warn of a double. A refused
  queueing (queue full, hour too far) leaves no mark: the site's clock
  still publishes the post. Register: `native-scheduled.json` in the
  poster's directory. Rollback: set the flag to `false` (queued posts stay
  queued; delete them in Telegram) or revert the PR.

The grid keeper ships `dry`: an approved post is not edited after it is
out.

**Short links.** The post's links arrive from the site already short
(`https://<network>.<domain>/<name>`). `post.short_link_domain` (it ships as
`daetotyoma.com`) is how the link and grid keepers recognise such an address
and compute one offline for an older post: `<code>` is the first seven bytes
of SHA-256 over `<network>:<id>` on a 31-letter alphabet without `0 1 i l o`
(`core/shortlinks.py`) -- the shortener's own naming rule, so no network
call and no secret are needed. The four video networks are covered (tiktok,
youtube, instagram, pinterest), TikTok share links once looked up; a
profile, a channel or any other address passes through untouched, as does
everything when the domain is blank.

## Link keeper (`links`, dry by default)

`glue/links.py` over the pure `core/relink.py`. Every `tick_sec`, inside the
persona's waking window, it reads the newest `page` posts of the profile's
channel (new and recently edited ones) plus the next page down the history,
and rewrites each raw TikTok / YouTube / Instagram / Pinterest video address
to its short one (`core/shortlinks.py`). The site's own addresses and `t.me`
are never touched; any other link is left as is and listed in the report.

A TikTok share link (`vt.tiktok.com`, `vm.tiktok.com`) names no video, so
its redirect is looked up once (`glue/linkbook.py`, kept in
`share-links.json`) and then it is shortened like any other. Before any
link is replaced, the short address is asked whether it leads anywhere:
the shortener answers 404 for a video the site does not know (a collab on
another account, a video minutes old), and such a link stays as it is and
is asked about again after half an hour. The question is a HEAD without
`Accept-Language`, which the shortener counts as a robot, not a click.

The channel's own "Scheduled messages" are kept the same way, before the
published posts and nearest hour first: whoever queued the message (the
owner by hand, or `native_schedule`), and also when the owner edited it.
Only the links change; words, formatting, media and hour stay. The queue is
read again before each edit, so the owner's fresh change is not written
over, and after it, since only the queue tells whether an edit took. A
message less than five minutes from its hour is left; it is shortened once
out. The scheduler compares texts with the links shortened
(`relink.canonical`), so this is never reported as `drift`.

- **Modes** `off` / `dry` / `on`, persisted in `links.json`. A fresh install
  is `dry`: nothing is edited, the operator gets `post N: old -> new` once
  per post (`scheduled post N: ...` for a queued one). Only the operator, in the source chat, switches it:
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
  {"post": 0, "action": "pin_new", "new": "a new post, pinned silently"},
  {"post": 1170, "action": "pin", "new": "on"},
  {"post": 0, "action": "about", "old": "the current description",
   "new": "the whole new description"}]}]}
```

A feed that cannot be read, does not parse, has another `version`, carries
a broken package or one id twice is refused WHOLE: one line in the log,
nothing read in the channel, nothing remembered; the next tick tries again.
The feed's `rules` can only tighten ours: the engine takes the stricter of
`rules` and `engines.tgedit` and never goes past 15 deletions a package or
under 10 s between writes. A package that left the feed is not applied.

`post` 0 is the channel itself (`desc`, `pin_new`, `about`). `pin` takes an
existing post (> 0): `new` is `on` (pin, no notification) or `off` (unpin);
a post that is not there is `no_post`, the journal row `pin` keeps the post
and the state written, and the way back is the opposite state. `about`
replaces the WHOLE description: `old` must be the current one character for
character (else `not_found`), `new` up to 255 characters of plain text
(`already`, `too_long`, `markup`, `protected` as for the other items);
the premium-emoji rule does not apply -- Telegram takes no custom emoji
there -- and the journal row `about` keeps the old text, so the way back is
an `about` with `old` and `new` swapped. `edit` replaces a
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

**Dropping a premium emoji.** `{"post": 1190, "action": "drop_emoji",
"old": "<emoji id>"}` removes every occurrence of that emoji from the post
with its glyph and one space (the one before it, else the one after); text and every other entity
stay, shifted by UTF-16. Only ids in `DROPPABLE` (`core/tgedit.py`; today
no. 51, `5413595874750148652`) may go, any other id is `protected`, so the
watch buttons and the rest stay locked; widening the list is a reviewed
change, not a package. An id the post does not carry: `not_found`; a post
left without any other premium emoji: `no_premium_emoji`; a cut across
another entity: `formatting`. Roll back with an `edit` that writes the tag
again (the journal row keeps the entities).

**A link on words.** An `edit` may carry `link_to`, one `https` address
(no space, quote or angle bracket, up to 2000 characters): the words the
edit writes (`new`, not empty, no premium emoji -- else `link_emoji`) become
a link to it, a real `text_url` entity over those words, never raw markup.
Words that meet another link -- the post's own or one an earlier edit of the
package added -- are skipped as `formatting`; a protected address is
`protected` as for every item. `link_to` goes with `edit` only: a link on a
`link`, `delete`, `desc` or `pin_new` item breaks the package. The site's
`tgedit_edit` command fills `new` with `old` when only a link is wanted.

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

`glue/grid.py` over the pure `core/gridfill.py`. The site hands a post
over when every network arrived or three hours after the first one, so a
network published later never reached the post. Every `tick_sec`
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
  aggregator_state.json        the posted log
  greeter_state.json           the admin-log cursor and DM budget
  comod.json                   who is on which shelf
  links.json                   link keeper: mode, history cursor, edits today
  share-links.json             link keeper: TikTok share links -> their videos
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
`/status`, `/emojis`, `/reactnow`, `/requeue`, `/greetnow`,
`/stories`, `/users`, `/comod ...`, `/propiska_shkaf_month`, `/test` / `/live`
(switch the whole bot's profile), `/features` and `/services` (both render the
whole `/status`, which is where the service table lives), and per-service
toggles `/<name>_on|off|test|live` (`name` in `aggregator, reactions, stories,
users, greeter`). A toggle **persists** to `aggregator_mode.json` and takes
effect at once.
