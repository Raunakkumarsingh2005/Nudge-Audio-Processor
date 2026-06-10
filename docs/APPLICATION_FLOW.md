# Nudge Audio Processor — Complete Application Flow

> **Audience:** Developers working on either the Python desktop app or the Spring Boot backend.
> **Last updated:** April 2026

---

## System Overview

```
┌──────────────────────────────────────────────────────┐
│           Nudge Desktop App (Python)                 │
│                                                      │
│  main.py                                             │
│    │                                                 │
│    ├── auth.py        OAuth2 login → JWT + userId    │
│    ├── MeetingDetector  watches for Zoom/Teams/Meet  │
│    ├── AudioCapture     WASAPI loopback + mic        │
│    ├── ModalClient      sends WAV chunks to cloud    │
│    └── ConversationProcessor  writes local .txt      │
└──────────────────┬───────────────────────────────────┘
                   │  HTTPS multipart POST
                   ▼
┌──────────────────────────────────────────────────────┐
│           Modal Cloud (NVIDIA T4 GPU)                │
│                                                      │
│  modal_transcriber.py                                │
│    ├── Whisper large-v3   → English transcript       │
│    ├── pyannote 3.1       → speaker diarization      │
│    ├── Align speakers with transcript                │
│    └── KafkaProducer      → meeting-transcriptions   │
└──────────────────┬───────────────────────────────────┘
                   │  Kafka JSON messages
                   ▼
┌──────────────────────────────────────────────────────┐
│           Spring Boot Backend (nudge-monolith)       │
│                                                      │
│  KafkaService → TranscriptionService                 │
│    ├── Lookup Meeting by sessionId                   │
│    ├── Auto-create Meeting (first chunk only)        │
│    ├── Idempotency check by chunkId                  │
│    ├── Save TranscriptionSegment                     │
│    └── isFinal=true → Meeting.status = PROCESSING   │
└──────────────────────────────────────────────────────┘
```

---

## Stage 1 — App Startup & Authentication

**File:** `main.py`, `auth.py`

1. `NudgeAudioProcessor.__init__()` wires all modules together.
2. `run()` calls **`auth.ensure_logged_in()`** before anything starts.

### First Run (no credentials file)
- `auth.py` binds a one-shot HTTP server to `http://127.0.0.1:9876`.
- Opens the user's default browser to:
  ```
  http://localhost:8080/login/oauth2/authorization/google?client=desktop
  ```
- Spring detects `?client=desktop` → redirects back to:
  ```
  http://localhost:9876/callback?token=eyJ...&userId=f3a1b2c4-...
  ```
- `_CallbackHandler.do_GET()` extracts `token` + `userId` from query params.
- Credentials are written to `~/.nudge/credentials.json`:
  ```json
  { "token": "eyJ...", "userId": "f3a1b2c4-..." }
  ```

### Subsequent Runs
- `auth.py` finds `~/.nudge/credentials.json`, loads it, returns immediately.
- No browser is opened.

### Token Expiry (24h)
- Any backend API call that returns HTTP 401 should trigger:
  ```python
  auth.ensure_logged_in(force=True)
  ```
- The entire browser login flow runs again and overwrites the credentials file.

---

## Stage 2 — Meeting Detection

**File:** `meeting_detector.py`

- Runs in a background thread, polling every `MEETING_SCAN_INTERVAL` seconds (default: 5s).
- Checks two things:
  1. **Native apps:** Looks for `Zoom.exe`, `Teams.exe`, `Msteams.exe`, `CiscoCollabHost.exe`, `slack.exe`.
  2. **Browser meetings:** Scans window titles of `chrome.exe`, `msedge.exe`, `firefox.exe` for keywords like `"Meet -"`, `"Microsoft Teams"`.
- On detection → calls `_handle_meeting_detected(meeting_name)` on the main controller.
- On app close → calls `_handle_meeting_ended(meeting_name)`.

---

## Stage 3 — User Permission

**File:** `main.py`, `app_ui.py`

- A system tray dialog asks the user:
  > "Start transcribing [meeting_name]?"
