# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The cutting rules of the site, ported (site task 850): reference output."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from minions.bots.subs import cues as cutting

FIXTURE = json.loads(
    (Path(__file__).parent / 'fixtures' / 'subs_whisper.json').read_text(
        encoding='utf-8'
    )
)
CASES = sorted(FIXTURE['cases'])


@pytest.mark.parametrize('name', CASES)
def test_cutting_matches_the_reference_byte_for_byte(name: str) -> None:
    """Each fixture case reproduces the reference files and flags."""
    case = FIXTURE['cases'][name]
    found, flags = cutting.cues_from_whisper(case['transcript'])
    assert len(found) == case['cues']
    assert sum(len(c['text'].split()) for c in found) == case['words']
    if case['vtt']:
        assert cutting.vtt_text(found) == case['vtt']
        assert cutting.srt_text(found) == case['srt']
    else:
        assert not found
    own = [
        f
        for f in case['flags']
        if f != 'empty' and not f.startswith('sensitive:')
    ]
    assert flags == own


def test_hyphen_glued_word_sticks_to_the_previous_one() -> None:
    """One rule of the cutting, checked on its own."""
    assert (
        cutting.join_words(['O', '-la', '-la', 'i', 'vse']) == 'O-la-la i vse'
    )


def test_wrap_splits_at_the_space_nearest_the_middle() -> None:
    """One rule of the cutting, checked on its own."""
    text = 'aaaa bbbb cccc dddd eeee ffff gggg'
    assert (
        cutting.wrap_two_lines(text) == 'aaaa bbbb cccc dddd\neeee ffff gggg'
    )
    assert cutting.wrap_two_lines('short') == 'short'


def test_timecode_rounds_half_to_even() -> None:
    """One rule of the cutting, checked on its own."""
    assert cutting.ts_vtt(3661.5) == '01:01:01.500'
    assert cutting.ts_vtt(0.0005) == '00:00:00.000'
    assert cutting.ts_vtt(0.0015) == '00:00:00.002'
