"""
Nudge Audio Processor — Configuration
All tunable settings for the application.
"""

import os
import pathlib

# ─── Paths ────────────────────────────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TRANSCRIPTION_DIR = os.path.join(BASE_DIR, "Transcriptions")

# ─── Modal Cloud Transcription ────────────────────────────────────────────────
# Set MODAL_ENDPOINT_URL to the URL shown after running: modal deploy modal_app/modal_transcriber.py
MODAL_ENDPOINT_URL = "https://kumarsinghraunak27--nudge-transcriber-transcriber-transc-2a0181.modal.run"  # <── fill in after deploy
MODAL_AUTH_TOKEN = ""  # Set to your Modal token if you enable endpoint auth
MODAL_REQUEST_TIMEOUT = 300  # Seconds; Whisper large-v3 requires time to download during cold starts

# ─── Legacy: Local Whisper (kept for reference — not used with Modal pipeline) ─
WHISPER_MODEL = "small"           # Unused when MODAL_ENDPOINT_URL is set
WHISPER_COMPUTE_TYPE = "int8"      # Unused when MODAL_ENDPOINT_URL is set
WHISPER_DEVICE = "cpu"             # Unused when MODAL_ENDPOINT_URL is set
WHISPER_BEAM_SIZE = 5              # Unused when MODAL_ENDPOINT_URL is set
WHISPER_VAD_FILTER = True          # Unused when MODAL_ENDPOINT_URL is set
WHISPER_VAD_THRESHOLD = 0.15       # Unused when MODAL_ENDPOINT_URL is set

HALLUCINATION_PATTERNS = ["You", "Thank you", "Thanks", "Bye", ".", "..."]
MIN_SEGMENT_WORDS = 2              # Minimum words required for short segments

# ─── Audio Capture ────────────────────────────────────────────────────────────
AUDIO_SAMPLE_RATE = 16000          # 16 kHz mono — optimal for Whisper
AUDIO_CHANNELS = 1                 # Mono
AUDIO_CHUNK_DURATION = 15          # Seconds per transcription chunk
SILENCE_THRESHOLD = 0.01           # Below this RMS, chunk is skipped
SILENCE_SKIP_DURATION = 2.0        # Skip chunks with less than this many seconds of voice
AUDIO_DEVICE_INDEX = None          # Developer override: set to device index to skip auto-detection

CAPTURE_MICROPHONE = True          # Try to capture user's mic as well as system loopback
MIC_VOLUME_SCALE = 0.8             # Scale mic volume so it doesn't dominate

# ─── Speaker Identification ──────────────────────────────────────────────────
SPEAKER_SIMILARITY_THRESHOLD = 0.65  # Lowered from 0.75 for better speaker clustering
SPEAKER_MIN_SEGMENT_DURATION = 1.5   # Increased from 0.5s to get better embeddings

# ─── Meeting Detection ───────────────────────────────────────────────────────
MEETING_SCAN_INTERVAL = 5          # Seconds between process scans

# Process names that indicate a meeting app is running
MEETING_PROCESSES = {
    "Zoom":       ["Zoom.exe"],
    "Teams":      ["Teams.exe", "Msteams.exe", "ms-teams_modulehost.exe"],
    "Webex":      ["CiscoCollabHost.exe", "webexmta.exe"],
    "Slack":      ["slack.exe"],
}

# Browser processes to scan window titles for web-based meetings
BROWSER_PROCESSES = ["chrome.exe", "msedge.exe", "firefox.exe", "brave.exe"]

# Window-title keywords that indicate a web-based meeting
BROWSER_MEETING_KEYWORDS = [
    "Meet -",               # Google Meet
    "meet.google.com",      # Google Meet URL in title
    "Zoom",                 # Zoom in browser ('Zoom' catches 'Launch Meeting - Zoom', etc.)
    "Microsoft Teams",      # Teams web
]

# ─── "Always Allow" Persistence ──────────────────────────────────────────────
ALWAYS_ALLOW_FILE = os.path.join(BASE_DIR, ".always_allow.json")

# ─── Nudge Backend Integration ───────────────────────────────────────────────
# URL of the running Spring Boot backend (no trailing slash)
NUDGE_BACKEND_URL = "http://localhost:8080"

# Port that the desktop app's OAuth2 callback listener binds to.
# Must match the redirect URI registered in the Spring backend:
#   http://localhost:9876/callback
NUDGE_CALLBACK_PORT = 9876

# Where the JWT + userId are persisted between app restarts
NUDGE_CREDENTIALS_PATH: pathlib.Path = (
    pathlib.Path.home() / ".nudge" / "credentials.json"
)

# ─── UI ───────────────────────────────────────────────────────────────────────
APP_NAME = "Nudge Audio Processor"
