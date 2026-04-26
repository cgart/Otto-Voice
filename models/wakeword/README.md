# Wake-word models

The voice server expects an ONNX wake-word model at the path configured
under `wakeword.model_path` (default `/models/wakeword/ok_nabu.onnx`).

Important: ESPHome / micro-wake-word `.tflite` models are not drop-in
replacements for Otto Voice's server-side openWakeWord path. Otto Voice
expects openWakeWord-compatible models for the server wake detector.

## Quick start with the openWakeWord placeholders

The `openwakeword` Python package ships with a number of pre-trained
models including `ok_nabu`, `alexa`, `hey_jarvis`, `hey_mycroft`. After
the container starts once, copy the desired model file from inside the
container:

```sh
docker compose cp otto-voice:/usr/local/lib/python3.11/site-packages/openwakeword/resources/models/ok_nabu_v0.1.onnx \
    ./models/wakeword/ok_nabu.onnx
```

(filenames in the upstream package may include version suffixes;
adjust as needed)

then update the integration config to point at this model file (or just
keep the default `ok_nabu.onnx` filename).

## Training a custom wake word

openWakeWord supports synthetic-data training using TTS:

1. Open the [openWakeWord training notebook](https://github.com/dscripka/openWakeWord)
   (Colab is easiest).
2. Provide your phrase (e.g. "Okay Otto").
3. The notebook generates thousands of variations using Piper TTS,
   augments with noise, and trains a small CNN.
4. The output is an `.onnx` file (and optional `.tflite`).
5. Drop the file into this directory and update `wakeword.model_path` /
   `wakeword.phrase_id` in the HA integration.

## v3 placeholder note

This directory may also hold companion artifacts (e.g. melspec models)
that the openWakeWord pipeline expects in the same folder. Consult the
upstream README for current requirements.
