"""
Nudge Audio Processor — Modal Client
Replaces TranscriptionEngine. Sends 16 kHz mono WAV chunks to the Modal
cloud endpoint (Whisper large-v3 on NVIDIA T4 GPU) and dispatches the
resulting TranscribedSegment objects to the same on_segments callback used
by ConversationProcessor.

Drop-in replacement: same constructor signature and start()/stop() API
as TranscriptionEngine.
"""

import io
import logging
import queue
import threading
import time
import uuid
import wave
from typing import Callable, Optional

import numpy as np
import requests

import auth
import config
from transcription_engine import TranscribedSegment  # Reuse dataclass

logger = logging.getLogger(__name__)


class ModalClient:
    """
    Consumes audio chunks from a queue, serialises them as WAV bytes, POSTs
    to the Modal transcription endpoint, and forwards TranscribedSegment
    objects to on_segments callback.

    Same public API as TranscriptionEngine so main.py needs only a 1-line
    import swap.
    """

    def __init__(
        self,
        chunk_queue: queue.Queue,
        on_segments: Optional[Callable[[list[TranscribedSegment], float], None]] = None,
    ):
        """
        Args:
            chunk_queue:  Queue of np.float32 audio arrays (16 kHz mono).
            on_segments:  Callback receiving (list of segments, chunk_start_time).
        """
        self._chunk_queue = chunk_queue
        self._on_segments = on_segments
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._chunk_index = 0
        self._session_id: Optional[str] = None
        self._recording_start_time: Optional[float] = None
        self._user_id: Optional[str] = None   # Loaded from credentials at start()
        logger.info(
            "[ModalClient.__init__] Initialized (endpoint=%s)",
            config.MODAL_ENDPOINT_URL or "NOT CONFIGURED",
        )

    # ── Public API (mirrors TranscriptionEngine) ──────────────────────────

    def start(self):
        """Generate a session ID and start the sender worker thread."""
        if self._running:
            logger.warning("[ModalClient.start] Already running — ignoring")
            return

        # Load userId from persisted credentials (set by auth.ensure_logged_in())
        _, self._user_id = auth.get_credentials()
        if not self._user_id:
            logger.warning(
                "[ModalClient.start] No userId in credentials — "
                "Kafka messages will be sent without userId. "
                "Call auth.ensure_logged_in() before starting."
            )

        self._session_id = str(uuid.uuid4())
        self._running = True
        self._chunk_index = 0
        self._recording_start_time = time.time()
        self._thread = threading.Thread(
            target=self._worker, daemon=True, name="ModalClient"
        )
        self._thread.start()
        logger.info(
            "[ModalClient.start] Sender thread started (session_id=%s, user_id=%s, endpoint=%s)",
            self._session_id,
            self._user_id,
            config.MODAL_ENDPOINT_URL,
        )

    def stop(self, wait: bool = True):
        """Signal the worker to stop and optionally wait for it."""
        logger.info(
            "[ModalClient.stop] Stop requested (running=%s, wait=%s)", self._running, wait
        )
        self._running = False
        self._chunk_queue.put(None)  # Sentinel to unblock queue.get()
        if wait and self._thread:
            logger.info("[ModalClient.stop] Waiting for worker to finish processing remaining chunks in the background...")
            self._thread.join()
            self._thread = None
        logger.info("[ModalClient.stop] Stopped (total_chunks_sent=%d)", self._chunk_index)

    # ── Internals ─────────────────────────────────────────────────────────

    def _worker(self):
        """Background thread: drain queue → WAV → POST → dispatch callback."""
        logger.info("[ModalClient._worker] Worker started")

        total_sent = 0
        total_skipped = 0
        total_segments = 0

        while True:
            queue_size = self._chunk_queue.qsize()
            try:
                chunk: Optional[np.ndarray] = self._chunk_queue.get(timeout=1.0)
            except queue.Empty:
                if not self._running:
                    logger.info("[ModalClient._worker] Queue empty and not running — exiting")
                    break
                continue

            if chunk is None:
                # Sentinel received — this was the last chunk.
                # If we already sent at least one non-silent chunk, the last
                # sent chunk already carries its normal is_final=False.
                # We need to send a termination signal so the backend flips
                # the meeting to PROCESSING.  We do this by setting a flag
                # that the NEXT send or a special empty-but-final message uses.
                # Simplest correct approach: send is_final=True on the sentinel.
                logger.info("[ModalClient._worker] Received sentinel — sending isFinal signal and exiting")
                self._send_is_final_signal()
                break

            chunk_start_time = self._chunk_index * config.AUDIO_CHUNK_DURATION
            self._chunk_index += 1
            chunk_id = self._chunk_index

            logger.info(
                "[ModalClient._worker] Processing chunk #%d (samples=%d, offset=%.1fs, queue_remaining=%d)",
                chunk_id, len(chunk), chunk_start_time, queue_size,
            )

            # ─ Local silence gate (save bandwidth) ─────────────────────────
            rms = float(np.sqrt(np.mean(chunk ** 2)))
            if rms < config.SILENCE_THRESHOLD:
                total_skipped += 1
                logger.info(
                    "[ModalClient._worker] Chunk #%d silent (rms=%.6f < %.4f) — skipping",
                    chunk_id, rms, config.SILENCE_THRESHOLD,
                )
                continue

            try:
                wav_bytes = self._numpy_to_wav(chunk, config.AUDIO_SAMPLE_RATE)
                logger.info(
                    "[ModalClient._worker] Chunk #%d serialised to %d WAV bytes",
                    chunk_id, len(wav_bytes),
                )

                response = self._send_to_modal(wav_bytes, chunk_id)
                if response is None:
                    continue

                raw_segments = response.get("segments", [])
                logger.info(
                    "[ModalClient._worker] Chunk #%d → %d segments "
                    "(processing_time=%dms, detected_lang=%s)",
                    chunk_id,
                    len(raw_segments),
                    response.get("processing_time_ms", 0),
                    response.get("detected_language", "?"),
                )

                if raw_segments:
                    segments = self._parse_segments(raw_segments)
                    total_sent += 1
                    total_segments += len(segments)

                    if self._on_segments:
                        seg_copy = list(segments)
                        offset_copy = chunk_start_time
                        callback = self._on_segments
                        threading.Thread(
                            target=callback,
                            args=(seg_copy, offset_copy),
                            daemon=True,
                            name="SegmentCallback",
                        ).start()
                        logger.info(
                            "[ModalClient._worker] Dispatched %d segments to callback "
                            "(chunk #%d, offset=%.1fs)",
                            len(segments), chunk_id, chunk_start_time,
                        )

            except Exception:
                logger.exception(
                    "[ModalClient._worker] Unhandled error processing chunk #%d", chunk_id
                )

        logger.info(
            "[ModalClient._worker] Worker finished — "
            "total_chunks=%d, sent=%d, skipped_silent=%d, total_segments=%d",
            self._chunk_index, total_sent, total_skipped, total_segments,
        )

    def _send_to_modal(self, wav_bytes: bytes, chunk_id: int) -> Optional[dict]:
        """POST WAV bytes to Modal endpoint, return parsed JSON or None on error."""
        return self._post_to_modal(
            wav_bytes=wav_bytes,
            chunk_id=chunk_id,
            is_final=False,
        )

    def _send_is_final_signal(self) -> None:
        """
        Send a minimal POST to Modal signalling the end of the recording session.
        This carries is_final=True so the backend flips the meeting to PROCESSING.
        We send a tiny silent WAV (100ms of silence) to satisfy the audio field
        requirement of the endpoint.
        """
        import numpy as np
        silence = np.zeros(int(config.AUDIO_SAMPLE_RATE * 0.1), dtype=np.float32)
        wav_bytes = self._numpy_to_wav(silence, config.AUDIO_SAMPLE_RATE)
        logger.info(
            "[ModalClient._send_is_final_signal] Sending isFinal=true for session %s",
            self._session_id,
        )
        self._post_to_modal(wav_bytes=wav_bytes, chunk_id=self._chunk_index + 1, is_final=True)

    def _post_to_modal(self, wav_bytes: bytes, chunk_id: int, is_final: bool = False) -> Optional[dict]:
        """POST WAV bytes to Modal endpoint, return parsed JSON or None on error."""
        headers = {}
        if config.MODAL_AUTH_TOKEN:
            headers["Authorization"] = f"Bearer {config.MODAL_AUTH_TOKEN}"

        try:
            send_start = time.time()
            resp = requests.post(
                config.MODAL_ENDPOINT_URL,
                files={"audio": ("audio_chunk.wav", wav_bytes, "audio/wav")},
                data={
                    "chunk_id":  str(chunk_id),
                    "session_id": self._session_id,
                    "user_id":   self._user_id or "",
                    "is_final":  "true" if is_final else "false",
                },
                headers=headers,
                timeout=config.MODAL_REQUEST_TIMEOUT,
            )
            elapsed = time.time() - send_start
            resp.raise_for_status()
            result = resp.json()
            logger.info(
                "[ModalClient._post_to_modal] Chunk #%d HTTP %.0fms → %d segs (is_final=%s)",
                chunk_id, elapsed * 1000, len(result.get("segments", [])), is_final,
            )
            return result

        except requests.exceptions.Timeout:
            logger.error(
                "[ModalClient._post_to_modal] Timeout for chunk #%d (limit=%ds)",
                chunk_id, config.MODAL_REQUEST_TIMEOUT,
            )
        except requests.exceptions.HTTPError as e:
            logger.error(
                "[ModalClient._post_to_modal] HTTP %s for chunk #%d: %s",
                e.response.status_code if e.response else "?", chunk_id, e,
            )
        except requests.exceptions.RequestException as e:
            logger.error(
                "[ModalClient._post_to_modal] Network error for chunk #%d: %s", chunk_id, e
            )
        return None

    # ── Static Helpers ────────────────────────────────────────────────────

    @staticmethod
    def _numpy_to_wav(audio: np.ndarray, sample_rate: int) -> bytes:
        """Convert float32 numpy array → 16-bit PCM WAV bytes in memory."""
        int16_audio = (audio * 32767).clip(-32768, 32767).astype(np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)       # 16-bit = 2 bytes/sample
            wf.setframerate(sample_rate)
            wf.writeframes(int16_audio.tobytes())
        return buf.getvalue()

    @staticmethod
    def _parse_segments(raw_segments: list[dict]) -> list[TranscribedSegment]:
        """
        Convert Modal JSON segment dicts to TranscribedSegment objects.

        Expected dict schema (from Modal endpoint):
        {
            "speaker":           "SPEAKER_00",
            "text":              "Hello everyone",
            "start":             1.2,
            "end":               3.5,
            "language_detected": "hi",
        }
        """
        segments: list[TranscribedSegment] = []
        for seg in raw_segments:
            text = seg.get("text", "").strip()
            if not text:
                continue
            segments.append(
                TranscribedSegment(
                    text=text,
                    start=float(seg.get("start", 0.0)),
                    end=float(seg.get("end", 0.0)),
                    language=seg.get("language_detected", "unknown"),
                    # speaker label is passed through audio_data field repurposed
                    # — ConversationProcessor checks seg.speaker if present.
                    audio_data=None,            # Audio stays in the cloud
                    speaker=seg.get("speaker"), # NEW field added to TranscribedSegment
                )
            )
        return segments