- If user clicks **Yes** or **Always** → `_start_recording()` is called.
- If user clicks **No** → meeting is skipped, state resets.
- **Always** mode remembers the app name in `.always_allow.json` for future detections without prompting.

---

## Stage 4 — Recording Pipeline Startup

**File:** `main.py`, `audio_capture.py`, `modal_client.py`

The startup runs in a dedicated thread (`StartPipeline`) in this exact order:

```
Step 1: AudioCapture.start()      — WASAPI loopback stream opens immediately
        ↓                           Chunks queue while Step 2 runs
Step 2: ModalClient.start()       — loads credentials, generates session_id (uuid4)
        ↓                           Starts worker thread
Step 3: Notification shown        — "Recording started"
```

> **Why this order?** The WASAPI loopback stream must open before the GPU model
> loads (which takes ~25-30s). Audio queues safely while the model warms up.

`ModalClient.start()` also:
- Calls `auth.get_credentials()` to retrieve the `userId`
- Generates a fresh `SESSION_ID = uuid.uuid4()` — **unique per recording session**
- Resets `chunk_index = 0`

---

## Stage 5 — Audio Capture

**File:** `audio_capture.py`

- Captures system audio via **WASAPI Loopback** (all speaker output).
- Optionally mixes in **microphone** input (scaled by `MIC_VOLUME_SCALE = 0.8`).
- Audio spec: **16 kHz mono float32**.
- Every `AUDIO_CHUNK_DURATION` seconds (default: 15s), a `np.float32` array is put on `_audio_queue`.
- A `None` sentinel is placed on the queue when recording stops.

---

## Stage 6 — Cloud Transcription (Modal)

**File:** `modal_client.py` → `modal_app/modal_transcriber.py`

### Local Side (`modal_client.py`)

The `_worker` thread:
1. Pulls a chunk from the audio queue.
2. **Silence gate:** if RMS < `SILENCE_THRESHOLD` (0.01), the chunk is skipped (saves bandwidth).
3. Serializes the `np.float32` array → 16-bit PCM WAV bytes.
4. POSTs to the Modal HTTPS endpoint with:
   ```
   audio      = <WAV bytes>
   chunk_id   = <sequential integer, 0-based>
   session_id = <UUID generated at start()>
   user_id    = <UUID from credentials.json>
   is_final   = "false"  (or "true" for the termination signal)
   ```
5. When the sentinel (`None`) is received → sends a **final signal**: a minimal POST with `is_final=true` and 100ms of silence audio.

### Cloud Side (`modal_app/modal_transcriber.py`)

On every POST:
1. **Decode WAV** → `np.float32` array via `soundfile`.
2. **Whisper large-v3** (`task="translate"`) → always outputs English text. Detects source language automatically.
3. **pyannote speaker-diarization-3.1** → produces `(start, end, speaker_label)` tuples.
4. **Align** speakers with Whisper segments by maximum time overlap.
5. **Return** segments JSON to the desktop client (for local file writing).
6. **Publish** to Kafka (see Stage 7).

---

## Stage 7 — Kafka Publishing (Modal → Spring)

**File:** `modal_app/modal_transcriber.py` → `_publish_to_kafka()`

For each aligned segment, one message is published to:
```
Topic: meeting-transcriptions
```

### Message Schema
```json
{
  "sessionId":        "e55cee0a-2224-4d44-8834-ee2feaa41add",
  "userId":           "f3a1b2c4-0000-0000-0000-aabbccddeeff",
  "isFinal":          false,
  "chunkId":          18,
  "speaker":          "SPEAKER_00",
  "text":             "and it is being sent to the model",
  "startMs":          7310,
  "endMs":            14990,
  "detectedLanguage": "hi",
  "timestamp":        "2026-04-15T14:37:28Z"
}
```

