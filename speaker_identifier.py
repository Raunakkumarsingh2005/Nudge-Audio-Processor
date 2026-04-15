"""
Nudge Audio Processor — Speaker Identifier
Uses resemblyzer to compute speaker embeddings and assign speaker labels.
"""

import logging
import time
from typing import Optional

import numpy as np

import config

logger = logging.getLogger(__name__)


class SpeakerIdentifier:
    """
    Identifies speakers from audio segments using voice embeddings.
    Assigns labels like 'Speaker 1', 'Speaker 2', etc. by comparing
    embeddings with cosine similarity.
    """

    def __init__(self):
        self._encoder = None
        self._speaker_embeddings: list[np.ndarray] = []  # One centroid per known speaker
        self._speaker_count = 0
        logger.info("[SpeakerIdentifier.__init__] Initialized")

    # ── Public API ────────────────────────────────────────────────────────

    def identify(self, audio_segment: Optional[np.ndarray], previous_speaker: str = "Unknown") -> str:
        """
        Given raw audio (float32, 16 kHz mono), return a speaker label.
        If the audio is too short or None, returns the previous_speaker.
        """
        min_samples = int(config.SPEAKER_MIN_SEGMENT_DURATION * config.AUDIO_SAMPLE_RATE)
        if audio_segment is None:
            logger.info("[SpeakerIdentifier.identify] audio_segment is None — returning previous: '%s'", previous_speaker)
            return previous_speaker

        if len(audio_segment) < min_samples:
            logger.info("[SpeakerIdentifier.identify] audio too short (%d < %d samples) — returning previous: '%s'", len(audio_segment), min_samples, previous_speaker)
            return previous_speaker

        logger.info("[SpeakerIdentifier.identify] Processing %d samples (%.2fs)...", len(audio_segment), len(audio_segment) / config.AUDIO_SAMPLE_RATE)

        try:
            self._ensure_encoder()
            embed_start = time.time()
            embedding = self._compute_embedding(audio_segment)
            if embedding is None:
                logger.info("[SpeakerIdentifier.identify] Embedding is None (audio too short after preprocessing) — returning previous: '%s'", previous_speaker)
                return previous_speaker
            logger.info("[SpeakerIdentifier.identify] Embedding computed in %.1fs", time.time() - embed_start)
            speaker = self._match_or_create_speaker(embedding)
            logger.info("[SpeakerIdentifier.identify] Result: '%s'", speaker)
            return speaker
        except Exception:
            logger.exception("[SpeakerIdentifier.identify] Error identifying speaker")
            return previous_speaker

    def reset(self):
        """Clear all speaker history (call at start of each meeting)."""
        self._speaker_embeddings.clear()
        self._speaker_count = 0
        logger.info("[SpeakerIdentifier.reset] Speaker identifier reset (cleared all embeddings)")

    @property
    def speaker_count(self) -> int:
        return self._speaker_count

    # ── Internals ─────────────────────────────────────────────────────────

    def _ensure_encoder(self):
        """Lazy-load the resemblyzer encoder."""
        if self._encoder is not None:
            return

        logger.info("[SpeakerIdentifier._ensure_encoder] Loading resemblyzer voice encoder...")
        load_start = time.time()
        from resemblyzer import VoiceEncoder
        self._encoder = VoiceEncoder(device="cpu")
        logger.info("[SpeakerIdentifier._ensure_encoder] Voice encoder loaded in %.1fs", time.time() - load_start)

    def _compute_embedding(self, audio: np.ndarray) -> Optional[np.ndarray]:
        """Compute a speaker embedding from raw audio."""
        from resemblyzer import preprocess_wav

        # resemblyzer expects float64 or float32 at 16kHz
        processed = preprocess_wav(audio, source_sr=config.AUDIO_SAMPLE_RATE)
        logger.info("[SpeakerIdentifier._compute_embedding] Preprocessed: %d → %d samples", len(audio), len(processed))
        if len(processed) < 1600:  # Too short for meaningful embedding
            logger.info("[SpeakerIdentifier._compute_embedding] Too short after preprocessing (%d < 1600)", len(processed))
            return None

        embedding = self._encoder.embed_utterance(processed)
        logger.info("[SpeakerIdentifier._compute_embedding] Embedding shape: %s", embedding.shape)
        return embedding

    def _match_or_create_speaker(self, embedding: np.ndarray) -> str:
        """
        Compare the embedding against known speakers.
        If similar enough, return the existing label; otherwise create a new one.
        """
        best_similarity = -1.0
        best_idx = -1

        for idx, known in enumerate(self._speaker_embeddings):
            sim = self._cosine_similarity(embedding, known)
            logger.info("[SpeakerIdentifier._match_or_create_speaker]   vs Speaker %d: similarity=%.3f", idx + 1, sim)
            if sim > best_similarity:
                best_similarity = sim
                best_idx = idx

        logger.info(
            "[SpeakerIdentifier._match_or_create_speaker] Best match: Speaker %d (similarity=%.3f, threshold=%.2f)",
            best_idx + 1 if best_idx >= 0 else 0, best_similarity, config.SPEAKER_SIMILARITY_THRESHOLD,
        )

        if best_similarity >= config.SPEAKER_SIMILARITY_THRESHOLD and best_idx >= 0:
            # Update the centroid with a running average for better accuracy
            self._speaker_embeddings[best_idx] = (
                0.8 * self._speaker_embeddings[best_idx] + 0.2 * embedding
            )
            speaker_label = f"Speaker {best_idx + 1}"
            logger.info("[SpeakerIdentifier._match_or_create_speaker] MATCHED existing: '%s'", speaker_label)
            return speaker_label

        # New speaker
        self._speaker_embeddings.append(embedding)
        self._speaker_count += 1
        speaker_label = f"Speaker {self._speaker_count}"
        logger.info("[SpeakerIdentifier._match_or_create_speaker] NEW speaker: '%s' (total=%d)", speaker_label, self._speaker_count)
        return speaker_label

    @staticmethod
    def _cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
        """Compute cosine similarity between two vectors."""
        norm_a = np.linalg.norm(a)
        norm_b = np.linalg.norm(b)
        if norm_a == 0 or norm_b == 0:
            return 0.0
        return float(np.dot(a, b) / (norm_a * norm_b))
