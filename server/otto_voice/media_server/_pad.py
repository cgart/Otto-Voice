"""MP3 silence-padding for short TTS clips.

Some receivers (especially updated firmware) swallow clips shorter than
~1 s — the receiver reports IDLE/ERROR before the audio reaches your
ears.  Padding them with trailing silence keeps the media stream alive
long enough for the receiver to transition to PLAYING and deliver the
audio.
"""
from __future__ import annotations

import asyncio
import logging

log = logging.getLogger(__name__)

# TTS backends produce 128 kbps CBR MP3 (16 bytes/ms).  Use this as a
# quick duration estimate when ffprobe is unavailable; the estimate is
# accurate enough for the padding decision.
_MP3_BYTES_PER_MS = 16  # 128 kbps


def _duration_estimate(audio: bytes) -> int:
    """Quick byte-length-based duration estimate (ms) for 128 kbps MP3."""
    return round(len(audio) / _MP3_BYTES_PER_MS)


async def _pad_via_ffmpeg(audio: bytes, target_ms: int) -> tuple[bytes, int]:
    """Pad `audio` to at least `target_ms` with trailing silence using ffmpeg.

    Returns `(padded_audio, actual_duration_ms)`.
    """
    target_s = target_ms / 1000.0
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-loglevel", "error",
        "-i", "pipe:0",
        "-af", f"apad=whole_dur={target_s}",
        "-c:a", "libmp3lame",
        "-b:a", "128k",
        "-f", "mp3",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(input=audio)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg pad failed: {err.decode('utf-8', 'replace')[:300]}")
    # ffmpeg's apad=whole_dur may overshoot slightly; the actual duration
    # is at least target_ms, so we return the byte-length estimate of the
    # output as a safe bound.
    return out, _duration_estimate(out)


async def pad_mp3_clip(audio: bytes, min_clip_ms: int) -> tuple[bytes, int]:
    """Ensure `audio` is at least `min_clip_ms` long.

    Returns `(audio_bytes, padded_duration_ms)`.  When the clip is
    already long enough (or `min_clip_ms` is 0), `audio_bytes` is the
    original input unchanged and `padded_duration_ms` is its estimated
    duration.

    The estimate is based on the byte length at 128 kbps CBR, which is
    what the TTS backends produce.  It does NOT need to be frame-
    accurate — it only bounds the post-playback wait in
    ``ChromecastPlayer._play_blocking``, and a few hundred ms of slack
    there is harmless.
    """
    if min_clip_ms <= 0:
        return audio, _duration_estimate(audio)
    estimate = _duration_estimate(audio)
    if estimate >= min_clip_ms:
        return audio, estimate
    try:
        return await _pad_via_ffmpeg(audio, min_clip_ms)
    except Exception:
        # ffmpeg missing or failed — the original clip is better than
        # nothing.  Log and return unpadded.
        log.warning("MP3 silence-pad failed (ffmpeg issue); using unpadded clip")
        return audio, estimate
