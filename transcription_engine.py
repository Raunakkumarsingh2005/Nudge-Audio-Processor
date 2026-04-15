"""
Nudge Audio Processor — Transcription Engine
Uses faster-whisper to transcribe audio chunks with multilingual support.
"""

import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

import config

logger = logging.getLogger(__name__)


@dataclass
class TranscribedSegment:
    """A single transcribed speech segment."""
    text: str
    start: float          # Offset in seconds within the chunk
    end: float
    language: str         # Detected ISO language code
    audio_data: Optional[np.ndarray] = field(default=None, repr=False)  # Raw audio (local pipeline only)
    speaker: Optional[str] = field(default=None)  # Speaker label from cloud diarization (e.g. 'SPEAKER_00')


class TranscriptionEngine:
    """
    Consumes audio chunks from a queue, transcribes them with faster-whisper,
    and forwards TranscribedSegment objects to a callback.
    """

    def __init__(
        self,
        chunk_queue: queue.Queue,
        on_segments: Optional[Callable[[list[TranscribedSegment], float], None]] = None,
    ):
        """
        Args:
            chunk_queue: Queue of np.float32 audio arrays (16 kHz mono).
            on_segments: Callback receiving (list of segments, chunk_start_time).
        """
        self._chunk_queue = chunk_queue
        self._on_segments = on_segments
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._model = None
        self._chunk_index = 0  # Tracks how many chunks we've processed (for timing)
        self._recording_start_time: Optional[float] = None
        logger.info("[TranscriptionEngine.__init__] Initialized (model=%s, device=%s, compute=%s)",
                    config.WHISPER_MODEL, config.WHISPER_DEVICE, config.WHISPER_COMPUTE_TYPE)

    # ── Public API ────────────────────────────────────────────────────────

    def start(self):
        """Load the model and start the transcription worker thread."""
        if self._running:
            logger.warning("[TranscriptionEngine.start] Already running — ignoring")
            return
        
        self._running = True
        self._recording_start_time = time.time()
        self._chunk_index = 0
        self._thread = threading.Thread(target=self._worker, daemon=True, name="TranscriptionEngine")
        self._thread.start()
        logger.info("[TranscriptionEngine.start] Transcription engine started (worker running, model loading in background)")

    def stop(self, wait=True):
        """Signal the worker to stop and wait for it to finish."""
        logger.info("[TranscriptionEngine.stop] Stop requested (wait=%s, running=%s, queue_size=%d)",
                    wait, self._running, self._chunk_queue.qsize())
        self._running = False
        # Push a sentinel so the worker unblocks from queue.get()
        self._chunk_queue.put(None)
        if wait and self._thread:
            logger.info("[TranscriptionEngine.stop] Waiting for worker thread to finish...")
            self._thread.join()
            self._thread = None
            logger.info("[TranscriptionEngine.stop] Worker thread joined")
        logger.info("[TranscriptionEngine.stop] Transcription engine stop signaled (chunks_processed=%d)", self._chunk_index)

    # ── Internals ─────────────────────────────────────────────────────────

    def _load_model(self):
        """Lazy-load the faster-whisper model."""
        if self._model is not None:
            logger.info("[TranscriptionEngine._load_model] Model already loaded — skipping")
            return

        logger.info(
            "[TranscriptionEngine._load_model] Loading faster-whisper model '%s' (compute_type=%s, device=%s)…",
            config.WHISPER_MODEL,
            config.WHISPER_COMPUTE_TYPE,
            config.WHISPER_DEVICE,
        )
        load_start = time.time()
        from faster_whisper import WhisperModel

        self._model = WhisperModel(
            config.WHISPER_MODEL,
            device=config.WHISPER_DEVICE,
            compute_type=config.WHISPER_COMPUTE_TYPE,
        )
        load_duration = time.time() - load_start
        logger.info("[TranscriptionEngine._load_model] Model loaded successfully in %.1fs", load_duration)

    def _worker(self):
        """Background worker that drains the chunk queue and transcribes."""
        logger.info("[TranscriptionEngine._worker] Worker thread started")
        try:
            self._load_model()
        except Exception:
            logger.exception("[TranscriptionEngine._worker] Failed to load Whisper model — worker exiting")
            return

        total_skipped = 0
        total_transcribed = 0
        total_segments = 0

        while True:
            queue_size = self._chunk_queue.qsize()
            try:
                chunk: Optional[np.ndarray] = self._chunk_queue.get(timeout=1.0)
            except queue.Empty:
                if not self._running:
                    logger.info("[TranscriptionEngine._worker] Queue empty and not running — exiting")
                    break
                continue

            if chunk is None:
                logger.info("[TranscriptionEngine._worker] Received sentinel — exiting")
                break

            chunk_start_time = self._chunk_index * config.AUDIO_CHUNK_DURATION
            self._chunk_index += 1

            logger.info(
                "[TranscriptionEngine._worker] Processing chunk #%d (samples=%d, duration=%.1fs, queue_remaining=%d)",
                self._chunk_index, len(chunk), len(chunk) / config.AUDIO_SAMPLE_RATE, queue_size,
            )

            # ═══ [DIAG-B] Checkpoint B — Buffer / Queue Consumer ═══
            buf_peak = float(np.abs(chunk).max())
            buf_rms = float(np.sqrt(np.mean(chunk ** 2)))
            buf_mean_abs = float(np.mean(np.abs(chunk)))
            logger.info(
                "[DIAG-B] Processing buffer #%d: samples=%d | duration=%.2fs | "
                "peak=%.8f | rms=%.8f | mean_abs=%.8f | silent=%s",
                self._chunk_index, len(chunk), len(chunk) / config.AUDIO_SAMPLE_RATE,
                buf_peak, buf_rms, buf_mean_abs,
                "YES" if buf_mean_abs < 0.001 else "NO",
            )

            try:
                transcribe_start = time.time()
                segments = self._transcribe_chunk(chunk, chunk_start_time)
                transcribe_duration = time.time() - transcribe_start

                if segments:
                    total_transcribed += 1
                    total_segments += len(segments)
                    logger.info(
                        "[TranscriptionEngine._worker] Chunk #%d produced %d segments in %.1fs",
                        self._chunk_index, len(segments), transcribe_duration,
                    )
                    if self._on_segments:
                        # BUGFIX: Call on_segments in a separate thread so it doesn't
                        # block the transcription worker (speaker identification is slow)
                        seg_copy = list(segments)
                        offset_copy = chunk_start_time
                        callback = self._on_segments
                        threading.Thread(
                            target=callback,
                            args=(seg_copy, offset_copy),
                            daemon=True,
                            name="SegmentCallback",
                        ).start()
                        logger.info("[TranscriptionEngine._worker] Dispatched %d segments to callback thread", len(segments))
                else:
                    total_skipped += 1
                    logger.info(
                        "[TranscriptionEngine._worker] Chunk #%d produced 0 segments in %.1fs",
                        self._chunk_index, transcribe_duration,
                    )

            except Exception:
                logger.exception("[TranscriptionEngine._worker] Error transcribing chunk #%d", self._chunk_index)

        logger.info(
            "[TranscriptionEngine._worker] Worker finished — total chunks=%d, with_segments=%d, skipped=%d, total_segments=%d",
            self._chunk_index, total_transcribed, total_skipped, total_segments,
        )

    def _transcribe_chunk(
        self, audio: np.ndarray, chunk_offset: float
    ) -> list[TranscribedSegment]:
        """Run Whisper on a single audio chunk."""

        # Measure audio energy
        peak = float(np.abs(audio).max())
        rms = float(np.sqrt(np.mean(audio ** 2)))
        logger.info(
            "[TranscriptionEngine._transcribe_chunk] Audio levels — peak=%.8f, rms=%.8f, samples=%d, offset=%.1fs",
            peak, rms, len(audio), chunk_offset,
        )

        # BUGFIX: Skip chunks that are pure silence — don't waste 5-10s on CPU
        # Use RMS threshold instead of peak — RMS reflects actual audio energy
        if rms < config.SILENCE_THRESHOLD:
            logger.info(
                "[TranscriptionEngine._transcribe_chunk] SKIPPING — audio RMS below silence threshold (rms=%.8f < %.4f)",
                rms, config.SILENCE_THRESHOLD,
            )
            return []

        # ═══ [DIAG-C] Checkpoint C — Pre-Whisper Audio Stats ═══
        logger.info(
            "[DIAG-C] Sending to Whisper: shape=%s | dtype=%s | min=%.4f | max=%.4f | mean_abs=%.6f | rms=%.6f",
            audio.shape, audio.dtype, float(audio.min()), float(audio.max()),
            float(np.mean(np.abs(audio))), rms,
        )

        # First try with VAD enabled
        logger.info("[TranscriptionEngine._transcribe_chunk] Attempting transcription WITH VAD (threshold=%.2f)...", config.WHISPER_VAD_THRESHOLD)
        segments_out = self._run_whisper(audio, chunk_offset, use_vad=config.WHISPER_VAD_FILTER)

        # If VAD removed all speech, retry WITHOUT VAD as fallback
        # Only if the audio actually has meaningful content
        if not segments_out and config.WHISPER_VAD_FILTER and rms > config.SILENCE_THRESHOLD * 2:
            logger.info("[TranscriptionEngine._transcribe_chunk] VAD returned 0 segments — retrying WITHOUT VAD (rms=%.6f)", rms)
            segments_out = self._run_whisper(audio, chunk_offset, use_vad=False)

        logger.info("[TranscriptionEngine._transcribe_chunk] Final result: %d segments", len(segments_out))
        return segments_out

    def _run_whisper(
        self, audio: np.ndarray, chunk_offset: float, use_vad: bool
    ) -> list[TranscribedSegment]:
        """Run Whisper on a single audio chunk with or without VAD."""
        segments_out: list[TranscribedSegment] = []

        # faster-whisper expects float32 numpy array
        transcribe_kwargs = dict(
            beam_size=config.WHISPER_BEAM_SIZE,
            vad_filter=use_vad,
            language=None,   # Auto-detect → handles multilingual
        )

        if use_vad:
            # BUGFIX: Lowered threshold from 0.3→0.15 and increased padding
            transcribe_kwargs["vad_parameters"] = dict(
                threshold=config.WHISPER_VAD_THRESHOLD,
                min_silence_duration_ms=500,
                speech_pad_ms=500,
            )

        logger.info("[TranscriptionEngine._run_whisper] Calling model.transcribe(vad=%s, beam_size=%d)...", use_vad, config.WHISPER_BEAM_SIZE)
        whisper_start = time.time()
        whisper_segments, info = self._model.transcribe(audio, **transcribe_kwargs)

        detected_lang = info.language if info else "unknown"
        lang_prob = info.language_probability if info else 0
        whisper_duration = time.time() - whisper_start

        seg_count = 0
        seg_texts = []
        for seg in whisper_segments:
            # Extraction and hallucination filtering
            text = seg.text.strip()
            word_count = len(text.split())
            seg_count += 1
            
            logger.info(
                "[TranscriptionEngine._run_whisper]   Raw segment #%d: [%.2f-%.2f] text='%s'",
                seg_count, seg.start, seg.end, text[:100],
            )
            if not text:
                logger.info("[TranscriptionEngine._run_whisper]   Segment #%d empty — skipping", seg_count)
                continue

            # BUGFIX: Hallucination filter for short common fake words
            if word_count <= config.MIN_SEGMENT_WORDS and (seg.end - seg.start) < 2.0:
                if any(p.lower() == text.lower() for p in config.HALLUCINATION_PATTERNS) or lang_prob < 0.4:
                    logger.info("[TranscriptionEngine._run_whisper]   Segment #%d FILTERED as hallucination", seg_count)
                    continue

            seg_texts.append(text)

            # Extract the audio slice for this segment (for speaker embedding)
            start_sample = int(seg.start * config.AUDIO_SAMPLE_RATE)
            end_sample = int(seg.end * config.AUDIO_SAMPLE_RATE)
            segment_audio = audio[start_sample:end_sample] if end_sample <= len(audio) else None

            segments_out.append(
                TranscribedSegment(
                    text=text,
                    start=chunk_offset + seg.start,
                    end=chunk_offset + seg.end,
                    language=detected_lang,
                    audio_data=segment_audio,
                )
            )

        # ═══ [DIAG-D] Checkpoint D — Whisper Raw Output ═══
        combined_text = ' '.join(seg_texts)[:200] if seg_texts else '(none)'
        logger.info(
            "[DIAG-D] Whisper result: raw_segments=%d | kept=%d | lang=%s (prob=%.2f) | "
            "vad=%s | time=%.1fs | text='%s'",
            seg_count, len(segments_out), detected_lang, lang_prob,
            use_vad, whisper_duration, combined_text,
        )

        return segments_out
