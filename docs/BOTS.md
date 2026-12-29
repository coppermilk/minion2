# Bots

One directory per bot under `minions/bots/<name>/`. Each bot is either a
**streaming** dock (a long-lived process draining a belt) or a **batch**
run (one scan-act-exit, fired by cron). Secrets and deploy wiring live in
the environment (`.env`); operator-tunable knobs live in a runtime config
file the moderator edits from chat (see [Admin config](#admin-config)).

Every bot degrades cleanly: with no token (or nothing configured) it ends
as a no-op instead of crashing (REQ-DEG-001).

| Bot | Kind | One line |
|-----|------|----------|
| [inbox](#inbox) | streaming | Telegram file -> `_inbox/` |
| [fetch](#fetch) | streaming | link -> video (chat / fan queue) |
| [fan-save](#fan-save) | streaming | link -> video parked for later |
| [frames](#frames) | streaming | video/link -> every Nth frame |
| [censor-blur](#censor-blur) | streaming | photo -> people blurred |
| [censor-black](#censor-black) | streaming | photo -> faces blacked out |
| [restore](#restore) | streaming | photo -> people removed, scene repainted |
| [sort](#sort) | batch/watch | classify images in place in `_inbox/` |
| [catch](#catch) | streaming | new Downloads image -> `pictures/<Fandom>/` |
| [week-clean](#week-clean) | batch | Monday: shelve the classified week |
| [moderator](#moderator) | streaming | the admin panel |
| [props](#props) | streaming | scenario -> recommended props |
| [donations](#donations) | streaming | donor alerts + the "under the bed" game |
| [wishlist](#wishlist) | batch | daily wishlist diff -> gifts and new wants |
| [subs](#subs) | watch daemon | video without subtitles -> Whisper -> `.ru.srt` + the site |
| [print](#print) | streaming | PDF in `print/` -> spooler |
| [kindle](#kindle) | outlier | Apps Script, off-kernel |

The media-pipeline bots (inbox..catch, print, kindle) are covered in
depth by [BLUEPRINT.md](../BLUEPRINT.md) and [OPERATIONS.md](../OPERATIONS.md);
the sections below give each a short entry and document the streamer bots
(donations, wishlist) and the moderator in full.

---

## Admin config

Runtime knobs live in `bots/_data/state/admin.json`, written by the
moderator bot from chat and read by every bot at its natural point (a
streaming bot each loop, a batch bot at the start of a run). No redeploy
is needed to change a schedule or flip a toggle.

Settings (the registry in `minion_core/adapters/admin.py`):

| Key | Default | Meaning |
|-----|---------|---------|
| `donation_platform` | `streamlabs` | donations: platforms, comma list (`streamlabs,revolut`) |
| `donation_chat` | (blank) | donations: alert channel (blank = env `DONATION_CHAT`) |
| `donation_poll_sec` | `10` | donations: seconds between feed polls (restart to apply) |
| `bed_broadcast_cron` | (blank) | donations: cron for the bed auto-post (blank = off, e.g. `0 */6 * * *`) |
| `bed_chat` | (blank) | donations: chat for the bed auto-post (blank = `donation_chat`) |
| `wishlist_url` | (blank) | wishlist: the public wishlist URL (blank = env `WISHLIST_URL`) |
| `wishlist_chat` | (blank) | wishlist: gifts/adds channel (blank = env `WISHLIST_CHAT`) |
| `wishlist_enabled` | `1` | wishlist: run the daily scan (1/0) |
| `wishlist_cron` | `0 8 * * *` | wishlist: cron for the daily scan |
| `wishlist_announce` | `0` | wishlist: post the full list every run (1/0) |
| `week_clean_enabled` | `1` | week-clean: run the shelving (1/0) |
| `week_clean_cron` | `0 9 * * 1` | week-clean: cron for the shelving (default Monday 09:00) |

Schedules are 5-field cron expressions (`minute hour day-of-month month
day-of-week`, Sunday = 0) the moderator edits. Cron polls the batch bots
every minute and each fires when its expression is due (the streaming
bed broadcast checks its cron every 30s).

Edit them with the moderator commands `config`, `set <key> <value>`,
`get <key>`, `reset <key>` (see [moderator](#moderator)). `config`
prints every setting as an aligned monospace table (a `<pre>` block --
the Bot API has no real `<table>`), key and value first so the
constants read like a spreadsheet, help in the trailing column.

Precedence: an explicit moderator override wins; otherwise a non-secret
env var (e.g. `DONATION_CHAT`, `WISHLIST_URL`) seeds the value, else the
default. Only secrets -- the `TG_TOKEN_*`, `STREAMLABS_TOKEN` and
`REVOLUT_TOKEN` -- stay env-only.

---

## inbox

- **Kind:** streaming. **Token:** `TG_TOKEN_INBOX`.
- Every Telegram document lands in `_inbox/`. Compressed photos/videos are
  refused with a logged reason (documents-only contract).

## fetch

- **Kind:** streaming. **Token:** `TG_TOKEN_FETCH`.
- A link becomes a downloaded video; the sink is the chat or the fan
  queue (`FETCH_SINK`).

## fan-save

- **Kind:** streaming. **Token:** `TG_TOKEN_FAN_SAVE`.
- A link (TikTok/YouTube/...) is parked as a video in
  `bots/fan-save/done/<MMDD> <title>/` for later work.

## frames

- **Kind:** streaming. **Token:** `TG_TOKEN_FRAMES`.
- A video or link yields every Nth frame into `done/<MMDD> <clip>/`; a
  summary (never the frames) goes to chat. Drop a video into
  `bots/frames/` or set `FRAMES_WATCH`.

## censor-blur

- **Kind:** streaming. **Token:** `TG_TOKEN_CENSOR_BLUR`.
- A photo comes back with people's silhouettes blurred (segmentation).
  Drop a photo into `bots/censor-blur/` or set `CENSOR_BLUR_WATCH`.

## censor-black

- **Kind:** streaming. **Token:** `TG_TOKEN_CENSOR_BLACK`.
- A photo comes back with faces blacked out. Drop a photo into
  `bots/censor-black/` or set `CENSOR_BLACK_WATCH`.

## restore

- **Kind:** streaming. **Token:** `TG_TOKEN_RESTORE`.
- People are blurred, then the LLM repaints the scene without them
  (Gemini-only). Drop a photo into `bots/restore/` or set `RESTORE_WATCH`.

## sort

- **Kind:** batch / watch (`SORT_WATCH=1`).
- Classifies images in place in `_inbox/` the moment they land: prim name
  + EXIF fandom + week tag. The working week stays in `_inbox/`.

## catch

- **Kind:** streaming. **Config:** `CATCH_DIR`.
- A new Downloads image is copied, prim-named, into `pictures/<Fandom>/`;
  the original never leaves `CATCH_DIR`.

## week-clean

- **Kind:** batch (cron: Monday). **Admin:** `week_clean_enabled`.
- Mechanically shelves the classified week: strip the week tag, move each
  image into `pictures/<Fandom>/` per its EXIF. Nothing unclassified is
  touched and nothing is deleted. The cron fires it; the bot skips the run
  when `week_clean_enabled=0`. On demand, the moderator's `clean` command
  runs the exact same routine.

## moderator

- **Kind:** streaming. **Token:** `TG_TOKEN_MODERATOR`.
- The admin panel: text commands that control the system and read each
  bot's state (it shares `/data`, so it reads other bots' STATE files).

Commands:

| Command | Effect |
|---------|--------|
| `menu` / `help` | print the whole panel |
| `local` / `gemini` | switch the classify/props model backend |
| `status` | which backend is live |
| `clean` | run week-clean now (the Monday routine) |
| `config` | every setting as an aligned monospace table (key, value, help) -- reads like a spreadsheet to edit |
| `set <key> <value>` | change a setting (persisted to `admin.json`) |
| `get <key>` | read one setting |
| `reset <key>` | restore a setting to its default |
| `bed` | who is under the donations bed (last 7 days) |
| `wishlist` | how many items the wishlist bot tracks |
| `whois <chat_id>` | resolve a chat id to its name (via getChat) |

Only the chat allow-list (`TG_CHATS`) may drive the moderator.

## props

- **Kind:** streaming. **Token:** `TG_TOKEN_PROPS`.
- A scenario (pasted or the weekly script) yields recommended props,
  split into what the `Pr*` library already has vs. still needs.

## donations

- **Kind:** streaming. **Token:** `TG_TOKEN_DONATIONS`.
- Posts a Russian alert for each new donation and runs the "under the
  bed" game. Three docks on one belt: the alert poller, a public command
  dock, and a timed broadcast.

**Feeds (platform-agnostic).** `DONATION_PLATFORM` is a comma list, so
Streamlabs and Revolut run together, each on its own persisted cursor:

- `streamlabs` -> polls the REST donations API. `STREAMLABS_TOKEN` is the
  dashboard's "Your API Access Token" (not the Socket API Token).
- `revolut` -> polls Revolut Business incoming transactions.
  `REVOLUT_TOKEN` is a Bearer access token; those are short-lived, so a
  long deployment refreshes it out of band (OAuth refresh is out of
  scope). Only completed, incoming (credit) transactions count.

Each alert names the donor, the amount with its currency symbol, and the
message, links that platform's own tip page, and draws the donor into an
ASCII "bed". Adding a platform is one `Feed` class plus one line in
`feed_for`.

**The bed game.** Every donor is kept "under the bed" for 7 days
(`BedRoster`, in STATE; a fresh donation refreshes the timer). Anyone can
send the PUBLIC command `/bed` (or "kto pod krovatyu") in any chat to see
who is currently under the bed. Optionally the roster is auto-posted on a
timer -- `bed_broadcast_sec` (interval) and `bed_chat` (target, defaults
to `DONATION_CHAT`), both live admin knobs; an empty bed is never posted.

**Config:** `DONATION_CHAT` (env, the alert channel), `DONATION_PLATFORM`
(env), tokens (env); `donation_poll_sec`, `bed_broadcast_sec`, `bed_chat`
(admin). Add the bot to the target channel as an admin.

## wishlist

- **Kind:** batch (cron: daily). **Token:** `TG_TOKEN_WISHLIST`.
- Once a day it snapshots a public Amazon wishlist (`WISHLIST_URL`,
  walked across lek pages) and diffs it against yesterday's snapshot (the
  database, in STATE):
  - an item **gone** since yesterday is a **gift** -> its photo and a
    Russian thank-you to `WISHLIST_CHAT`;
  - an item **newly added** -> its photo and one of several blurbs picked
    at random (the templates are a JSON list; the code is agnostic to how
    many there are).
- Both messages are note-aware: each template has a with-note and a
  no-note form, chosen by whether the item carries an owner comment. Long
  card titles are trimmed to five words.
- The **first run** posts a digest of the current list (so you see what is
  watched) and saves a baseline; it announces no gifts/adds.
- **Safety:** a blocked or failed fetch (or an empty parse, or any failed
  lek page) keeps the old snapshot and posts nothing -- a block is never
  mistaken for a hundred gifts.
- **Config:** `WISHLIST_URL`, `WISHLIST_CHAT` (env); `wishlist_enabled`,
  `wishlist_announce` (admin -- the cron fires the run, the bot honors the
  toggle). Public wishlist scraping is best-effort: an Amazon anti-bot
  page may need cookies/a proxy, and the selectors may need tuning.

## subs

- **Kind:** watch daemon (NAS). **Token:** none. Site task 850.
- Every finished video that has no subtitles next to it gets them: Whisper
  hears the speech on the NAS's CPU, the site's cutting rules
  (`minions/bots/subs/cues.py`, a byte-for-byte port of the site's
  `scripts/reference/build_subtitles.py`) cut it into cues, and
  `<video name>.ru.srt` plus the transcript JSON land next to the video.
  The text also goes to the site through the outbox, so the team reads a
  fresh video's words without waiting for the owner's computer.

**What counts as a video without subtitles.** A `*.mp4`, `*.mov` or
`*.mkv` (any letter case) anywhere under the watched folder whose own
folder holds none of: a same-stem `.srt`, `.vtt`, `.ru.srt`, `.ru.vtt` or
`.transcript.json`, or the folder transcript the site's sync reads (the
Russian file name `TRANSCRIPT_NAME` in `rules.py`, "transkriptsiya.json"
in Cyrillic). Names starting with `.`, `~`, `@` or `#` (hidden and
temporary files, the NAS's `@eaDir` and `#recycle`) are never looked at.
A file modified in the last `SUBS_SETTLE_SEC` seconds is still being
copied and waits.

**The work loop.** One video at a time, the oldest modification time
first. Per video: transcribe -> cut -> write the transcript, then
`<stem>.ru.srt` (UTF-8 with a BOM and CRLF, exactly what `cues.srt_text`
gives). Both files are written atomically and nothing that exists is
overwritten. The transcript is the folder transcript when the video is
alone in its folder, else `<stem>.transcript.json`, so two videos never
overwrite each other's transcript. (When more videos later join a folder
whose folder transcript the bot wrote, the bot renames it to the
`<stem>.transcript.json` of the video it names -- otherwise it would pass
for the subtitles of them all. A transcript somebody else made is never
touched.) A video that fails is remembered with its error and tried
again at a later pass, three times at most; a replaced file (another size
or time) starts afresh.

**Settings** (environment; all optional):

| Variable | Default | Meaning |
|----------|---------|---------|
| `SUBS_WATCH` | `<DRIVE>/_Outbox` (`/data/_Outbox`) | the folder of finished videos |
| `SUBS_MODEL` | `auto` | `auto` = decided by the bench; any other value is used as the model (`small`, `large-v3`, ...) |
| `SUBS_POLL_SEC` | `300` | seconds between passes |
| `SUBS_OUTBOX` | the userbot's outbox | where `subs-ready.json` and `subs-bench.json` go |
| `SUBS_SETTLE_SEC` | `120` | a file modified this recently is still being copied |

`SUBS_OUTBOX` defaults by the userbot's own rule (`LOCAL_STATE_DIR`, else
`AGGREGATOR_STATE_DIR`, else `<DRIVE>/bots/aggregator`, plus `outbox/`).
On the NAS compose sets it to `/state-local/outbox` on the
`aggregator-state` volume: nas-update relays every `<kind>.json` of that
one directory (its `outbox_dir`) to the site.

**The bench (once).** Before real work the bot learns what the NAS can
do: the processor's name and core count, total and available memory, and
then the shortest real video of the folder (by ffprobe among the smallest
files) is transcribed with `small` and with `large-v3`. Each run records
`duration_s` of the video, `seconds` spent and `ratio` (seconds per second
of video). Safety, in this order:

- a model is not loaded unless enough memory is available (1500 MB for
  `small`, 4500 MB for `large-v3`); too little is recorded as
  `skipped: memory (...)` with the numbers and not tried again;
- a marker is written to the state file BEFORE a model starts and cleared
  after; a marker found at start means the run was killed (out of memory,
  a restart) -- recorded as `killed`, and that model is never tried again
  on its own. The same marker guards each video of the work loop: a video
  that takes the process down counts as one failed try;
- the bot runs at the lowest priority (`nice 19`) on half the cores, with
  8-bit weights (`int8`), one model in memory at a time.

With `SUBS_MODEL=auto` the bot then works with `large-v3` when its ratio is
at most 60 (a minute of video an hour at worst), else with `small` when it
ran, else with nothing: it reports and waits. The choice and its reason
are in the bench report -- nothing is decided silently. Reasons:
`large-v3-ok`; `large-v3-slow`, `large-v3-memory`, `large-v3-killed`,
`large-v3-error`, `large-v3-unmeasured` (small is used);
`small-memory`, `small-killed`, `small-error` (nothing is used); `forced`
(`SUBS_MODEL` names a model); `bench-pending`, `no-video`, `no-folder`
(nothing measured yet); `low-memory` (a model is chosen but does not fit
right now). A run that raised (say, the weights could not be fetched) is
measured again at a later pass, three times at most.

The bench and the failed videos live in `bots/_data/state/subs.json`.
Delete that file to measure again; the videos already done are known by
their subtitles, not by the state, and are not redone.

**Where the files go, and how to read them on the site.** Two files in the
outbox, each one JSON object with `"v": 1` and the file's time in
`generated_at`. They are rewritten only when their meaning changes
(nas-update resends a file whose meaning changed; `generated_at` is not
part of it), so the free memory is read anew only together with a real
change or once a day.

- `subs-ready.json` (inbox kind `subs-ready`): the last texts, newest
  first, 30 at most and 60000 characters at most (the oldest are left out
  first). Per video: `key`, `path` inside the watched folder, `title` (the
  file stem), `date`, `duration_s`, `model`, `language`, `quality`
  (`ok` / `review` / `empty`), `flags`, `words`, `cues`
  (`[start, end, "text"]`, 400 at most, then the flag `cut`), `at`. On the
  site the `subtitles` command shows them as the `whisper-nas` source.
- `subs-bench.json` (inbox kind `subs-bench`, read with the site's `inbox`
  command): `watch`, `found`, `videos` / `missing` / `done`, `failed`
  (ten at most), `cpu`, `cores`, `ram_mb`, `ram_free_mb`, `runs`, `chosen`,
  `reason`. When the watched folder is not there the bot does not stay
  silent: `found` is false, `dirs` holds the names (only names, 50 at
  most) of the folders directly under the data root and `alike` those
  with "outbox" in the name -- enough to set `SUBS_WATCH` from the site.
  The bot keeps polling; the folder may appear.

**Deploy notes.** The `subs` service of `docker-compose.yml` mounts `/data`
and the `aggregator-state` volume (for `outbox/` alone), `mem_limit: 5g`,
no `cpus:`. faster-whisper is the `stt` extra of `pyproject.toml`, baked
into the one image; the weights are fetched at first use into `HF_HOME`
(the CACHE on `/data`), so the first start needs the internet. nas-update
relays a file only under the size it knows for the kind: `subs-ready`
needs its own entry in nas-update's `OUTBOX_LIMITS` (64000 characters, as
on the site); `subs-bench` fits the common 16000. A file over the limit
stays on the NAS and nas-update names the reason in its report.

## print

- **Kind:** streaming (Windows). **Config:** `PRINT_SPOOLER`.
- A PDF in `print/` goes to the spooler (`lp` / SumatraPDF), then to
  `print/_done/`.

## kindle

- **Kind:** outlier (Google Apps Script, off-kernel). See
  `deploy/apps_script/`.
