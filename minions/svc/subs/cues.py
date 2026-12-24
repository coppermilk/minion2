# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
r"""Whisper words -> subtitle cues: the site's cutting rules, in Python.

Port of ``scripts/reference/build_subtitles.py`` of daetotyoma.com (site
task 850): the same constants and the same output byte for byte, checked
against the reference fixture. Pure functions, no model and no I/O, so a
rule change is one test run. Russian patterns are written as ``\\u``
escapes to keep the source ASCII (BLUEPRINT 4).
"""

from __future__ import annotations

import re
from typing import Any
from typing import TypeAlias

Cue: TypeAlias = dict[str, Any]
Word: TypeAlias = list[
    Any
]  # [start, end, text, segment index, first in segment]

MAX_LINE = 30
"""Characters per line: a vertical video, a narrow player."""
MAX_CHARS = 56
"""Characters per cue (two lines)."""
MAX_DUR = 5.0
"""Seconds per cue."""
SPLIT_GAP = 0.9
"""A pause between words after which a new cue starts."""
MIN_DUR = 0.6
"""The shortest a cue stays on screen."""
TAIL = 0.12
"""Seconds kept after the last word."""
MIN_WORDS_PER_SEC = 0.5
"""Below this density the transcript is flagged ``sparse``."""

_MS_IN_HOUR = 3_600_000
_MS_IN_MINUTE = 60_000
_MS_IN_SECOND = 1000
_MIN_CUE_CHARS = 10
_MIN_SENTENCE_CHARS = 12
_MIN_CLAUSE_CHARS = 30
_NO_SPEECH_DROP = 0.5
_NO_SPEECH_SURE = 0.85
_LOGPROB_BAD = -0.9
_REPEAT_RUN = 3
_FALLBACK_END_GAP = 0.2
_CUE_GAP = 0.04

CREDIT_RE = re.compile(
    r'(\u0441\u0443\u0431\u0442\u0438\u0442\u0440\u044b\s+(\u0441'
    r'\u0434\u0435\u043b\u0430\u043b|\u0441\u043e\u0437\u0434\u0430'
    r'\u0432\u0430\u043b|\u043f\u043e\u0434\u043e\u0433\u043d\u0430'
    r'\u043b|\u0434\u0435\u043b\u0430\u043b|\u043f\u0440\u0435\u0434'
    r'\u043e\u0441\u0442\u0430\u0432\u0438\u043b)|\u0440\u0435\u0434'
    r'\u0430\u043a\u0442\u043e\u0440\s+\u0441\u0443\u0431\u0442'
    r'\u0438\u0442\u0440\u043e\u0432|\u043a\u043e\u0440\u0440\u0435'
    r'\u043a\u0442\u043e\u0440\s+[\u0430-\u044f\u0451]\.|dimatorzok|'
    r'amara\.org|thanks for watching)',
    re.IGNORECASE,
)
HALLU_RE = re.compile(
    r'^(\u043f\u0440\u043e\u0434\u043e\u043b\u0436\u0435\u043d\u0438'
    r'\u0435 \u0441\u043b\u0435\u0434\u0443\u0435\u0442|\u0441\u043f'
    r'\u0430\u0441\u0438\u0431\u043e \u0437\u0430 (\u043f\u0440'
    r'\u043e\u0441\u043c\u043e\u0442\u0440|\u0432\u043d\u0438\u043c'
    r'\u0430\u043d\u0438\u0435|\u0441\u0443\u0431\u0442\u0438\u0442'
    r'\u0440\u044b)|\u043f\u043e\u0434\u043f\u0438\u0441\u044b\u0432'
    r'\u0430\u0439\u0442\u0435\u0441\u044c \u043d\u0430 \u043a\u0430'
    r'\u043d\u0430\u043b)\W*$',
    re.IGNORECASE,
)
_HYPHEN_WORD = re.compile(r'^-\w')
_SENTENCE_END = re.compile('[.?!\u2026]$')
_CLAUSE_END = re.compile('[,;:\u2014\u2013-]$')


def ts_vtt(seconds: float) -> str:
    """Return ``HH:MM:SS.mmm``; ``round`` is half-to-even, as in the site."""
    millis = round(max(0.0, seconds) * _MS_IN_SECOND)
    hours, millis = divmod(millis, _MS_IN_HOUR)
    minutes, millis = divmod(millis, _MS_IN_MINUTE)
    secs, millis = divmod(millis, _MS_IN_SECOND)
    return f'{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}'


def ts_srt(seconds: float) -> str:
    """Return the SRT form of ``ts_vtt`` (a comma before the millis)."""
    return ts_vtt(seconds).replace('.', ',')


def join_words(tokens: list[str]) -> str:
    """Join words; a glued hyphen (``-la``) sticks to the previous word."""
    out = ''
    for token in tokens:
        if out and _HYPHEN_WORD.match(token):
            out += token
        else:
            out += (' ' if out else '') + token
    return out


def wrap_two_lines(text: str) -> str:
    """Return one line if it fits, else two, split near the middle."""
    if len(text) <= MAX_LINE:
        return text
    middle = len(text) / 2
    best = -1
    best_dist = float('inf')
    for found in re.finditer(' ', text):
        dist = abs(found.start() - middle)
        if dist < best_dist:
            best, best_dist = found.start(), dist
    if best < 0:
        return text
    return text[:best] + '\n' + text[best + 1 :]


