# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Filesystem boundary: naming, EXIF week tag, lock, quota, delivery.

Vendor SDKs owned here: Pillow, piexif -- this file is their sole
importer (REQ-ARC-002). This is the base adapter: other adapters may
import it (quota accounting, budgeted writes).

Re-exports (the documented API of REQ-DATA-001/002):
``next_free_path``, ``atomic_write``, ``move_atomic`` -- implemented
in the kernel because its sinks rely on them; see the kernel
placement note.
"""

from __future__ import annotations

import io
import os
import re
import socket
from dataclasses import dataclass
from datetime import UTC
from datetime import date
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from minion_core.kernel import NAME_TRIES
from minion_core.kernel import Disposition
from minion_core.kernel import Sink
from minion_core.kernel import Step
from minion_core.kernel import Verdict
from minion_core.kernel import _delivered
from minion_core.kernel import _ref_path
from minion_core.kernel import _result_files
from minion_core.kernel import atomic_write
from minion_core.kernel import move_atomic
from minion_core.kernel import next_free_path

if TYPE_CHECKING:
    from collections.abc import Callable

    from PIL import ImageDraw
    from PIL import ImageFont

    from minion_core.kernel import Envelope
    from minion_core.kernel import Job
    from minion_core.kernel import Origin
    from minion_core.settings import Settings

    # A shelf-label font is either a scalable TrueType face or the bitmap
    # default; both are Pillow handles, kept inside this adapter (REQ-ARC-002).
    _Font = ImageFont.FreeTypeFont | ImageFont.ImageFont

__all__ = [
    'BLACK',
    'BLUR',
    'PRIM_NAMED',
    'BatchLock',
    'BudgetWriter',
    'Deliver',
    'HideSpec',
    'Mask',
    'QuotaExceededError',
    'Shelve',
    'atomic_write',
    'blur_masked',
    'dated_dir',
    'free_quota',
    'has_week',
    'hide_boxes',
    'load_rgb',
    'move_atomic',
    'next_free_path',
    'next_free_prim',
    'read_fandom',
    'sanitize',
    'stem',
    'strip_week',
    'tag_fandom',
    'tag_week',
    'usd_prim',
    'used_bytes',
    'valid_image',
]

NAME_MAX = 80
"""Longest sanitized name fragment kept (bounded names)."""

_UNSAFE = re.compile(r'[\x00-\x1f/\\:*?"<>|]+')
"""Path separators, control chars and the Windows-reserved set --
the only things stripped from a name; everything else (Unicode
letters, spaces, brackets) is the sender's and is kept."""

_SPACES = re.compile(r'\s+')
_JPEG = ('.jpg', '.jpeg')


class QuotaExceededError(Exception):
    """Disk budget exhausted; reason code ``quota_exceeded``."""


def sanitize(name: str) -> str:
    """Make an untrusted name filesystem-safe without losing it.

    The transport keeps the sender's original name intact -- Cyrillic,
    spaces, brackets and all (OPERATIONS 6): it may carry meaning and
    must never be dropped. Only path separators, control characters
    and the Windows-reserved set are removed; the library classifier
    (``usd_prim``) does the ASCII reduction where a prim is required.
    """
    safe = _UNSAFE.sub('_', name)
    safe = _SPACES.sub(' ', safe).strip(' ._-')
    return safe[:NAME_MAX].strip() or 'item'


def _today() -> date:
    """Local calendar date -- the naming intent (not a UTC instant)."""
    return datetime.now(UTC).astimezone().date()


def stem(name: str, source: str, when: date | None = None) -> str:
    """Canonical stem ``MMDD_<source>_<name>`` (OPERATIONS 6)."""
    day = _today() if when is None else when
    return f'{day:%m%d}_{source}_{sanitize(name)}'


def dated_dir(name: str, when: date | None = None) -> str:
    """Per-task folder name ``MMDD <name>`` (OPERATIONS 6).

    The output-folder convention: each processed item gets a dated
    folder holding its results plus a ``_done/`` with the original.
    """
    day = _today() if when is None else when
    return f'{day:%m%d} {sanitize(name)}'


_NON_PRIM = re.compile(r'[^A-Za-z0-9]+')

