# Nudge Audio Processor (Python Sidecar)

The **Nudge Audio Processor** is a lightweight, headless Python subproject designed to run as a **Tauri Sidecar** process. It captures local system audio (remote participants) and microphone input (local speaker), mixes them, performs local Voice Activity Detection (VAD) to segment audio by conversational pauses, compresses the chunks into lossless FLAC, and streams them in batches to the Spring Boot backend.

This architecture ensures high-fidelity audio capture without overloading local system resources.

---

## Architecture Flow

```
   ┌───────────────────────────────────────────────┐
   │            Windows Host Audio API             │
   │  ┌───────────────────────┐ ┌───────────────┐  │
   │  │ WASAPI Loopback (Sys) │ │  Microphone   │  │
   │  └───────────┬───────────┘ └───────┬───────┘  │
   └──────────────┼─────────────────────┼──────────┘
                  ▼                     ▼
             [Resampled to 16kHz & Mixed to Mono]
                                │
                                ▼
                   [webrtcvad (30ms frames)]
                                │
                   ┌────────────┴────────────┐
                   ▼ (Speech End detected)   ▼ (Max 15s Limit)
             [Encode to FLAC]          [Encode to FLAC]
                   │                         │
                   └────────────┬────────────┘
                                ▼
                         [Audio Queue]
                                │
                                ▼
                 [Batcher (3–5 FLAC Chunks)]
                                │
                                ▼
             [HTTP POST to Spring Boot Backend]
```

---

## Core Features

- **Dual-Source Audio Capture**: Uses `PyAudioWPatch` to capture Windows system audio via WASAPI Loopback (removes the need for virtual audio cables to record Zoom/Teams/Webex outputs) alongside the default microphone input (local speaker).
- **On-the-Fly Audio Resampling & Mixing**: Automatically downsamples both audio sources to $16\,\text{kHz}$ mono float32 arrays (suitable for Whisper models) and mixes them dynamically using configured volume scaling.
- **Voice Activity Detection (VAD) Chunking**: Uses `webrtcvad` to analyze audio in 30ms frames. Rather than capturing fixed-duration audio blocks (which break sentences mid-word), it detects natural pauses (default: 1.0s of silence) and outputs logical conversational segments (min 2.0s). A safety cap of 15.0s is maintained.
- **In-Memory FLAC Encoding**: Losslessly encodes mixed audio chunks directly in memory using the `soundfile` library, reducing upload file size by approximately 60% compared to raw WAV, with zero disk write overhead.
- **Batched API Uploading**: Employs a multi-threaded design where a background `uploader` thread drains the audio queue, batches chunks in sets of 3–5, and uploads them to the Spring Boot REST endpoint (`/api/meetings/{id}/chunks`) with exponential retry backoff.
- **Tauri IPC Command Loop**: Runs a lightweight, headless standard I/O (stdin/stdout) loop that consumes plain text commands from the Tauri host and publishes JSON status updates to stdout.

---

## Directory Structure

```
Audio Processor/
│
├── api_client.py         # Handles HTTP requests & SSE stream connections to Spring Boot
├── audio_capture.py      # Controls PyAudio capture streams, VAD segmenting, & FLAC encoding
├── main.py               # Orchestrator; manages command stdin thread & uploader thread
├── config.py             # Audio sample rates, VAD thresholds, API URLs, and timeout settings
├── requirements.txt      # Python dependencies for the sidecar
│
├── tests/                # Automated test suite
│   ├── test_api_client.py
│   └── test_audio_capture.py
│
├── diag_list_devices.py  # Utility: prints all host audio devices & WASAPI loopback defaults
├── diag_capture_test.py  # Utility: records 30s of system audio and saves to WAV for hardware testing
│
└── app_ui.py / dashboard_ui.py [DEPRECATED]  # Retained for reference; UI logic has migrated to Tauri
```

---

## Installation & Setup

### Prerequisites
- Python 3.11+
- Windows OS (required for WASAPI loopback capture driver support)
- Visual Studio C++ Build Tools (required to compile `webrtcvad` and `PyAudio`)

