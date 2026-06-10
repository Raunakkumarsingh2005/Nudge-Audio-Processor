\
# Nudge Audio Processor — Complete Startup Guide

> Run this guide **top to bottom**, in order.
> Do each section once. After that, only **Step 5** is needed to start the app daily.

---

## Prerequisites Checklist

Before you start, make sure you have these installed:

| Tool | Check | Install |
|---|---|---|
| Python 3.10+ | `python --version` | [python.org](https://python.org) |
| Java 17+ | `java --version` | Required for Spring Boot backend |
| Maven | `mvn --version` | [maven.apache.org](https://maven.apache.org) |
| Modal CLI | `modal --version` | `pip install modal` |
| Kafka broker | running locally or on Confluent | See Step 2 |

---

## Step 1 — Set Up the Python Desktop App

Open a terminal in your project folder:

```bash
cd "d:\new laptop data\projects\Audio Processor"
```

### 1a. Create a virtual environment
```bash
python -m venv venv
venv\Scripts\activate
```

### 1b. Install dependencies
```bash
pip install -r requirements.txt
```

> **If PyAudioWPatch fails to install** (common on Windows), install it separately:
> ```bash
> pip install PyAudioWPatch --no-build-isolation
> ```

---

## Step 2 — Set Up Kafka

You need a running Kafka broker. Pick one:

### Option A — Local Kafka with Docker (easiest)
```bash
# Start Kafka + Zookeeper in one command
docker run -d --name nudge-kafka -p 9092:9092 \
  -e KAFKA_ZOOKEEPER_CONNECT=localhost:2181 \
  -e KAFKA_ADVERTISED_LISTENERS=PLAINTEXT://localhost:9092 \
  apache/kafka:latest
```
Your `KAFKA_BOOTSTRAP_SERVERS` = `localhost:9092`

### Option B — Confluent Cloud (free tier)
1. Go to [confluent.io](https://confluent.io) → sign up (free tier available)
2. Create a cluster → **Create topic**: `meeting-transcriptions`
3. Go to **API Keys** → create a key → save the API Key + Secret
4. Your `KAFKA_BOOTSTRAP_SERVERS` = `pkc-xxxxx.region.aws.confluent.cloud:9092`

---

## Step 3 — Deploy the Modal Cloud Transcriber

This is a one-time deploy. After this, the GPU endpoint runs in the cloud permanently.

### 3a. Create a Modal account
```bash
modal token new
# Opens your browser — sign in with Google/GitHub
```

### 3b. Get a HuggingFace token (for speaker diarization)
1. Go to https://huggingface.co/settings/tokens → create a **Read** token
2. Accept model terms at:
   - https://huggingface.co/pyannote/speaker-diarization-3.1
   - https://huggingface.co/pyannote/segmentation-3.0

### 3c. Create Modal Secrets

```bash
# HuggingFace token
modal secret create huggingface-token HF_TOKEN=hf_YOUR_TOKEN_HERE

# Kafka credentials — fill in your broker details from Step 2
modal secret create kafka-credentials \
  KAFKA_BOOTSTRAP_SERVERS=localhost:9092 \
  KAFKA_TOPIC=meeting-transcriptions \
  KAFKA_SASL_USERNAME= \
  KAFKA_SASL_PASSWORD=
```

> For **Confluent Cloud**, fill in SASL_USERNAME and SASL_PASSWORD with your API key/secret.

### 3d. Deploy

```bash
# Make sure your venv is active first
venv\Scripts\activate

modal deploy modal_app/modal_transcriber.py
```

This takes **5–10 minutes** the first time (downloads Whisper + pyannote weights).

You'll see output like:
```
✓ Created web endpoint https://kumarsinghraunak27--nudge-transcriber-...modal.run
```

### 3e. Update config.py with the endpoint URL

Open `config.py` and set:
```python
MODAL_ENDPOINT_URL = "https://your-actual-url-from-above.modal.run"
```

---

## Step 4 — Start the Spring Boot Backend

In a **separate terminal**, navigate to your Spring Boot project (`nudge-monolith`):

```bash
cd "path\to\nudge-monolith"
mvn spring-boot:run
```

Wait until you see:
```
Started NudgeApplication in X.XXX seconds
```

> **Make sure** it's running on `http://localhost:8080` (matches `config.py` → `NUDGE_BACKEND_URL`).

### Verify the Kafka consumer is listening:
Look for this in the Spring logs:
```
KafkaListenerContainer ... - partitions assigned: [meeting-transcriptions-0]
```

---

## Step 5 — Start the Desktop App

```bash
cd "d:\new laptop data\projects\Audio Processor"
venv\Scripts\activate
python main.py
```

### First Run — Login
1. A browser window opens automatically to the Google login page.
2. Sign in with your Google account (the same one registered in the Nudge backend).
3. After login, the browser tab shows: **"Login successful! You can close this tab."**
4. Credentials are saved to `C:\Users\<you>\.nudge\credentials.json`.
5. The app icon appears in your **system tray**.

### Every Run After That
- No browser opens — credentials load from disk automatically.
- The system tray icon appears immediately.

---

## Step 6 — Record a Meeting

1. Open **Zoom**, **Google Meet** (in browser), or **Microsoft Teams**.
2. The tray app detects the meeting and shows a notification:
   > "Meeting Detected: Zoom"
3. Click **Yes** in the permission dialog.
4. The app shows **"Preparing… Loading transcription model"** (first request ~30s cold start).
5. When ready: **"Recording Started"** notification appears.
6. Talk normally — transcription happens in real time.
7. To stop: close the meeting app, or right-click the tray icon → **Stop Recording**.

### What happens during recording:
```
Every ~15 seconds:
  Audio chunk → Modal GPU (Whisper + Speaker diarization)
  → Results returned to desktop (written to Transcriptions/ folder)
  → Segments published to Kafka → Spring backend saves to DB
```

---

## Where to Find Your Transcripts

| Output | Location |
|---|---|
| Local `.txt` file | `Transcriptions/meeting_<name>_<date>.txt` |
| Spring DB | `transcription_segment` table, linked to a `Meeting` row |
| App log | `audio_processor.log` in the project root |

---

## Troubleshooting

### "Login timed out" on first run
- Make sure the Spring Boot backend is running on `http://localhost:8080`
- Check that `NUDGE_BACKEND_URL` in `config.py` matches where Spring is running

### "No audio captured" / silence skipped constantly
- Check Windows Sound settings → Playback → your speaker is set as Default
- WASAPI loopback captures **system speaker output**, not microphone only

### Kafka messages not reaching Spring
- Confirm the topic name is exactly `meeting-transcriptions` (with an **s**)
- Check Kafka is running: `docker ps` (if using Docker option)
- Check Spring logs for `KafkaListenerContainer` errors

### Modal cold start takes 2+ minutes
- Normal on first request after 5+ minutes of idle — the container restarts
- Subsequent requests within 5 minutes are instant (warm container)

### Re-login (token expired after 24h)
- The app will log an error. Delete `C:\Users\<you>\.nudge\credentials.json` and restart:
  ```bash
  del %USERPROFILE%\.nudge\credentials.json
  python main.py
  ```

---

## Daily Startup (After Initial Setup)

Once everything is set up, daily use is just:

```bash
# Terminal 1 — Spring Boot backend
cd nudge-monolith && mvn spring-boot:run

# Terminal 2 — Python desktop app
cd "Audio Processor" && venv\Scripts\activate && python main.py
```

Modal runs in the cloud — no need to start it separately.
