# `otto_voice.capture` — rolling buffer + wake detection + utterance assembly

## Purpose

Turns a continuous stream of PCM16 frames into a single sealed audio
clip representing one user utterance. Four responsibilities, in order:

1. **Rolling audio buffer** — keeps the last 8 seconds of PCM in
   memory so that when wake fires, we can prepend the prebuffer (the
   audio leading up to the trigger).
2. **Wake-word detection** — watches the live stream and signals
   when the configured phrase is heard with high enough confidence.
3. **Utterance capture** — once wake fires, prepends the prebuffer
   from the ring buffer, then keeps appending live frames.
4. **End-pointing (silence detection)** — decides when to stop
   capturing and seal the clip, using EMA-smoothed frame-level
   energy + a dynamic threshold derived from the speech peak.

`capture` does NOT touch the network, the state machine, or the
backends. It exposes pure Python objects that the orchestrator drives.

## Public API

```python
from otto_voice.capture import (
    # rolling buffer
    RingBuffer,

    # session
    CaptureSession, CaptureParams, CaptureResult,

    # silence / end-pointing
    SilenceDetector, SilenceParams, rms_energy,

    # wake-word
    WakeWordEngine,            # Protocol
    OpenWakeWordEngine,        # production: openWakeWord ONNX
    FakeWakeEngine,            # test/manual-trigger
    CooldownGate,              # debounces back-to-back wakes
)
```

## Contracts implemented

| Module          | Spec / contract                                                      |
|-----------------|----------------------------------------------------------------------|
| `ringbuffer.py` | spec §6.3 (rolling 8 s buffer, 5–15 s configurable, prebuffer extraction) |
| `wakeword.py`   | spec §7 (wake-word location + behavior + multi-word recommendation)  |
| `silence.py`    | spec §8.2 (energy-based silence detector with dynamic threshold)     |
| `capture.py`    | spec §8.1 (capture window: prebuffer / min-speech / hard timeout)    |
|                 | spec §8.3 (end-pointing rule)                                        |

## Internal modules

| File            | What it does |
|-----------------|--------------|
| `ringbuffer.py` | Lock-protected rolling PCM16 buffer (default 8 s, configurable 5–15 s via `audio.ring_buffer_seconds`). `append(pcm)` is O(len(pcm)) and never re-allocates. `extract_last(seconds)` returns the prebuffer at wake time. Single-producer (orchestrator's frame callback) / single-consumer (the wake handler) usage in v1. |
| `wakeword.py`   | Wraps openWakeWord (ONNX wake-word model) with a thin `feed(pcm16) -> WakeEvent | None` interface. Ships `FakeWakeEngine` for tests (caller calls `.trigger()` to arm one synthetic wake). `CooldownGate` short-circuits subsequent wakes during a cooldown window so playback can't self-trigger. |
| `silence.py`    | `rms_energy()` pure function. `SilenceDetector` maintains EMA-smoothed energy, peak, dynamic threshold (`max(fixed_threshold, peak * silence_ratio)` once the speech peak has been observed), and `silence_run_ms`. `should_stop()` returns `True` after `silence_duration_ms` of below-threshold frames. |
| `capture.py`    | `CaptureSession` owns one in-flight utterance: prebuffer + live PCM. Feeds every chunk through the silence detector. `is_done()` true on either silence-detected or hard timeout. `seal()` returns `(status, CaptureClip | None)` — `OK`, `TOO_SHORT` (less than `min_speech_ms` of speech) or `TIMEOUT`. |

## How it interplays with the rest

```
   core.IngestServer
        | PCM frames
        v
   orchestration.Orchestrator
        |
        |  for every frame:
        |    rb.append(pcm)             ── capture.RingBuffer
        |    wake.feed(pcm)             ── capture.WakeWordEngine ──┐
        |                                                            │ WakeEvent
        |                                                            ▼
        |  on wake hit:                                       wake-event queue
        |    prebuffer = rb.extract_last(...)
        |    open CaptureSession(prebuffer)
        |
        |  for every frame during capture:
        |    capture.feed(pcm) ── runs silence.SilenceDetector
        |    if capture.is_done(): seal() → CaptureClip
        |
        v
   orchestration.Orchestrator ──CaptureClip──▶ AU backend
```

- **In** from `core`: `events.WakeEvent` / `events.CaptureClip` dataclasses.
- **Out** to `orchestration`: `WakeEvent` and `CaptureClip`.
- The orchestrator owns the wake event queue and the per-satellite
  `CooldownGate`; `capture` itself doesn't know about cooldowns.

## Notes on extensibility (spec §21.2)

`WakeWordEngine` is a Protocol — adding a different engine (Porcupine,
local Whisper-based wake, hybrid local/cloud) means writing one new
module that emits `WakeEvent` and registering it via the orchestrator's
`wake_engine_factory`. Nothing in `core` or `media_server` changes.
