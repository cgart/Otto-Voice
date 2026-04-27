# `otto_voice.capture` — wake detection + utterance assembly

## Purpose

Turns a continuous stream of PCM16 frames into a single sealed audio
clip representing one user utterance. Three responsibilities, in order:

1. **Wake-word detection** — watches the live stream and signals
   when the configured phrase is heard with high enough confidence.
2. **Utterance capture** — once wake fires, prepends the prebuffer
   from the ring buffer, then keeps appending live frames.
3. **End-pointing (silence detection)** — decides when to stop
   capturing and seal the clip, using EMA-smoothed frame-level
   energy + a dynamic threshold derived from the speech peak.

`capture` does NOT touch the network, the state machine, or the
backends. It exposes pure Python objects that the orchestrator drives.

## Public API

```python
from otto_voice.capture import (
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

| Module        | Spec / contract                                                      |
|---------------|----------------------------------------------------------------------|
| `wakeword.py` | spec §7 (wake-word location + behavior + multi-word recommendation)  |
| `silence.py`  | spec §8.2 (energy-based silence detector with dynamic threshold)     |
| `capture.py`  | spec §8.1 (capture window: prebuffer / min-speech / hard timeout)    |
|               | spec §8.3 (end-pointing rule)                                        |

## Internal modules

| File          | What it does |
|---------------|--------------|
| `wakeword.py` | Wraps openWakeWord (ONNX wake-word model) with a thin `feed(pcm16) -> WakeEvent | None` interface. Ships `FakeWakeEngine` for tests (caller calls `.trigger()` to arm one synthetic wake). `CooldownGate` short-circuits subsequent wakes during a cooldown window so playback can't self-trigger. |
| `silence.py`  | `rms_energy()` pure function. `SilenceDetector` maintains EMA-smoothed energy, peak, dynamic threshold (`max(fixed_threshold, peak * silence_ratio)` once the speech peak has been observed), and `silence_run_ms`. `should_stop()` returns `True` after `silence_duration_ms` of below-threshold frames. |
| `capture.py`  | `CaptureSession` owns one in-flight utterance: prebuffer + live PCM. Feeds every chunk through the silence detector. `is_done()` true on either silence-detected or hard timeout. `seal()` returns `(status, CaptureClip | None)` — `OK`, `TOO_SHORT` (less than `min_speech_ms` of speech) or `TIMEOUT`. |

## How it interplays with the rest

```
   core.IngestServer                       core.RingBuffer
        | PCM frames                            ^
        v                                       | extract_last(prebuffer_seconds)
   orchestration.Orchestrator ----------------+
        |                                     |
        | pcm into wake engine                |
        v                                     |
   capture.WakeWordEngine ---WakeEvent--->    |
                                              |
        +--- (orchestrator opens session) ----+
        v
   capture.CaptureSession (consumes prebuffer + live PCM,
                           runs silence.SilenceDetector,
                           emits CaptureClip on seal)
        |
        v
   orchestration.Orchestrator ---> AU backend
```

- **In** from `core`: `RingBuffer` (for prebuffer extraction),
  `events.WakeEvent`/`CaptureClip` dataclasses.
- **Out** to `orchestration`: `CaptureClip` once `seal()` succeeds.
- The orchestrator owns the wake event queue and the per-satellite
  `CooldownGate`; `capture` itself doesn't know about cooldowns.

## Notes on extensibility (spec §21.2)

`WakeWordEngine` is a Protocol — adding a different engine (Porcupine,
local Whisper-based wake, hybrid local/cloud) means writing one new
module that emits `WakeEvent` and registering it via the orchestrator's
`wake_engine_factory`. Nothing in `core` or `media_server` changes.
