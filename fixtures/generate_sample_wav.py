"""Generate a short deterministic WAV fixture using Python stdlib only.

Creates fixtures/sample_driver_note.wav (16 kHz, mono, 16-bit PCM, 1.5 seconds)
so the web SPA upload flow and optional Amazon Transcribe wiring can be tested
without downloading external audio files or ML weights.
"""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

SAMPLE_RATE = 16000
DURATION_SEC = 1.5
AMPLITUDE = 0.25


def generate_wav(output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    total_frames = int(SAMPLE_RATE * DURATION_SEC)

    # Gentle three-tone telemetry cue pattern (440 Hz, 554.37 Hz, 659.25 Hz)
    tones = (
        (0.0, 0.35, 440.0),
        (0.45, 0.80, 554.37),
        (0.90, 1.35, 659.25),
    )

    frames = bytearray()
    for i in range(total_frames):
        t = i / SAMPLE_RATE
        sample = 0.0
        for start, end, freq in tones:
            if start <= t <= end:
                # Smooth linear fade in/out envelope to avoid clicks
                seg_len = end - start
                pos = (t - start) / seg_len
                env = min(1.0, pos / 0.1, (1.0 - pos) / 0.1)
                sample = math.sin(2.0 * math.pi * freq * t) * env * AMPLITUDE
                break
        pcm = max(-32767, min(32767, int(sample * 32767)))
        frames.extend(struct.pack("<h", pcm))

    with wave.open(str(output_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(frames))

    return output_path


def main() -> None:
    target = Path(__file__).resolve().parent / "sample_driver_note.wav"
    out = generate_wav(target)
    size_bytes = out.stat().st_size
    print(f"Generated {out} ({size_bytes} bytes, {SAMPLE_RATE} Hz mono PCM, {DURATION_SEC}s)")


if __name__ == "__main__":
    main()
