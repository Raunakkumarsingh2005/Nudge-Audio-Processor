# Nudge Audio Processor — Changes Made (Spring Backend Integration)

> **What:** Python desktop app updated to integrate with the Spring Boot Nudge backend via Kafka.
> **When:** April 2026
> **Why:** The Spring backend now expects `userId` and `isFinal` in every Kafka message, and
> expects the desktop client to authenticate via OAuth2 before sending any data.

---

## Files Changed

### 1. `auth.py` — **NEW FILE**

**What it does:**
Implements the OAuth2 for Native Apps flow (RFC 8252) to authenticate the user with the
Spring Boot backend and persist credentials to disk.

**Key behaviour:**
- On first run: binds a one-shot HTTP server on `localhost:9876`, opens the browser to
  the Spring Google OAuth2 login URL (`?client=desktop`), catches the redirect, extracts
  `token` + `userId`, saves them to `~/.nudge/credentials.json`.
- On subsequent runs: loads credentials from file silently (no browser needed).
- `ensure_logged_in(force=True)` can be called to trigger re-auth (e.g. on HTTP 401).
- `get_credentials()` returns `(token, user_id)` for use by other modules.

---

### 2. `config.py` — **MODIFIED**

**What changed:**
- Added `import pathlib`
- Added three new constants under a new `# Nudge Backend Integration` section:

```python
NUDGE_BACKEND_URL     = "http://localhost:8080"
NUDGE_CALLBACK_PORT   = 9876
NUDGE_CREDENTIALS_PATH = pathlib.Path.home() / ".nudge" / "credentials.json"
```

**Why:**
The `auth.py` module and `modal_client.py` need these values. Centralising them in
`config.py` keeps all tunable settings in one place.

---

### 3. `main.py` — **MODIFIED**

**What changed:**
- Added `import auth`
- Added auth block near the top of `run()`, before the meeting detector starts:

```python
try:
    auth.ensure_logged_in()
    _, user_id = auth.get_credentials()
    logger.info("Authenticated as userId=%s", user_id)
except Exception as exc:
    logger.error("Authentication failed: %s", exc)
```

**Why:**
Credentials must be available before any recording session begins, since `ModalClient`
reads `userId` at `start()`. The `try/except` means a missing backend doesn't crash the
app — it just logs a warning and sends messages without `userId` (which the backend will
reject for new sessions, but gracefully).

---

### 4. `modal_client.py` — **MODIFIED**

**What changed:**

#### a) Added `import auth`

#### b) New `_user_id` instance variable
```python
self._user_id: Optional[str] = None
```

#### c) `start()` — loads userId from credentials
```python
_, self._user_id = auth.get_credentials()
```
Also logs `user_id` in the startup log message.

#### d) `_worker()` — sends isFinal signal on sentinel
When the `None` sentinel is pulled from the queue (recording stopped), instead of just
`break`ing, it now calls `_send_is_final_signal()` first.

#### e) New `_send_is_final_signal()` method
Sends a minimal POST to Modal with `is_final=true` and 100ms of silence audio.
This is the signal that tells the Spring backend to flip the meeting to `PROCESSING`.

#### f) `_send_to_modal()` → refactored into `_post_to_modal()`
The implementation was extracted into `_post_to_modal(wav_bytes, chunk_id, is_final)`.
`_send_to_modal()` now delegates to it with `is_final=False`.

#### g) `_post_to_modal()` — passes userId and isFinal in POST body
```python
data={
    "chunk_id":  str(chunk_id),
    "session_id": self._session_id,
    "user_id":   self._user_id or "",   # NEW
    "is_final":  "true" if is_final else "false",  # NEW
},
```

---

### 5. `modal_app/modal_transcriber.py` — **MODIFIED**

**What changed:**

#### a) `TranscriptionSegment.to_kafka_message()` — new parameters
```python
def to_kafka_message(
    self,
    session_id: str,
    chunk_id: int,
    user_id: str = "",      # NEW
    is_final: bool = False, # NEW
) -> dict:
```
The returned dict now includes:
```python
"userId":  user_id,
"isFinal": is_final,
```

#### b) `transcribe_endpoint` — reads new form fields
```python
user_id  = form.get("user_id", "")
is_final = form.get("is_final", "false").lower() == "true"
```

#### c) `_publish_to_kafka()` — updated call site
```python
self._publish_to_kafka(segments, session_id, chunk_id, user_id, is_final)
```

#### d) `_publish_to_kafka()` — new parameters
```python
def _publish_to_kafka(
    self,
    segments: list[TranscriptionSegment],
    session_id: str,
    chunk_id: int,
    user_id: str = "",      # NEW
    is_final: bool = False, # NEW
) -> None:
```
Passes `user_id` and `is_final` through to `to_kafka_message()`.

#### e) Fixed default Kafka topic name
```python
# BEFORE:
topic = os.environ.get("KAFKA_TOPIC", "meeting-transcripts")

# AFTER:
topic = os.environ.get("KAFKA_TOPIC", "meeting-transcriptions")
```
The Spring backend listens on `meeting-transcriptions` (with an **s**). The old default
had a typo that would have caused messages to go to the wrong topic if `KAFKA_TOPIC`
wasn't explicitly set in the Modal Secret.

---

## What Was NOT Changed

Per the handoff document (`PYTHON_AGENT_HANDOFF.md`), the following were intentionally
left untouched:

| Component | Status |
|---|---|
| Whisper transcription logic (`_run_whisper`) | ✅ Unchanged |
| pyannote diarization pipeline (`_run_diarization`, `_align_speakers`) | ✅ Unchanged |
| Modal GPU container image / dependency pins | ✅ Unchanged |
| Audio capture (`audio_capture.py`) | ✅ Unchanged |
| Silence detection / chunking logic | ✅ Unchanged |
| Meeting detection (`meeting_detector.py`) | ✅ Unchanged |
| `conversation_processor.py` | ✅ Unchanged |
| `speaker_identifier.py` | ✅ Unchanged |

---

## Kafka Message Schema — Before vs After

| Field | Before | After |
|---|---|---|
| `sessionId` | ✅ Present | ✅ Present (no change) |
| `userId` | ❌ Missing | ✅ **Added** |
| `isFinal` | ❌ Missing | ✅ **Added** |
| `chunkId` | ✅ Present | ✅ Present (no change) |
| `speaker` | ✅ Present | ✅ Present (no change) |
| `text` | ✅ Present | ✅ Present (no change) |
| `startMs` | ✅ Present | ✅ Present (no change) |
| `endMs` | ✅ Present | ✅ Present (no change) |
| `detectedLanguage` | ✅ Present | ✅ Present (no change) |
| `timestamp` | ✅ Present | ✅ Present (no change) |
| Default topic name | `meeting-transcripts` | `meeting-transcriptions` (**fixed**) |

---

## New File Created

| Path | Purpose |
|---|---|
| `auth.py` | OAuth2 login flow + credential persistence |
| `docs/APPLICATION_FLOW.md` | End-to-end application flow documentation |
| `docs/CHANGES.md` | This document |
