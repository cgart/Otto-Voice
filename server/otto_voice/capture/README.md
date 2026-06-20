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

## Requirements

These requirements specify *what* `capture` must do so that a
re-implementation drops into the orchestrator unchanged. "Shall" is
normative; "may" is permissive. Companion docs:
`docs/architecture.md §2 #2–#5`, `docs/state-machine.md` guards.

### Layering

- **CAP-R1** `capture` shall depend only on `core` (specifically
  `core.events.{WakeEvent, CaptureClip}`). It shall not import from
  `orchestration` or `media_server`. Optional third-party libraries
  (`numpy`, `openwakeword`) are permitted; they are loaded lazily so
  unit tests can exercise the package without them.
- **CAP-R2** `capture` shall expose every type listed in §"Public
  API" via `otto_voice.capture` so callers do not have to reach into
  submodules.

### Rolling ring buffer (`ringbuffer.py`)

- **CAP-R10** `RingBuffer(sample_rate_hz, seconds)` shall allocate
  exactly `sample_rate_hz * seconds * 2` bytes (2 bytes/sample for
  PCM16) and never re-allocate during its lifetime. `seconds <= 0`
  shall raise `ValueError`.
- **CAP-R11** `append(frame)` shall reject frames whose length is
  not a multiple of 2 with `ValueError`. Empty frames shall be
  no-ops.
- **CAP-R12** `append(frame)` shall be O(`len(frame)`) and never
  copy the entire buffer. When `frame` is larger than the buffer,
  only its trailing `capacity` bytes shall be retained.
- **CAP-R13** `extract_last(seconds)` shall return a *contiguous*
  `bytes` copy of the most recent `seconds` of audio, truncated to
  whatever has actually been written so far. The returned object
  shall not alias the internal buffer (so a subsequent `append` can
  safely mutate the buffer). Requesting more than the buffer holds
  shall return what is available; requesting `0` or with no writes
  shall return `b""`.
- **CAP-R14** `RingBuffer` shall be safe for single-producer,
  single-consumer use under a `threading.Lock` so the `aiohttp`
  ingest task and the wake-handling task can interleave reads and
  writes without corruption. Multi-producer/multi-consumer is out of
  scope for v1.
- **CAP-R15** `reset()` shall zero the write position and "bytes
  written" counter without re-allocating; the underlying bytes may
  remain intact (extraction depends on `bytes_written`, not the
  raw buffer contents).

### Wake-word detection (`wakeword.py`)

- **CAP-R20** `WakeWordEngine` shall be a Protocol with
  `feed(pcm16: bytes) -> WakeEvent | None` and `reset() -> None`.
  Implementations shall be synchronous; the orchestrator calls them
  on the audio frame path.
- **CAP-R21** A real wake hit shall return a `WakeEvent` whose
  `confidence` is the underlying engine's score in `[0.0, 1.0]` and
  whose `phrase_id` matches the configured phrase identifier
  (`wakeword.phrase_id`, default `"ok_otto"`).
- **CAP-R22** `OpenWakeWordEngine` shall load the wake-word model file
  located at `wakeword.model_path` lazily on construction (so unit
  tests that do not need it never import `onnxruntime`). Multiple
  models per file are not supported in v1; the engine shall key on
  the first model name returned by the library.
- **CAP-R27** `OpenWakeWordEngine` shall select openWakeWord's
  `inference_framework` from the model-file extension: `"onnx"` for a
  `.onnx` path, otherwise `"tflite"`. openWakeWord defaults to `tflite`
  and *rejects* an `.onnx` model whenever the tflite runtime
  (a hard openwakeword dependency) is importable, so the framework must
  be set explicitly for the default `.onnx` model to load.
- **CAP-R23** `OpenWakeWordEngine.feed(pcm16)` shall emit a
  `WakeEvent` only when the model score is `>= confidence_threshold`
  configured at construction. After a positive emission it shall
  reset its internal state so the next emission requires a fresh
  speech onset.
- **CAP-R28** `OpenWakeWordEngine.feed` shall log for observability /
  threshold tuning (audio_processing lane): a detection at INFO
  (`confidence` + `threshold`), and a *near-miss* at DEBUG for scores in
  `[0.1, confidence_threshold)` — so an operator can watch the score
  stream at DEBUG without flooding INFO with the ~0.0 scores of silence.
- **CAP-R24** `FakeWakeEngine` shall emit one `WakeEvent` on the
  next `feed()` call after `trigger()` is invoked, and nothing
  otherwise. It exists for tests and for compatibility paths where
  the upstream device drives capture without local wake.
