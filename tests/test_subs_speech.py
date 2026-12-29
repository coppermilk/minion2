# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The speech adapter without the vendor and without a model (task 850)."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from minion_core.adapters import whisper
from minions.bots.subs import cues as cutting

VENDOR = 'faster_whisper'
THREADS = 2
CLIP = Path('/data/_Outbox/clip.mp4')


def _word(text: str, start: float) -> SimpleNamespace:
    return SimpleNamespace(
        word=text, start=start, end=start + 0.30004, probability=0.9
    )


SEGMENTS = [
    SimpleNamespace(
        id=1,
        start=0.0,
        end=1.20049,
        text=' one two',
        no_speech_prob=0.01,
        avg_logprob=-0.2,
        words=[_word(' one', 0.0), _word(' two', 0.5)],
    ),
    SimpleNamespace(
        id=2,
        start=2.0,
        end=3.0,
        text=' three',
        no_speech_prob=0.02,
        avg_logprob=-0.3,
        words=None,
    ),
]
INFO = SimpleNamespace(language='ru', duration=3.14159)


class FakeModel:
    """Stands in for the vendor's model: remembers how it was used."""

    made: list[FakeModel]

    def __init__(self, name: str, **kwargs: object) -> None:
        """Keep the constructor arguments."""
        self.name = name
        self.kwargs = kwargs
        self.heard: list[tuple[str, dict[str, object]]] = []
        FakeModel.made.append(self)

    def transcribe(self, path: str, **kwargs: object) -> tuple[Any, Any]:
        """Return the canned segments, lazily, as the vendor does."""
        self.heard.append((path, kwargs))
        return iter(SEGMENTS), INFO


@pytest.fixture
def vendor(monkeypatch: pytest.MonkeyPatch) -> type[FakeModel]:
    """Put a fake ``faster_whisper`` module in place of the real one."""
    FakeModel.made = []
    module = types.ModuleType(VENDOR)
    module.WhisperModel = FakeModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, VENDOR, module)
    return FakeModel


def test_module_imports_without_the_vendor() -> None:
    """The vendor is loaded lazily: importing the adapter needs nothing."""
    assert VENDOR not in sys.modules
    assert whisper.Whisper(whisper.SpeechSpec(threads=THREADS))


def test_transcript_is_the_json_the_site_reads() -> None:
    """Segments with words and probabilities, times in milliseconds."""
    got = whisper.transcript(iter(SEGMENTS), INFO)
    assert got['language'] == 'ru'
    assert got['duration'] == pytest.approx(3.142)
    first, second = got['segments']
    assert first == {
        'id': 1,
        'start': 0.0,
        'end': 1.2,
        'text': ' one two',
        'no_speech_prob': 0.01,
        'avg_logprob': -0.2,
        'words': [
            {'start': 0.0, 'end': 0.3, 'word': ' one', 'probability': 0.9},
            {'start': 0.5, 'end': 0.8, 'word': ' two', 'probability': 0.9},
        ],
    }
    assert second['words'] == []
    found, _flags = cutting.cues_from_whisper(got)
    assert [c['text'] for c in found] == ['one two', 'three']


def test_model_is_loaded_for_the_cpu_with_small_weights(
    vendor: type[FakeModel],
) -> None:
    """CPU, 8-bit weights, the given threads; Russian, words, voice filter."""
    speech = whisper.Whisper(whisper.SpeechSpec(threads=THREADS))
    got = speech.transcribe(CLIP, 'small')
    (model,) = vendor.made
    assert model.name == 'small'
    assert model.kwargs == {
        'device': 'cpu',
        'compute_type': 'int8',
        'cpu_threads': THREADS,
    }
    assert model.heard == [
        (
            str(CLIP),
            {'language': 'ru', 'word_timestamps': True, 'vad_filter': True},
        )
    ]
    assert len(got['segments']) == len(SEGMENTS)


def test_one_model_at_a_time(vendor: type[FakeModel]) -> None:
    """The same model is reused; another one replaces it; release drops it."""
    speech = whisper.Whisper(whisper.SpeechSpec(threads=THREADS))
    speech.transcribe(CLIP, 'small')
    speech.transcribe(CLIP, 'small')
    assert [m.name for m in vendor.made] == ['small']
    speech.transcribe(CLIP, 'large-v3')
    assert [m.name for m in vendor.made] == ['small', 'large-v3']
    assert speech._model is vendor.made[-1]
    speech.release()
    assert speech._model is None
    speech.transcribe(CLIP, 'large-v3')
    assert [m.name for m in vendor.made] == ['small', 'large-v3', 'large-v3']
