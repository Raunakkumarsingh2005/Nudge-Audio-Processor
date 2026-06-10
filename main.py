"""
Nudge Audio Processor — Main Entry Point
Orchestrates meeting detection, audio capture, transcription, and the desktop UI.
"""

import logging
import os
import queue
import sys
import threading
import time

import config
import auth
from meeting_detector import MeetingDetector
from audio_capture import AudioCapture
from modal_client import ModalClient          # Cloud pipeline: Whisper large-v3 on Modal T4
from conversation_processor import ConversationProcessor
from app_ui import AppUI

# ─── Logging Setup ────────────────────────────────────────────────────────────
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
LOG_FILE = os.path.join(config.BASE_DIR, "audio_processor.log")

logging.basicConfig(
    level=logging.INFO,
    format=LOG_FORMAT,
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("main")


class NudgeAudioProcessor:
    """
    Main application controller.

    Flow:
    1. Meeting Detector watches for Zoom / Teams / Meet etc.
    2. On detection → UI asks for permission
    3. On permission → Audio Capture starts & feeds chunks to Transcription Engine
    4. Transcription Engine → Conversation Processor → writes to file
    5. On meeting end → everything stops and transcript is finalized
    """

    def __init__(self):
        logger.info("[NudgeAudioProcessor.__init__] Initializing all modules...")

        # Shared audio queue: AudioCapture → TranscriptionEngine
        self._audio_queue: queue.Queue = queue.Queue()
        logger.info("[NudgeAudioProcessor.__init__] Audio queue created (id=%s)", id(self._audio_queue))

        # Modules
        self._conversation = ConversationProcessor()
        self._transcription = ModalClient(
            chunk_queue=self._audio_queue,
            on_segments=self._conversation.process_segments,
        )
        self._audio_capture = AudioCapture(chunk_queue=self._audio_queue)
        self._meeting_detector = MeetingDetector(
            on_meeting_detected=self._handle_meeting_detected,
            on_meeting_ended=self._handle_meeting_ended,
        )
        self._ui = AppUI(
            on_permission_granted=None,  # Handled inline in _handle_meeting_detected
            on_stop_recording=self._stop_recording_manual,
            on_quit=self._shutdown,
        )

        self._is_recording = False
        self._ignored_meetings: set[str] = set()
        self._shutdown_event = threading.Event()
        logger.info("[NudgeAudioProcessor.__init__] All modules initialized")

    # ── Entry Point ───────────────────────────────────────────────────────

    def run(self):
        """Start the application."""
        logger.info("=" * 50)
        logger.info("  Nudge Audio Processor starting")
        logger.info("  Transcriptions → %s", config.TRANSCRIPTION_DIR)
        logger.info("  Pipeline: Modal cloud (Whisper large-v3, NVIDIA T4)")
        logger.info("  Endpoint: %s", config.MODAL_ENDPOINT_URL)
        logger.info("  Audio: rate=%d, chunk=%ds, silence_threshold=%.4f",
                    config.AUDIO_SAMPLE_RATE, config.AUDIO_CHUNK_DURATION, config.SILENCE_THRESHOLD)
        logger.info("=" * 50)

        # Ensure the user is authenticated with the Nudge backend.
        # On first run this opens the browser for Google login.
        # On subsequent runs it loads the saved JWT + userId from disk.
        logger.info("[NudgeAudioProcessor.run] Ensuring user is authenticated...")
        try:
            auth.ensure_logged_in()
            _, user_id = auth.get_credentials()
            logger.info("[NudgeAudioProcessor.run] Authenticated as userId=%s", user_id)
        except Exception as exc:
            logger.error(
                "[NudgeAudioProcessor.run] Authentication failed: %s — "
                "Kafka messages will not carry userId. "
                "Make sure the Spring backend is running at %s.",
                exc, config.NUDGE_BACKEND_URL,
            )

        # Ensure output directory
        os.makedirs(config.TRANSCRIPTION_DIR, exist_ok=True)
        logger.info("[NudgeAudioProcessor.run] Output directory ensured: %s", config.TRANSCRIPTION_DIR)

        # Start meeting detector in the background
        self._meeting_detector.start()
        logger.info("[NudgeAudioProcessor.run] Meeting detector started in background thread")

        # Show notification that the app is running
        threading.Timer(2.0, lambda: self._ui.show_notification(
            config.APP_NAME,
            "Watching for meetings… The app is running in the system tray.",
        )).start()

        # Run tray icon (this blocks until quit)
        logger.info("[NudgeAudioProcessor.run] Starting system tray UI (blocks main thread)...")
        try:
            self._ui.run_tray()
        except KeyboardInterrupt:
            logger.info("[NudgeAudioProcessor.run] KeyboardInterrupt received")
        finally:
            self._shutdown()

    # ── Meeting Event Handlers ────────────────────────────────────────────

    def _handle_meeting_detected(self, meeting_name: str):
        """Called (from detector thread) when a meeting app is detected."""
        if meeting_name in self._ignored_meetings:
            return

        logger.info("[NudgeAudioProcessor._handle_meeting_detected] Meeting detected: '%s' (currently_recording=%s)", meeting_name, self._is_recording)

        if self._is_recording:
            logger.info("[NudgeAudioProcessor._handle_meeting_detected] Already recording — ignoring new detection")
            return

        # Show notification
        self._ui.show_notification(
            "Meeting Detected",
            f"Found: {meeting_name}",
        )
        logger.info("[NudgeAudioProcessor._handle_meeting_detected] Asking user for permission...")

        # Ask for permission (this blocks until user responds or times out)
        choice = self._ui.ask_permission(meeting_name)
        logger.info("[NudgeAudioProcessor._handle_meeting_detected] User chose: '%s'", choice)

        if choice in ("yes", "always"):
            self._start_recording(meeting_name)
        else:
            logger.info("[NudgeAudioProcessor._handle_meeting_detected] User declined transcription for '%s'", meeting_name)
            self._ignored_meetings.add(meeting_name)
            self._ui.show_notification(
                config.APP_NAME,
                f"Skipped transcription for {meeting_name}",
            )

    def _handle_meeting_ended(self, meeting_name: str):
        """Called (from detector thread) when the meeting app closes."""
        logger.info("[NudgeAudioProcessor._handle_meeting_ended] Meeting ended event: '%s' (currently_recording=%s)", meeting_name, self._is_recording)
        if self._is_recording:
            self._stop_recording()

    # ── Recording Control ─────────────────────────────────────────────────

    def _start_recording(self, meeting_name: str):
        """Start the full capture → transcribe → save pipeline."""
        logger.info("[NudgeAudioProcessor._start_recording] Starting recording for: '%s'", meeting_name)
        self._is_recording = True
        self._ui.set_state("recording")

        # Initialize the conversation file
        logger.info("[NudgeAudioProcessor._start_recording] Initializing conversation processor...")
        self._conversation.start_meeting(meeting_name)

        # BUGFIX: Start audio capture FIRST, then load model in parallel.
        # The WASAPI loopback stream must open immediately — delaying it
        # (e.g. waiting for 25s model load) causes the stream to go stale/silent.
        # Audio chunks will safely queue while the model loads.
        def _start_pipeline():
            # Step 1: Start audio capture IMMEDIATELY
            logger.info("[NudgeAudioProcessor._start_pipeline] Starting audio capture FIRST (before model)...")
            self._audio_capture.start()
            logger.info("[NudgeAudioProcessor._start_pipeline] Audio capture started — queuing chunks while model loads")

            # Step 2: Load transcription model (this takes ~25-30s first time)
            logger.info("[NudgeAudioProcessor._start_pipeline] Loading transcription model (may take ~30s)...")
            pipeline_start = time.time()
            self._transcription.start()
            logger.info("[NudgeAudioProcessor._start_pipeline] Model loaded in %.1fs", time.time() - pipeline_start)

            # Step 3: Log how many chunks queued during model load
            queue_size = self._audio_capture.chunk_queue.qsize()
            logger.info("[NudgeAudioProcessor._start_pipeline] Full pipeline ready — %d chunks queued during model load", queue_size)
            logger.info("[NudgeAudioProcessor._start_pipeline] Recording NOW — all systems online")
            self._ui.show_notification(
                "Recording Started",
                f"Transcribing: {meeting_name}\nOutput: {self._conversation.file_path}",
            )

        self._ui.show_notification(
            "Preparing...",
            f"Loading transcription model for: {meeting_name}\nThis may take a moment on first use.",
        )
        threading.Thread(target=_start_pipeline, daemon=True, name="StartPipeline").start()

    def _stop_recording(self):
        """Stop all pipeline components and finalize the transcript."""
        logger.info("[NudgeAudioProcessor._stop_recording] Stop recording requested")

        # BUGFIX: Stop capture first (no more new audio entering the queue)
        logger.info("[NudgeAudioProcessor._stop_recording] Stopping audio capture...")
        self._audio_capture.stop()

        # Clear detector state so a new meeting can be detected later
        logger.info("[NudgeAudioProcessor._stop_recording] Clearing meeting detector state...")
        self._meeting_detector.clear_state()

        # BUGFIX: Do NOT call self._transcription.stop() here!
        # Let _finalize handle the orderly shutdown: drain queue → stop engine → close file.

        def _finalize():
            logger.info("[NudgeAudioProcessor._finalize] Starting finalization — draining audio queue...")
            logger.info("[NudgeAudioProcessor._finalize] Queue size before stop: %d", self._audio_queue.qsize())

            # BUGFIX: stop(wait=True) sends sentinel and waits for all chunks to process
            self._transcription.stop(wait=True)

            logger.info("[NudgeAudioProcessor._finalize] Transcription engine stopped — finalizing transcript...")
            # Finalize the transcript (only after all segments are written)
            # Small delay to let any in-flight SegmentCallback threads finish writing
            time.sleep(2)
            self._conversation.end_meeting()
            self._is_recording = False
            self._ui.set_state("idle")

            self._ui.show_notification(
                "Recording Complete",
                f"Transcript saved to:\n{self._conversation.file_path}",
            )
            logger.info("[NudgeAudioProcessor._finalize] Recording stopped. Transcript: %s", self._conversation.file_path)

        self._ui.show_notification(
            "Finalizing...",
            "Processing remaining audio in the background. Please wait..."
        )
        threading.Thread(target=_finalize, daemon=True, name="FinalizeMeeting").start()

    def _stop_recording_manual(self):
        """Triggered from the system tray menu to manually end a recording."""
        logger.info("[NudgeAudioProcessor._stop_recording_manual] Manual stop requested via tray menu (is_recording=%s)", self._is_recording)
        if self._is_recording:
            self._stop_recording()

    # ── Shutdown ──────────────────────────────────────────────────────────

    def _shutdown(self):
        """Gracefully shut everything down."""
        logger.info("[NudgeAudioProcessor._shutdown] Shutdown initiated (is_recording=%s)", self._is_recording)

        if self._is_recording:
            self._stop_recording()

        logger.info("[NudgeAudioProcessor._shutdown] Stopping meeting detector...")
        self._meeting_detector.stop()
        self._shutdown_event.set()

        logger.info("[NudgeAudioProcessor._shutdown] Shutdown complete")


def main():
    app = NudgeAudioProcessor()
    app.run()


if __name__ == "__main__":
    main()
