# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Speech boundary: a video's speech -> words with times (faster-whisper).

The only import site of ``faster_whisper`` (REQ-ARC-002), loaded lazily
inside the call that needs it: the module imports -- and every test runs
-- without the package and without a model. CPU only, 8-bit weights: the
NAS has no GPU. A model's weights are fetched by the vendor on first use
into the Hugging Face cache (``HF_HOME``, a CACHE directory).

The result is the transcript JSON the site's subtitle sync reads
(daetotyoma.com ``scripts/subtitles.mjs``): ``{language, duration,
segments: [{id, start, end, text, no_speech_prob, avg_logprob, words:
[{word, start, end, probability}]}]}``.
"""

from __future__ import annotations

import gc
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

DEVICE = 'cpu'
COMPUTE_TYPE = 'int8'
"""How the weights are held: 8-bit integers, the least memory on a CPU."""
_TIME_DIGITS = 3


@dataclass(frozen=True)
class SpeechSpec:
    """How the speech is heard: the threads a model gets and the language."""

    threads: int
    language: str = 'ru'


class Whisper:
    """Transcribe with at most one loaded model.

    Asking for another model drops the loaded one first, so two sets of
    weights never share the memory.
    """

    def __init__(self, spec: SpeechSpec) -> None:
        """Keep the knobs; no model is loaded until the first call."""
        self._spec = spec
        self._name = ''
        self._model: Any = None

    def transcribe(self, path: Path, model: str) -> dict[str, Any]:
        """Return the transcript of the file's speech, words with times."""
        segments, info = self._engine(model).transcribe(
            str(path),
            language=self._spec.language,
            word_timestamps=True,
            vad_filter=True,
        )
        return transcript(segments, info)

    def release(self) -> None:
        """Drop the loaded model and give its memory back."""
        self._model = None
        self._name = ''
        gc.collect()

    def _engine(self, model: str) -> Any:  # noqa: ANN401 -- the vendor's model
        """Return the loaded model, loading it when it is another one."""
        if self._name != model:
            self.release()
            from faster_whisper import WhisperModel

            self._model = WhisperModel(
                model,
                device=DEVICE,
                compute_type=COMPUTE_TYPE,
                cpu_threads=self._spec.threads,
            )
            self._name = model
        return self._model


def transcript(segments: Iterable[Any], info: Any) -> dict[str, Any]:  # noqa: ANN401 -- the vendor's records
    """Turn the vendor's segments into the transcript JSON.

    ``segments`` is lazy at the vendor: the speech is decoded while this
    walks it.
    """
    return {
        'language': str(getattr(info, 'language', '') or ''),
        'duration': _time(getattr(info, 'duration', 0.0) or 0.0),
        'segments': [_segment(seg) for seg in segments],
    }


def _time(seconds: float) -> float:
    """Round a time to milliseconds."""
    return round(float(seconds), _TIME_DIGITS)


def _segment(seg: Any) -> dict[str, Any]:  # noqa: ANN401 -- the vendor's record
    """Turn one vendor segment into its JSON form."""
    return {
        'id': int(seg.id),
        'start': _time(seg.start),
        'end': _time(seg.end),
        'text': str(seg.text),
        'no_speech_prob': float(seg.no_speech_prob),
        'avg_logprob': float(seg.avg_logprob),
        'words': [
            {
                'start': _time(w.start),
                'end': _time(w.end),
                'word': str(w.word),
                'probability': float(w.probability),
            }
            for w in (seg.words or [])
        ],
    }