PRIM_NAMED = re.compile(r'^(?:Bg|Fg|Ov|Pr|Tx)[A-Za-z0-9]*\.')
"""A filename already shaped like a layered prim: classified earlier.

The one skip-guard sort and catch share (one place per fact): a
name the classifier produced always starts with a layer prefix.
"""

USD_FALLBACK = 'Item'
"""Prim name used when nothing survives sanitizing."""


def usd_prim(name: str) -> str:
    """Reduce an untrusted name to a valid OpenUSD prim identifier.

    Library files are USD prims (OPERATIONS 6): letters and digits
    only, never starting with a digit; bounded like ``sanitize``.
    """
    safe = _NON_PRIM.sub('', name)[:NAME_MAX]
    if not safe:
        return USD_FALLBACK
    if safe[0].isdigit():
        return f'X{safe}'[:NAME_MAX]
    return safe


def next_free_prim(path: Path) -> Path:
    """First non-colliding sibling that is still a valid prim.

    The USD twin of ``next_free_path`` (REQ-DATA-001): a bare digit
    suffix (``Stem2``) instead of ``Stem_2``, keeping the name a
    prim identifier.
    """
    if not path.exists():
        return path
    for n in range(2, NAME_TRIES):
        cand = path.with_stem(f'{path.stem}{n}')
        if not cand.exists():
            return cand
    msg = f'name_collision unresolved: {path}'
    raise FileExistsError(msg)


def used_bytes(root: Path) -> int:
    """Bytes currently under the media tree (quota accounting)."""
    files = (p for p in root.rglob('*') if p.is_file())
    return sum(p.stat().st_size for p in files)


def free_quota(cfg: Settings) -> int:
    """Remaining byte budget under ``quota_bytes`` (REQ-RES-002)."""
    return cfg.quota_bytes - used_bytes(cfg.drive)


class BudgetWriter:
    """Stream bytes to a temp file, aborting past the byte budget.

    The mid-stream half of the two-sided quota check (REQ-RES-002);
    ``commit`` renames atomically (REQ-DATA-002), ``abort`` removes
    the partial file.
    """

    def __init__(self, target: Path, budget: int) -> None:
        """Open a budgeted write toward ``target``'s part file."""
        self._target = target
        self._budget = budget
        self._tmp = target.with_name(target.name + '.part')
        self._written = 0
        target.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self._tmp.open('wb')

    def write(self, chunk: bytes) -> None:
        """Append a chunk; raise past the budget (mid-stream)."""
        self._written += len(chunk)
        if self._written > self._budget:
            self.abort()
            msg = f'quota_exceeded: {self._target.name}'
            raise QuotaExceededError(msg)
        self._fh.write(chunk)

    def commit(self) -> Path:
        """Finish: atomic rename into place."""
        self._fh.close()
        self._tmp.replace(self._target)
        return self._target

    def abort(self) -> None:
        """Discard the partial file."""
        self._fh.close()
        self._tmp.unlink(missing_ok=True)


class BatchLock:
    """One run at a time per batch bot (REQ-RES-003).

    O_CREAT|O_EXCL with ``host:pid`` inside. A lock left by a dead
    process on THIS host is reaped, so a crash cannot wedge the
    schedule; a foreign host's lock is never touched -- pid liveness
    is meaningless across pid namespaces, and stealing a live lock
    would break the no-overlap guarantee. An orphaned foreign lock
    (its container was recreated, not restarted) is removed by hand
    (OPERATIONS 2, ``batch_locked``).
    """

    def __init__(self, path: Path) -> None:
        """Bind the lock file path; nothing is held yet."""
        self._path = path
        self._held = False

    def acquire(self) -> bool:
        """Take the lock; False means another run is live."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._reap()
        try:
            fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        with os.fdopen(fd, 'w', encoding='ascii') as fh:
            fh.write(f'{socket.gethostname()}:{os.getpid()}')
        self._held = True
        return True

    def release(self) -> None:
        """Drop the lock if held."""
        if self._held:
            self._path.unlink(missing_ok=True)
            self._held = False

    def break_orphan(self) -> None:
        """Clear any lock left behind, a foreign host's included.

        A recreated container (``compose down`` + ``up``) leaves a lock
        under its OLD hostname that ``_reap`` never steals -- pid
        liveness is meaningless across namespaces, so ``acquire`` would
        skip forever (``batch_locked``). Safe ONLY for a bot that runs
        as a single instance: the caller (the sort watch daemon at
        startup) asserts no peer run is live, so any lock present is a
        dead orphan. This is the self-healing counterpart to the manual
        removal noted in OPERATIONS.
        """
        self._path.unlink(missing_ok=True)
        self._held = False

    def _reap(self) -> None:
        try:
            host, _, raw_pid = self._path.read_text(
                encoding='ascii'
            ).partition(':')
            pid = int(raw_pid)
        except (OSError, ValueError):
            return
        if host != socket.gethostname():
            return  # foreign holder: never steal across namespaces
        if not _alive(pid):
            self._path.unlink(missing_ok=True)


def _alive(pid: int) -> bool:
    """Whether a pid names a live process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


