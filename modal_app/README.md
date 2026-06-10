# Modal App — Getting Started

## Prerequisites

### 1. Create a Modal account & install the CLI
```bash
pip install modal
modal token new          # Opens browser to authenticate
```

### 2. Getting a HuggingFace Token (for pyannote diarization)

pyannote/speaker-diarization-3.1 is a **gated model** — you must:

1. Go to https://huggingface.co/settings/tokens and create a token (**Read** permission is enough)
2. Accept the model terms at:
   - https://huggingface.co/pyannote/speaker-diarization-3.1
   - https://huggingface.co/pyannote/segmentation-3.0
3. Copy your token (starts with `hf_...`)

### 3. Create Modal Secrets

```bash
# HuggingFace token (for pyannote diarization)
modal secret create huggingface-token HF_TOKEN=hf_YOUR_TOKEN_HERE

# Kafka credentials (fill in when you have your broker details)
modal secret create kafka-credentials \
  KAFKA_BOOTSTRAP_SERVERS= \
  KAFKA_TOPIC=meeting-transcriptions \
  KAFKA_SASL_USERNAME=YOUR_API_KEY \
  KAFKA_SASL_PASSWORD=YOUR_API_SECRET
```

> For **unauthenticated / local Kafka**, leave SASL username/password blank:
> ```bash
> modal secret create kafka-credentials \
>   KAFKA_BOOTSTRAP_SERVERS= \
>   KAFKA_TOPIC=meeting-transcriptions \
>   KAFKA_SASL_USERNAME= \
>   KAFKA_SASL_PASSWORD=
> ```

### 4. Deploy

```bash
  modal deploy modal_app/modal_transcriber.py
```

Copy the printed HTTPS URL → paste into `config.py` as `MODAL_ENDPOINT_URL`.

### 5. Test locally (CPU fallback, no GPU cost)

```bash
modal run modal_app/modal_transcriber.py
```

---

## Without a HuggingFace Token (no diarization)

The app degrades gracefully. Every speaker will be labeled `"UNKNOWN"` but
transcription + translation to English will still work fully.

You can add diarization later by obtaining a HF token and re-deploying.

---

## Kafka Message Schema

Each transcribed segment produces one Kafka message:

```json
{
  "sessionId":        "550e8400-e29b-41d4-a716-446655440000",
  "userId":           "f3a1b2c4-0000-0000-0000-aabbccddeeff",
  "isFinal":          false,
  "chunkId":          42,
  "speaker":          "SPEAKER_00",
  "text":             "Let us review the quarterly numbers.",
  "startMs":          1200,
  "endMs":            3500,
  "detectedLanguage": "hi",
  "timestamp":        "2026-04-11T08:25:00Z"
}
```