- **CAP-R25** `CooldownGate(cooldown_seconds)` shall reject
  consecutive admissions whose monotonic timestamps differ by less
  than `cooldown_seconds`. `force_block(now)` shall reset the
  internal "last admit" so the gate stays closed for at least one
  more `cooldown_seconds` interval (used by the orchestrator at the
  end of a turn to suppress self-triggering on tail audio).
- **CAP-R26** Cooldown shall be enforced *outside* the engine, by
  the orchestrator. The wake engine itself shall not know about
  cooldown.

### Silence / end-pointing (`silence.py`)

- **CAP-R30** `rms_energy(pcm16)` shall return the RMS of the
  PCM16-LE samples in the chunk as a non-negative float. An empty
  chunk shall return `0.0`.
- **CAP-R31** `SilenceDetector(params, sample_rate_hz=16000)` shall
  process incoming PCM16 by re-windowing into fixed 20 ms
  sub-windows so the EMA smoothing factor `smoothing_alpha` is
  time-invariant: a longer chunk decays the smoothed energy by
  proportionally more.
- **CAP-R32** For each sub-window the detector shall update an EMA
  `smoothed = α·e + (1-α)·smoothed`, track `peak = max(peak,
  smoothed)`, and accumulate either `speech_seen_ms` (when
  `smoothed >= threshold()`) or `silence_run_ms` (when `<`).
  Silence run shall reset to `0` whenever a speech window is seen.
- **CAP-R33** `threshold()` shall return `fixed_threshold` until
  `peak >= speech_peak_threshold`, after which it shall return
  `max(fixed_threshold, peak * silence_ratio)`. The intent is a
  loud-room dynamic floor that never goes below the fixed value.
- **CAP-R34** `should_stop()` shall return `True` iff
  `silence_run_ms >= silence_duration_ms` (default 1500 ms). Reset
  shall zero all internal counters.
- **CAP-R35** Default parameter values shall match `core.config.
  SilenceConfig` so wiring through `RuntimeConfig.audio.silence`
  produces identical behaviour: `fixed_threshold=520.0`,
  `speech_peak_threshold=1500.0`, `silence_ratio=0.20`,
  `silence_duration_ms=1500`, `smoothing_alpha=0.2`.

### Ambient loudness monitor (`loudness.py`)

- **CAP-R36** `LoudnessMonitor(measure_interval_seconds,
  report_interval_seconds=None, smoothing_alpha=0.4,
  clock=time.monotonic)` shall keep an EMA-smoothed estimate of ambient
  room loudness in `current_rms` (`None` until the first sample) on two
  independent cadences. `observe(pcm16)` shall (a) *measure* — at most
  once per `measure_interval_seconds` (a CPU saver — between ticks it
  does not read the audio) compute the frame's `rms_energy` and fold it
  into the EMA; and (b) *report* — return the current smoothed RMS at
  most once per `report_interval_seconds` (defaulting to the measure
  interval when `None`), else return `None`. The first observed frame is
  always measured. The orchestrator feeds idle (between-turn) frames in
  for the automatic volume profile (ORCH-R42).

### Capture session (`capture.py`)

- **CAP-R40** `CaptureSession` shall own exactly one in-flight
  utterance: prebuffer bytes prepended once at construction, plus
  every PCM16 chunk fed via `feed(pcm16)`. The prebuffer shall be
  pushed through the silence detector at construction so its peak /
  smoothed values are not surprised by the first live frame.
- **CAP-R41** `feed(pcm16)` shall (a) ignore empty input, (b)
  append the chunk to the internal buffer, (c) update
  `live_duration_ms` (only chunks added *after* the prebuffer count
  toward live duration), and (d) call
  `silence_detector.update(chunk)`.
- **CAP-R42** `is_timeout()` shall be `True` when
  `live_duration_ms >= max_utterance_seconds * 1000`. `is_done()`
  shall be `True` when the silence detector says so OR a hard
  timeout has hit.
- **CAP-R43** `seal()` shall return `(status, clip-or-None)` where
  `status` is one of `CaptureResult.{OK, TOO_SHORT, TIMEOUT}`:
   - `TOO_SHORT` (no clip) when
     `silence_detector.speech_duration_ms < min_speech_ms`;
   - `TIMEOUT` when speech-min was met *and* `is_timeout()`;
   - `OK` otherwise (silence-detected end).
- **CAP-R44** When `seal()` returns a clip, the clip shall be a
  `core.events.CaptureClip` carrying the concatenated prebuffer +
  live PCM, the configured `sample_rate_hz` (16000), the integer
  duration in milliseconds derived from the byte length, the
  `captured_at` set at session construction (defaults to
  `datetime.now(UTC)`), and the `room_id` passed in.
- **CAP-R45** `CaptureSession` shall not interact with the network,
  the state machine, or the wake/cooldown gate. It is a pure
  in-memory accumulator driven by the orchestrator.