BLUR = 'blur'
"""Hide mode: Gaussian blur over the region (censor-blur bot)."""

BLACK = 'black'
"""Hide mode: solid rectangle over the region (censor-black bot)."""


@dataclass(frozen=True)
class HideSpec:
    """Regions to hide and how (the censor family, BLUEPRINT 9)."""

    boxes: tuple[tuple[int, int, int, int], ...]
    mode: str


@dataclass(frozen=True)
class Mask:
    """A full-frame L-mode alpha (255 = hide) for contour blur.

    The vision adapter owns numpy and builds ``data`` from a person
    segmentation; passing raw L bytes keeps numpy out of this file
    and Pillow out of vision (REQ-ARC-002).
    """

    width: int
    height: int
    data: bytes


BLUR_RADIUS = 24
"""Gaussian radius strong enough to hide identity."""


def hide_boxes(src: Path, out: Path, spec: HideSpec) -> Path:
    """Write a copy of ``src`` with every box hidden (CT-B).

    A missed region leaks the hidden subject, so boxes are applied
    verbatim -- no shrinking, no heuristics.
    """
    from PIL import Image
    from PIL import ImageDraw
    from PIL import ImageFilter

    with Image.open(src) as opened:
        img = opened.convert('RGB')
    for box in spec.boxes:
        if spec.mode == BLACK:
            ImageDraw.Draw(img).rectangle(box, fill=(0, 0, 0))
        else:
            region = img.crop(box)
            blurred = region.filter(
                ImageFilter.GaussianBlur(BLUR_RADIUS),
            )
            img.paste(blurred, (box[0], box[1]))
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return out


def blur_masked(src: Path, out: Path, mask: Mask) -> Path:
    """Blur only where the mask marks a person (contour blur, CT-B).

    The whole frame is blurred once, then the blurred pixels are
    composited back only under the person silhouette -- no rectangle
    over the rest of the scene (censor-blur).
    """
    from PIL import Image
    from PIL import ImageFilter

    with Image.open(src) as opened:
        base = opened.convert('RGB')
    blurred = base.filter(ImageFilter.GaussianBlur(BLUR_RADIUS))
    alpha = Image.frombytes('L', (mask.width, mask.height), mask.data)
    result = Image.composite(blurred, base, alpha)
    out.parent.mkdir(parents=True, exist_ok=True)
    result.save(out)
    return out


def load_rgb(path: Path) -> Any:  # noqa: ANN401 -- opaque vendor handle
    """Open an image as an RGB Pillow handle.

    Pillow stays behind this file (REQ-ARC-002); other adapters take
    the handle opaquely.
    """
    from PIL import Image

    with Image.open(path) as img:
        return img.convert('RGB')


_JPEG_QUALITIES = (85, 75, 65, 55, 45, 35)
"""Tried in order until the picture fits its byte target."""


