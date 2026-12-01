#!/usr/bin/env python3
"""Transcribe an audio file with faster-whisper and print the text.

Runs as a separate process so the model's memory is released right after.
Usage: transcribe.py <audio file>
"""

import os
import sys

from faster_whisper import WhisperModel

MODEL = os.environ.get("WHISPER_MODEL", "small")


def main() -> None:
    model = WhisperModel(MODEL, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 1)
    segments, _ = model.transcribe(sys.argv[1], language="ru", beam_size=1, vad_filter=True)
    print(" ".join(s.text.strip() for s in segments).strip())


if __name__ == "__main__":
    main()
