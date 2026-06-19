# Wake-word models

The voice server detects the wake word server-side with **openWakeWord**
(`onnxruntime`), loading the ONNX model at the path configured under
`wakeword.model_path` (default `/models/wakeword/ok_otto.onnx`).

Important: ESPHome / micro-wake-word `.tflite` models are **not** drop-in
replacements for Otto Voice's server-side openWakeWord path. Otto Voice
expects openWakeWord-compatible models for the server wake detector.

## Current model: `ok_otto.onnx`

The custom "ok otto" model is trained by the openWakeWord pipeline in the
companion repo at `otto-voice/oww-training/` (synthetic Piper TTS
positives across multiple voices/languages + the operator's recorded
real-voice clips, augmented with RIRs, AudioSet/FMA backgrounds, and real
ambient noise captured from the target device microphone; ACAV100M
features as bulk negatives). It exports `ok_otto.onnx`.

This file is gitignored — deploy it out-of-band (e.g. `scp` to the host
`./models/wakeword/` which is bind-mounted read-only into the container at
`/models`). The engine selects the inference framework from the file
extension, so `.onnx` loads regardless of whether the tflite runtime is
present.

Tune detection at deploy time via `wakeword.confidence_threshold` (and the
capture sliding window) rather than retraining.

## Fallback: stock openWakeWord models

The `openwakeword` package ships pre-trained models (`ok_nabu`, `alexa`,
`hey_jarvis`, `hey_mycroft`). To fall back to one, copy it out of the
container and point `wakeword.model_path` / `wakeword.phrase_id` at it:

```sh
docker compose cp otto-voice:/usr/local/lib/python3.11/site-packages/openwakeword/resources/models/ok_nabu_v0.1.onnx \
    ./models/wakeword/ok_nabu.onnx
```