def shrink_jpeg(data: bytes, side: int, target: int) -> bytes | None:
    """Return the image ``data`` as a JPEG at most ``side`` px a side.

    The quality steps down until the result is at most ``target`` bytes;
    when even the lowest does not get there, that smallest result is
    returned and the caller decides. The picture is turned upright first
    and saved without EXIF, so no place or camera data leaves with it;
    transparency is laid on white. None when ``data`` is not an image
    Pillow can read (untrusted bytes, validated explicitly -- BLUEPRINT 4).
    """
    from PIL import Image
    from PIL import ImageOps

    try:
        with Image.open(io.BytesIO(data)) as opened:
            upright = ImageOps.exif_transpose(opened)
            rgba = upright.convert('RGBA')
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return None
    flat = Image.new('RGB', rgba.size, 'white')
    flat.paste(rgba, mask=rgba.getchannel('A'))
    flat.thumbnail((side, side))
    packed = b''
    for quality in _JPEG_QUALITIES:
        out = io.BytesIO()
        flat.save(out, 'JPEG', quality=quality, optimize=True)
        packed = out.getvalue()
        if len(packed) <= target:
            break
    return packed


def valid_image(path: Path) -> bool:
    """Validate untrusted image bytes explicitly (BLUEPRINT 4)."""
    from PIL import Image

    try:
        with Image.open(path) as img:
            img.verify()
    except (OSError, SyntaxError):
        return False
    return True


_CABINET_FONT_PATHS = (
    '/usr/share/fonts/truetype/liberation/LiberationSerif-BoldItalic.ttf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf',
    '/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf',
)
"""Serif fonts to try for shelf labels; DejaVu covers Cyrillic nicks."""

_CABINET_MIN_FONT = 12
"""Smallest font a label is shrunk to before it is left to overflow."""

_CABINET_FIT_W = 0.8
_CABINET_FIT_H = 0.7
"""A label must fit within this fraction of its slot's width/height."""

_CABINET_NICK_H = 0.5
_CABINET_AMOUNT_H = 0.32
"""When a shelf shows nick+amount, the height budget for each line."""

_CYRILLIC_LO = 0x0400
_CYRILLIC_HI = 0x04FF
"""The Unicode Cyrillic block: a line here needs the Cyrillic fallback font."""


def _first_font_path(preferred: str) -> str:
    """Return the first existing font file: the caller's, then serifs."""
    for candidate in (preferred, *_CABINET_FONT_PATHS):
        if candidate and Path(candidate).exists():
            return candidate
    return ''


def _has_cyrillic(text: str) -> bool:
    """Whether ``text`` holds any Cyrillic letter (needs the fallback font)."""
    return any(_CYRILLIC_LO <= ord(ch) <= _CYRILLIC_HI for ch in text)


@dataclass(frozen=True)
class _Fit:
    """The box a label line must fit, and the font to size into it."""

    max_w: float
    max_h: float
    font_path: str
    base_size: int


def _fit_line(
    draw: ImageDraw.ImageDraw, text: str, fit: _Fit
) -> tuple[_Font, float, float, int]:
    """Return a font sizing single-line ``text`` into ``fit``'s box.

    Returns the font, the measured width/height, and the point size chosen. A
    TrueType font is shrunk two points at a time until it fits or hits the
    floor; with no usable font file the bitmap default is used as-is (it cannot
    be resized, so a long label may overflow rather than crash).
    """
    from PIL import ImageFont

    size = max(fit.base_size, _CABINET_MIN_FONT)
    path = fit.font_path
    font: _Font
    while True:
        if path:
            try:
                font = ImageFont.truetype(path, size)
            except OSError:
                font, path = ImageFont.load_default(), ''
        else:
            font = ImageFont.load_default()
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
        tw, th = right - left, bottom - top
        done = (tw <= fit.max_w and th <= fit.max_h) or not path
        if done or size <= _CABINET_MIN_FONT:
            return font, tw, th, size
        size -= 2


@dataclass(frozen=True)
class _Placed:
    """A fitted line ready to draw: its font, position, and the two inks."""

    font: _Font
    xy: tuple[float, float]
    fill: tuple[int, int, int]
    shadow: tuple[int, int, int]


def _blit(draw: ImageDraw.ImageDraw, text: str, placed: _Placed) -> None:
    """Draw ``text`` at ``placed.xy`` with a soft one-pixel-offset shadow."""
    x, top = placed.xy
    draw.text((x + 2, top + 2), text, font=placed.font, fill=placed.shadow)
    draw.text((x, top), text, font=placed.font, fill=placed.fill)