### Setup Environment
1. Create and activate a Python virtual environment:
   ```bash
   python -m venv venv
   .\venv\Scripts\activate
   ```

2. Install the required dependencies:
   ```bash
   pip install -r requirements.txt
   ```

---

## Environment Variables & Configuration

Configuration defaults are defined in [config.py] and can be customized using the following environment variables:

| Environment Variable | Default Value | Description |
|----------------------|---------------|-------------|
| `NUDGE_BACKEND_URL` | `http://localhost:8080` | Root URL of the Spring Boot Core Backend. |
| `NUDGE_JWT_PATH` | `./.nudge_jwt` | Path to the JWT file written by Tauri for authorization headers. |
| `NUDGE_LOG_LEVEL` | `INFO` | Level of console and file logging (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |

### Key Capture Constants (in `config.py`):
- `AUDIO_SAMPLE_RATE`: `16000` (optimal for speech models)
- `CAPTURE_MICROPHONE`: `True` (set `False` to record loopback system audio only)
- `VAD_AGGRESSIVENESS`: `2` (WebRTC VAD filter severity; ranges `0` to `3`)
- `VAD_MIN_SPEECH_DURATION_S`: `2.0` (ignores segments shorter than 2s)
- `VAD_MAX_CHUNK_DURATION_S`: `15.0` (forces chunk flush to keep latency low)
- `CHUNK_BATCH_SIZE`: `5` (batches of chunks sent per HTTP POST)

---

## IPC Protocol (Tauri ↔ Sidecar)

The sidecar communicates using simple, single-line commands via standard streams.

### Tauri to Sidecar (stdin)

- **`START <meeting_name>`**
  Creates a meeting session in the Spring Boot backend, activates the loopback/microphone capture streams, starts VAD analysis, and launches the upload thread.
- **`STOP`**
  Deactivates audio capture streams, flushes remaining chunks from the buffer, uploads final batches, and signals recording finalization to Spring Boot. It then spawns a background Server-Sent Events (SSE) listener to track downstream processing status.
- **`SHUTDOWN`**
  Terminates all running capture, upload, and SSE threads immediately and exits the process.

### Sidecar to Tauri (stdout)

Every event emitted is prefixed with `STATUS_EVENT:` followed by a JSON payload:

```json
STATUS_EVENT: {"event": "RecordingStarted", "timestamp": 1722091480.12, "meeting_id": "uuid-here", "title": "Daily Standup"}
```

#### Event Catalog:
- `Initialized`: Sidecar has finished booting and is ready for stdin commands.
- `RecordingStarting`: Backend API call initiated to create a meeting session.
- `RecordingStarted`: Meeting created successfully; audio streams are capturing.
- `ChunkUploaded`: A batch of audio chunks has been successfully sent to the Spring Boot server.
- `RecordingStopping`: Capture streams halted; draining queue and finalizing session.
- `RecordingStopped`: Finalization successful; SSE listener has started.
- `MeetingStatus`: Live processing updates streamed from Spring Boot (e.g., number of chunks transcribed).
- `MeetingReady`: Core backend has completed transcription, embedding, and vector database storage.
- `MeetingFailed`: Downstream transcription/processing failed.
- `Error`: System or API connection exception occurred.

---

## Testing & Diagnostics

### Running Automated Tests
The subproject comes equipped with a comprehensive unit test suite using `unittest` and mocks to verify VAD logic, resampling, API retry, and SSE stream parsing without requiring real audio hardware or backend network connections.

Run the test suite:
```bash
python -m pytest tests/
```

### Running Hardware Diagnostics
1. **Device Identification**:
   Run `diag_list_devices.py` to print all host audio output channels, input microphones, and default WASAPI loopback indexes recognized by PyAudio:
   ```bash
   python diag_list_devices.py
   ```

2. **Loopback Recording Diagnostic**:
   Run `diag_capture_test.py` to record 30 seconds of active speaker/headphone system audio and save it as a mono wave file. This helps isolate and verify that audio is successfully feeding through WASAPI drivers:
   ```bash
   python diag_capture_test.py
   ```
   Listen to the output at `_diag_audio/loopback_test.wav` to confirm system sounds are recorded cleanly.