def _drop_reason(seg: dict[str, Any], text: str) -> str | None:
    """Name why a segment is not speech (credit, hallucination), else None."""
    no_speech = seg.get('no_speech_prob', 0) or 0
    logprob = seg.get('avg_logprob', 0) or 0
    if CREDIT_RE.search(text):
        return 'credit'
    if HALLU_RE.match(text) and no_speech > _NO_SPEECH_DROP:
        return 'hallucination'
    if no_speech > _NO_SPEECH_SURE and logprob < _LOGPROB_BAD:
        return 'no-speech'
    return None


def whisper_words(
    transcript: dict[str, Any],
) -> tuple[list[Word], list[tuple[str, str]]]:
    """Return the usable words and the dropped segments with the reason."""
    out: list[Word] = []
    dropped: list[tuple[str, str]] = []
    for index, seg in enumerate(transcript.get('segments', [])):
        text = (seg.get('text') or '').strip()
        if not text:
            continue
        reason = _drop_reason(seg, text)
        if reason:
            dropped.append((reason, text))
            continue
        words = [
            w
            for w in (seg.get('words') or [])
            if (w.get('word') or '').strip()
        ]
        if not words:
            words = _even_words(seg, text)
        out.extend(
            [
                float(w['start']),
                float(w['end']),
                w['word'].strip(),
                index,
                pos == 0,
            ]
            for pos, w in enumerate(words)
        )
    return out, dropped


def _even_words(seg: dict[str, Any], text: str) -> list[dict[str, Any]]:
    """Spread a segment's words evenly when Whisper gave no word times."""
    tokens = text.split()
    start, end = seg['start'], seg['end']
    step = (end - start) / max(1, len(tokens))
    return [
        {'start': start + i * step, 'end': start + (i + 1) * step, 'word': tok}
        for i, tok in enumerate(tokens)
    ]


def _breaks_before(current: list[Word], word: Word) -> bool:
    """Say whether ``word`` starts a new cue after the words in ``current``."""
    joined = [w[2] for w in current]
    if len(join_words([*joined, word[2]])) > MAX_CHARS:
        return True
    if word[1] - current[0][0] > MAX_DUR:
        return True
    if word[0] - current[-1][1] > SPLIT_GAP:
        return True
    return _thought_ends(current, word, len(join_words(joined)))


def _thought_ends(current: list[Word], word: Word, size: int) -> bool:
    """Say whether the cue so far (``size`` characters) is a whole thought."""
    last = current[-1][2]
    if word[4]:
        return size >= _MIN_CUE_CHARS
    if _SENTENCE_END.search(last):
        return size >= _MIN_SENTENCE_CHARS
    return bool(_CLAUSE_END.search(last)) and size >= _MIN_CLAUSE_CHARS


def build_cues(words: list[Word]) -> list[Cue]:
    """Cut words into cues by length, duration, pauses and sentence ends."""
    cues: list[Cue] = []
    current: list[Word] = []

    def flush() -> None:
        if current:
            text = join_words([w[2] for w in current])
            cues.append(
                {
                    'start': current[0][0],
                    'end': current[-1][1] + TAIL,
                    'text': text,
                }
            )
            current.clear()

    for word in words:
        if current and _breaks_before(current, word):
            flush()
        current.append(word)
    flush()
    return cues


def finalize_timing(cues: list[Cue]) -> list[Cue]:
    """Give every cue its minimum time without running into the next one."""
    for i, cue in enumerate(cues):
        end = cue['end']
        if end - cue['start'] < MIN_DUR:
            end = cue['start'] + MIN_DUR
        if i + 1 < len(cues):
            end = min(end, cues[i + 1]['start'] - _CUE_GAP)
        if end <= cue['start']:
            end = cue['start'] + _FALLBACK_END_GAP
        cue['end'] = end
    return cues


def cues_from_whisper(
    transcript: dict[str, Any],
) -> tuple[list[Cue], list[str]]:
    """Return the cues and the flags the cutting itself sets."""
    words, dropped = whisper_words(transcript)
    cues = finalize_timing(build_cues(words))
    flags: list[str] = []
    duration = transcript.get('duration') or 0
    spoken = sum(len(c['text'].split()) for c in cues)
    if cues and duration and spoken / duration < MIN_WORDS_PER_SEC:
        flags.append('sparse')
    if dropped:
        flags.append(
            'dropped:' + ','.join(sorted({kind for kind, _ in dropped}))
        )
    for i in range(len(cues) - _REPEAT_RUN + 1):
        if len({cues[i + k]['text'] for k in range(_REPEAT_RUN)}) == 1:
            flags.append('repetition')
            break
    return cues, flags


def vtt_text(cues: list[Cue]) -> str:
    """Return the WebVTT file text."""
    parts = ['WEBVTT', 'Kind: subtitles', 'Language: ru', '']
    for n, cue in enumerate(cues, 1):
        parts += [
            str(n),
            f'{ts_vtt(cue["start"])} --> {ts_vtt(cue["end"])}',
            wrap_two_lines(cue['text']),
            '',
        ]
    return '\n'.join(parts)


def srt_text(cues: list[Cue]) -> str:
    """Return the SRT file text: a BOM and CRLF, as the editor's files have."""
    parts: list[str] = []
    for n, cue in enumerate(cues, 1):
        parts += [
            str(n),
            f'{ts_srt(cue["start"])} --> {ts_srt(cue["end"])}',
            wrap_two_lines(cue['text']),
            '',
        ]
    return '\ufeff' + '\r\n'.join(parts)