def _line_height(font: _Font, fallback: float) -> float:
    """Measure a font's full line height (ascent+descent); ``fallback`` if not.

    Stack shelf lines by line height, not the measured ink height, so the
    amount clears the nick's descenders -- an italic serif dips well below the
    baseline, and ink height alone lets the next line ride up into it.
    """
    from PIL import ImageFont

    if isinstance(font, ImageFont.FreeTypeFont):
        ascent, descent = font.getmetrics()
        return float(ascent + descent)
    return fallback


@dataclass(frozen=True)
class CabinetSpec:
    r"""What to draw on the cabinet photo, and how.

    ``labels[i]`` is placed in ``slots[i]``; the two lists may differ in
    length (extra labels or slots are ignored). ``slots`` are (x, y, w, h)
    boxes against ``ref_size``, scaled to the template's real pixel size so a
    re-upload at a different resolution stays aligned. A label is ``"nick"``
    or ``"nick\n$amount"``: the nick fills its shelf, the amount sits under it
    one step smaller (``amount_scale``). Each line picks ``font_path``, or
    ``cyrillic_font_path`` when it holds Cyrillic and the primary is Latin.
    """

    labels: list[str]
    slots: list[tuple[int, int, int, int]]
    font_path: str = ''
    cyrillic_font_path: str = ''
    ref_size: tuple[int, int] = (1080, 1350)
    base_size: int = 40
    amount_scale: float = 0.75
    text_color: tuple[int, int, int] = (255, 255, 255)
    shadow_color: tuple[int, int, int] = (0, 0, 0)


