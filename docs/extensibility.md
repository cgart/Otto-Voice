# Otto Voice Server — Extensibility plan (v2 / v3)

Spec reference: §21.

## v2 — multiple microphone sources

Already mostly enabled by the v1 design.

What v1 already does:
- WebSocket path requires `?satellite_id=`.
- Ring buffer, capture session, wake detector are constructed
  per-`satellite_id` in `orchestrator.py` (currently capped at 1).
- All status events carry `satellite_id`.

What v2 needs to change:
1. Remove the "single satellite" admission guard in `ingest.py`.
2. Add per-satellite cooldown bookkeeping.
3. Track `binary_sensor.otto_voice_connected` per satellite (HA: device-per-satellite).
4. Optional: cross-satellite barge-in policy (if two satellites trigger
   close in time, prefer the higher-confidence wake).

No state-machine change is required; the state machine instance becomes
per-satellite.

## v2 — local speech processing

The audio-understanding backend is fronted by an interface
`AudioUnderstandingBackend`. Adding a local backend is a new module
under `server/otto_voice/backends/audio_understanding/local.py` that
implements the same Protocol.

Hybrid routing (e.g. local STT + cloud classification of "is this for
the assistant?") is implemented as a `RoutingBackend` that wraps two
backends — same Protocol, different composition.

Constraints v2 must preserve:
- HA integration contract unchanged.
- Gateway connector contract unchanged (provider-agnostic agent backend interface).
- Output-routing contract unchanged.
- State machine unchanged.

## v3 — automatic volume profiles (implemented)

Profile selection logic is isolated behind a `ProfileSelector`
interface:

```python
class ProfileSelector(Protocol):
    async def select(self, ctx: SelectionContext) -> str: ...
```

`SelectionContext` carries everything a policy might need: the config
default, the operator's runtime profile choice, the latest measured
room loudness + thresholds, scene metadata from the latest AU output,
and room context.

Two selectors ship today (both behind the same Protocol):

- **`ManualProfileSelector`** — returns the operator's runtime profile
  choice (`state.volume_profile`), falling back to
  `config.playback.default_profile`.
- **`AutoProfileSelector`** — maps the measured ambient room loudness to
  a profile via `profile_for_loudness()` and the configurable
  `playback.auto_volume.thresholds`. The three levels are `quiet`
  (night), `normal` (day) and `loud` (party). Loudness is produced by
  `capture.LoudnessMonitor`, which the orchestrator feeds idle
  (between-turn) frames into; it *measures* at most once per
  `auto_volume.measure_interval_seconds` (a CPU saver) and *reports* /
  logs at most once per `auto_volume.report_interval_seconds`.

`main.py` wires the auto selector when `playback.auto_volume.enabled`,
else the manual one. The orchestrator resolves the active volume in
three modes (see ORCH-R40/R41/R42):

1. `playback.profile_enabled = False` → manual volume slider only
   (`state.volume`), profiles bypassed.
2. profiles on, `auto_volume.enabled = False` → operator's selected
   profile.
3. profiles on, `auto_volume.enabled = True` → loudness-driven profile.

The playback layer never reads config directly; the orchestrator passes
it a resolved integer volume per turn. This is the only seam required.

## Other forward-compat seams

- **TTS output formats**: today MP3 only. The interface returns `bytes`
  + `mime`; if the cast adapter learns OPUS or FLAC, only the cast
  adapter changes.
- **Cast device types**: today `pychromecast`. Replacing with another
  output (wired speakers, Sonos, etc.) requires implementing the
  `Player` interface (`play_url`, `stop`, `events()`).
- **Wake-word engine swap**: openWakeWord today; swap to a different
  engine by writing one new module that emits `WakeEvent`.