| Field | Source | Notes |
|---|---|---|
| `sessionId` | `ModalClient.start()` | `uuid4()`, constant for entire recording |
| `userId` | `~/.nudge/credentials.json` | From Spring backend after OAuth2 login |
| `isFinal` | Sentinel detection in `ModalClient._worker` | `true` only on last chunk |
| `chunkId` | `_chunk_index` counter | 0-based, increments per non-silent chunk |
| `speaker` | pyannote diarization | e.g. `SPEAKER_00`, `SPEAKER_01` |
| `text` | Whisper large-v3 | Always English (task="translate") |
| `startMs` / `endMs` | Whisper segment times × 1000 | Milliseconds within this chunk |
| `detectedLanguage` | Whisper info.language | BCP-47 code e.g. `"hi"`, `"en"` |
| `timestamp` | `time.gmtime()` at publish time | ISO-8601 UTC wall clock |

---

## Stage 8 — Spring Backend Processing

**Files:** `KafkaService.java`, `TranscriptionService.java`

### On Every Kafka Message
1. `KafkaService` deserializes the raw JSON → `TranscriptionSegment` entity.
2. `TranscriptionService.processSegment()` runs inside a `@Transactional` method:

```
Does a Meeting with this sessionId exist?
         │
    ┌────┴────┐
    NO       YES
    │         │
    ▼         ▼
Auto-create   Idempotency check:
Meeting       Does this chunkId already exist for this meetingId?
(with userId)     │
    │         ┌───┴───┐
    │        YES      NO
    │         │       │
    │        SKIP    Save TranscriptionSegment to DB
    │
    └──────────── If isFinal=true → Meeting.status = PROCESSING
```

### Meeting Auto-Creation
- `userId` from the first chunk is used to look up the `Users` table.
- A new `Meeting` row is inserted with `sessionId` and `status = "ACTIVE"`.
- All subsequent chunks for the same `sessionId` find this meeting immediately.

### Idempotency
- `TranscriptionSegmentRepository.existsByMeeting_MeetingIdAndChunkId()` checks for duplicates.
- Kafka delivers at-least-once — duplicate chunks are silently skipped with a `WARN` log.

### Session End
- When `isFinal=true` arrives, `meeting.status` is set to `"PROCESSING"`.
- This signals downstream AI processing can begin.

---

## Stage 9 — Local Transcript File

**File:** `conversation_processor.py`

In parallel with Kafka publishing, the Modal response segments are also:
1. Dispatched via `on_segments` callback to `ConversationProcessor.process_segments()`.
2. Written to a local `.txt` file in `Transcriptions/` in real time.
3. Format:
   ```
   [14:37:28] SPEAKER_00 [hi]: and it is being sent to the model
   ```
4. Language label is included on every line.
5. A footer with duration, segment count, and word count is written on `end_meeting()`.

---

## Stage 10 — Recording Stop & Finalization

**File:** `main.py`

Triggered either by:
- Meeting app closing (auto-detected by `MeetingDetector`)
- Manual stop from the system tray menu

### Stop Sequence
```
1. AudioCapture.stop()         → No new chunks enter the queue
2. MeetingDetector.clear_state()
3. _finalize() thread starts:
   a. ModalClient.stop(wait=True) → drains remaining queue chunks + sends isFinal signal
   b. sleep(2)                    → lets in-flight SegmentCallback threads finish writing
   c. ConversationProcessor.end_meeting() → writes footer, closes file
4. UI set to idle
5. Notification: "Transcript saved to ..."
```

---

## Configuration Reference

| Config Key | Default | Purpose |
|---|---|---|
| `MODAL_ENDPOINT_URL` | *(set after deploy)* | Modal HTTPS transcription endpoint |
| `NUDGE_BACKEND_URL` | `http://localhost:8080` | Spring Boot backend URL |
| `NUDGE_CALLBACK_PORT` | `9876` | OAuth2 callback listener port |
| `NUDGE_CREDENTIALS_PATH` | `~/.nudge/credentials.json` | JWT + userId storage |
| `AUDIO_CHUNK_DURATION` | `15` | Seconds per audio chunk |
| `SILENCE_THRESHOLD` | `0.01` | RMS below this = silent chunk (skipped) |
| `AUDIO_SAMPLE_RATE` | `16000` | Hz (Whisper optimal) |
| `MEETING_SCAN_INTERVAL` | `5` | Seconds between meeting detection polls |