def render_cabinet(template: Path, out: Path, spec: CabinetSpec) -> Path:
    """Draw each label centered in its shelf slot over the cabinet photo.

    A soft shadow keeps the white text legible on any wood tone. Pillow stays
    behind this file (REQ-ARC-002); callers pass paths only.
    See ``CabinetSpec`` for how labels, slots and styling knobs are read.
    """
    from PIL import Image
    from PIL import ImageDraw

    with Image.open(template) as opened:
        img = opened.convert('RGB')
    draw = ImageDraw.Draw(img)
    latin = _first_font_path(spec.font_path)
    cyrillic = _first_font_path(spec.cyrillic_font_path) or latin
    ref_w, ref_h = spec.ref_size
    scale_x = img.width / ref_w if ref_w else 1.0
    scale_y = img.height / ref_h if ref_h else 1.0
    ink = (spec.text_color, spec.shadow_color)

    def font_for(text: str) -> str:
        return cyrillic if _has_cyrillic(text) else latin

    for label, box in zip(spec.labels, spec.slots, strict=False):
        if not label:
            continue
        x = box[0] * scale_x
        y = box[1] * scale_y
        width = box[2] * scale_x
        height = box[3] * scale_y
        nick, _, amount = label.partition('\n')
        max_w = width * _CABINET_FIT_W
        center_x = x + width / 2
        if not amount:  # nick only: size it to the whole cell (the prototype)
            font, tw, th, _size = _fit_line(
                draw,
                nick,
                _Fit(
                    max_w,
                    height * _CABINET_FIT_H,
                    font_for(nick),
                    spec.base_size,
                ),
            )
            _blit(
                draw,
                nick,
                _Placed(
                    font, (center_x - tw / 2, y + (height - th) / 2), *ink
                ),
            )
            continue
        # Nick sized to the shelf; amount a step smaller, stacked under it.
        n_font, nw, nh, n_size = _fit_line(
            draw,
            nick,
            _Fit(
                max_w, height * _CABINET_NICK_H, font_for(nick), spec.base_size
            ),
        )
        a_size = max(_CABINET_MIN_FONT, round(n_size * spec.amount_scale))
        a_font, aw, ah, _a = _fit_line(
            draw,
            amount,
            _Fit(max_w, height * _CABINET_AMOUNT_H, font_for(amount), a_size),
        )
        # Stack by full line height so the amount clears the nick's descenders
        # (an italic serif dips well below the baseline).
        n_lh = _line_height(n_font, nh)
        a_lh = _line_height(a_font, ah)
        gap = max(1, round(n_lh * 0.04))
        top = y + (height - (n_lh + gap + a_lh)) / 2
        _blit(draw, nick, _Placed(n_font, (center_x - nw / 2, top), *ink))
        _blit(
            draw,
            amount,
            _Placed(a_font, (center_x - aw / 2, top + n_lh + gap), *ink),
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return out


def tag_week(path: Path, tag: str) -> None:
    """Write the weekly EXIF tag into a JPEG (no-op otherwise)."""
    import piexif

    if path.suffix.lower() not in _JPEG:
        return
    exif = piexif.load(str(path))
    comment = b'ASCII\x00\x00\x00' + tag.encode('ascii')
    exif['Exif'][piexif.ExifIFD.UserComment] = comment
    piexif.insert(piexif.dump(exif), str(path))


def has_week(path: Path, tag: str) -> bool:
    """Whether the JPEG carries the weekly tag."""
    import piexif

    if path.suffix.lower() not in _JPEG:
        return False
    exif = piexif.load(str(path))
    raw = exif['Exif'].get(piexif.ExifIFD.UserComment, b'')
    return bool(raw.endswith(tag.encode('ascii')))


def strip_week(path: Path, tag: str) -> None:
    """Remove the weekly EXIF tag if present."""
    import piexif

    if not has_week(path, tag):
        return
    exif = piexif.load(str(path))
    del exif['Exif'][piexif.ExifIFD.UserComment]
    piexif.insert(piexif.dump(exif), str(path))


def tag_fandom(path: Path, fandom: str) -> None:
    """Record the fandom inside the JPEG (no-op otherwise).

    The prim filename deliberately carries no fandom, so while a
    classified image waits in ``_inbox/`` the verdict lives in EXIF
    ImageDescription; the Monday mover reads it back. A non-JPEG
    loses the fandom and lands in Unknown, where Re-place rescues it.
    """
    import piexif

    if path.suffix.lower() not in _JPEG:
        return
    exif = piexif.load(str(path))
    exif['0th'][piexif.ImageIFD.ImageDescription] = fandom.encode('ascii')
    piexif.insert(piexif.dump(exif), str(path))


def read_fandom(path: Path) -> str:
    """Return the fandom recorded by ``tag_fandom``, or ''."""
    import piexif

    if path.suffix.lower() not in _JPEG:
        return ''
    exif = piexif.load(str(path))
    raw = exif['0th'].get(piexif.ImageIFD.ImageDescription, b'')
    return bytes(raw).decode('ascii', errors='ignore').strip()


@dataclass(frozen=True)
class Deliver(Step):
    """Move ``job.src`` into ``job.dest`` under the canonical stem."""

    def process(self, job: Job) -> Verdict:
        """Deliver collision-free and atomically (REQ-DATA-001/002)."""
        if not job.src.is_file():
            return Verdict(Disposition.REJECTED, reason='missing_input')
        name = stem(job.stem, job.origin.source) + job.src.suffix.lower()
        target = next_free_path(job.dest / name)
        moved = move_atomic(job.src, target)
        return Verdict(
            Disposition.DELIVERED, result=moved, reply=f'saved {moved.name}'
        )


class Shelve(Sink):
    """Archive a delivered result into a dated folder with its original.

    The output-folder convention (OPERATIONS 6): each processed item
    gets ``<into>/<MMDD> <name>/`` holding the result file(s), with the
    consumed original filed under that folder's ``_done/`` -- kept, not
    deleted. Replaces the ArchiveTo + DisposeSource tail: one folder
    per task, the source preserved beside its output. ``by_result``
    names the folder from the result (a fan-save video) rather than
    the original (a photo).
    """

    def __init__(
        self,
        into: Path,
        locate: Callable[[Origin], Path | None] = _ref_path,
        *,
        by_result: bool = False,
    ) -> None:
        """Keep the archive dir and the source-ref resolver."""
        self._into = into
        self._locate = locate
        self._by_result = by_result

    def handle(self, env: Envelope) -> None:
        """File the result and the original into one dated folder."""
        if not _delivered(env) or env.verdict is None:
            return
        result = env.verdict.result
        original = self._locate(env.job.origin)
        named_after = result if self._by_result else (original or result)
        folder = next_free_path(
            self._into / dated_dir((named_after or Path('item')).stem)
        )
        folder.mkdir(parents=True, exist_ok=True)
        for shot in _result_files(result) if result is not None else []:
            move_atomic(shot, next_free_path(folder / shot.name))
        if original is not None and original.is_file():
            move_atomic(
                original, next_free_path(folder / '_done' / original.name)
            )
