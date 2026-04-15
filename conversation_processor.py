"""
Nudge Audio Processor — Conversation Processor
Formats transcribed segments into conversation-style text and writes to file.
"""

import logging
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Optional

from transcription_engine import TranscribedSegment
from speaker_identifier import SpeakerIdentifier
import config

logger = logging.getLogger(__name__)


class ConversationProcessor:
    """
    Receives transcribed segments, assigns speaker labels, and writes
    the conversation to a timestamped file in real time.
    """

    def __init__(self):
        self._speaker_id = SpeakerIdentifier()
        self._file_handle = None
        self._file_path: Optional[str] = None
        self._meeting_name: Optional[str] = None
        self._start_time: Optional[datetime] = None
        self._word_count = 0
        self._segment_count = 0
        self._write_lock = threading.Lock()  # BUGFIX: Thread-safe writes since segments come from async threads
        logger.info("[ConversationProcessor.__init__] Initialized")

    # ── Public API ────────────────────────────────────────────────────────

    def start_meeting(self, meeting_name: str):
        """
        Prepare for a new meeting: create the output file, write the header,
        and reset the speaker identifier.
        """
        logger.info("[ConversationProcessor.start_meeting] Starting meeting: '%s'", meeting_name)
        self._meeting_name = meeting_name
        self._start_time = datetime.now()
        self._word_count = 0
        self._segment_count = 0
        self._speaker_id.reset()

        # Ensure output directory exists
        os.makedirs(config.TRANSCRIPTION_DIR, exist_ok=True)

        # Create file with timestamp
        ts = self._start_time.strftime("%Y-%m-%d_%H-%M")
        safe_name = meeting_name.replace(" ", "_").replace("/", "-")
        filename = f"meeting_{safe_name}_{ts}.txt"
        self._file_path = os.path.join(config.TRANSCRIPTION_DIR, filename)

        self._file_handle = open(self._file_path, "w", encoding="utf-8")

        # Write header
        header = (
            f"{'=' * 60}\n"
            f"  MEETING TRANSCRIPT\n"
            f"  App:    {meeting_name}\n"
            f"  Date:   {self._start_time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"  Source: System Audio (WASAPI Loopback)\n"
            f"{'=' * 60}\n\n"
        )
        self._file_handle.write(header)
        self._file_handle.flush()

        logger.info("[ConversationProcessor.start_meeting] Transcript file created: %s", self._file_path)

    def process_segments(self, segments: list[TranscribedSegment], chunk_start_time: float):
        """
        Process a batch of transcribed segments: identify speakers and
        append to the transcript file.
        """
        logger.info(
            "[ConversationProcessor.process_segments] Processing %d segments (chunk_offset=%.1fs, thread=%s)",
            len(segments), chunk_start_time, threading.current_thread().name,
        )

        with self._write_lock:  # BUGFIX: Thread-safe access to file handle
            if not self._file_handle:
                logger.warning("[ConversationProcessor.process_segments] No active meeting file — ignoring %d segments", len(segments))
                return

            for i, seg in enumerate(segments):
                logger.info(
                    "[ConversationProcessor.process_segments]   Segment %d/%d: text='%s' [%.1f-%.1f] lang=%s",
                    i + 1, len(segments), seg.text[:80], seg.start, seg.end, seg.language,
                )

                # Prefer cloud diarization speaker label (set by ModalClient).
                # Fall back to local SpeakerIdentifier if audio_data is available
                # (legacy local pipeline compatibility).
                if seg.speaker:
                    speaker = seg.speaker
                    logger.info(
                        "[ConversationProcessor.process_segments]   Cloud speaker label: '%s'",
                        speaker,
                    )
                else:
                    logger.info(
                        "[ConversationProcessor.process_segments]   Identifying speaker locally "
                        "(audio_data=%s)...",
                        f"{len(seg.audio_data)} samples" if seg.audio_data is not None else "None",
                    )
                    speaker_start = time.time()
                    speaker = self._speaker_id.identify(
                        seg.audio_data, getattr(self, "_previous_speaker", "Unknown")
                    )
                    logger.info(
                        "[ConversationProcessor.process_segments]   Local speaker: '%s' in %.1fs",
                        speaker, time.time() - speaker_start,
                    )
                self._previous_speaker = speaker
                
                # Calculate the wall-clock time for this segment
                if self._start_time:
                    seg_time = self._start_time + timedelta(seconds=seg.start)
                    time_str = seg_time.strftime("%H:%M:%S")
                else:
                    time_str = self._format_seconds(seg.start)

                # Format the line
                line = f"[{time_str}] {speaker} [{seg.language}]: {seg.text}\n"

                self._file_handle.write(line)
                self._file_handle.flush()  # Flush immediately so nothing is lost

                self._word_count += len(seg.text.split())
                self._segment_count += 1

                logger.info("[ConversationProcessor.process_segments]   WROTE to file: %s", line.strip())

        # ═══ [DIAG-E] Checkpoint E — Post-Diarization Summary ═══
        speakers_found = set()
        for seg in segments:
            # We already identified speakers above, re-check quickly by label
            pass
        logger.info(
            "[DIAG-E] Diarization complete: %d segments processed | total_segments=%d | total_words=%d | speakers=%d",
            len(segments), self._segment_count, self._word_count, self._speaker_id.speaker_count,
        )

        logger.info(
            "[ConversationProcessor.process_segments] Done — total so far: %d segments, %d words, %d speakers",
            self._segment_count, self._word_count, self._speaker_id.speaker_count,
        )

    def end_meeting(self):
        """Finalize the transcript file with a summary footer."""
        logger.info("[ConversationProcessor.end_meeting] Finalizing transcript (has_handle=%s)", self._file_handle is not None)

        with self._write_lock:  # BUGFIX: Thread-safe
            if not self._file_handle:
                logger.warning("[ConversationProcessor.end_meeting] No file handle — nothing to finalize")
                return

            duration = ""
            if self._start_time:
                elapsed = datetime.now() - self._start_time
                minutes = int(elapsed.total_seconds() // 60)
                seconds = int(elapsed.total_seconds() % 60)
                duration = f"{minutes}m {seconds}s"

            footer = (
                f"\n{'=' * 60}\n"
                f"  END OF TRANSCRIPT\n"
                f"  Duration:   {duration}\n"
                f"  Segments:   {self._segment_count}\n"
                f"  Words:      {self._word_count}\n"
                f"  Speakers:   {self._speaker_id.speaker_count}\n"
                f"{'=' * 60}\n"
            )
            self._file_handle.write(footer)
            self._file_handle.flush()
            self._file_handle.close()
            self._file_handle = None

        logger.info(
            "[ConversationProcessor.end_meeting] Transcript finalized: %s (%s, %d segments, %d words, %d speakers)",
            self._file_path, duration, self._segment_count, self._word_count, self._speaker_id.speaker_count,
        )

    @property
    def file_path(self) -> Optional[str]:
        return self._file_path

    # ── Helpers ───────────────────────────────────────────────────────────

    @staticmethod
    def _format_seconds(seconds: float) -> str:
        """Format seconds as HH:MM:SS."""
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        s = int(seconds % 60)
        return f"{h:02d}:{m:02d}:{s:02d}"
