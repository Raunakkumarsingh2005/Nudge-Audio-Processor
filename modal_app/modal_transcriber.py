"""
Nudge Audio Processor — Modal Cloud Transcriber
================================================
Deploy with:  modal deploy modal_app/modal_transcriber.py
Test locally: modal run   modal_app/modal_transcriber.py

This Modal app exposes a single HTTPS web endpoint that:
  1. Receives a WAV audio chunk (16 kHz mono, ~15s) via multipart POST
  2. Runs OpenAI Whisper large-v3 on an NVIDIA T4 GPU
     — always translates output to English (task="translate")
  3. Runs pyannote.audio speaker diarization on the same chunk
  4. Aligns Whisper text segments with speaker turns
  5. Publishes each segment to a Kafka topic for the Java backend
  6. Returns JSON with all segments to the local caller

Environment / Secrets (set via `modal secret create`):
  ─ Secret name: "kafka-credentials"
      KAFKA_BOOTSTRAP_SERVERS  e.g. pkc-xxxxx.us-east-1.aws.confluent.cloud:9092
      KAFKA_TOPIC              e.g. meeting-transcripts
      KAFKA_SASL_USERNAME      API key   (leave blank if unauthenticated)
      KAFKA_SASL_PASSWORD      API secret (leave blank if unauthenticated)

  ─ Secret name: "huggingface-token"
      HF_TOKEN                 Your HuggingFace access token
                               (needed for pyannote/speaker-diarization-3.1)
"""

import io
import json
import os
import time
import wave
from dataclasses import dataclass
from typing import Optional

import modal
from fastapi import Request
from fastapi.responses import JSONResponse

# ── Modal App Definition ──────────────────────────────────────────────────────

app = modal.App("nudge-transcriber")

def download_models():
    """
    Downloads ML models during Modal image build so they are baked
    into the Docker container. This eliminates the 2-4 minute cold start
    download over the network!
    """
    import os
    from faster_whisper import WhisperModel
    # Download Whisper Model (CPU is fine for downloading the weights)
    print("[Build] Downloading Whisper large-v3 weights...")
    WhisperModel("large-v3", device="cpu", compute_type="int8")
    
    # Download pyannote
    import huggingface_hub
    _orig_download = huggingface_hub.hf_hub_download
    def _patched_download(*args, **kwargs):
        if "use_auth_token" in kwargs:
            kwargs["token"] = kwargs.pop("use_auth_token")
        return _orig_download(*args, **kwargs)
    huggingface_hub.hf_hub_download = _patched_download

    from pyannote.audio import Pipeline
    hf_token = os.environ.get("HF_TOKEN", "")
    if hf_token:
        print("[Build] Downloading pyannote speaker-diarization weights...")
        try:
            Pipeline.from_pretrained("pyannote/speaker-diarization-3.1", use_auth_token=hf_token)
        except Exception as e:
            print(f"[Build] Warning: Failed to download pyannote (is your token valid?): {e}")

# Container image — built once and cached by Modal.
# Heavy ML libs are baked in so cold-start only downloads model weights once.
transcription_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install([
        "ffmpeg",        # Audio format conversion
        "libsndfile1",   # SoundFile backend for audio I/O
    ])
    .pip_install([
        # Whisper
        "faster-whisper==1.0.3",
        # PyTorch — CUDA 12.1 wheel, compatible with Modal T4 driver
        "torch==2.2.2",
        "torchaudio==2.2.2",
        # Speaker diarization
        "pyannote.audio==3.3.2",
        # Audio I/O
        "soundfile==0.12.1",
        "numpy<2",       # PyTorch/Asteroid filterbanks C-extensions crash on numpy 2.x
        "scipy",
        "matplotlib",    # Required internally by pyannote mixins
        # Kafka producer
        "kafka-python==2.0.2",
        # FastAPI (bundled with Modal endpoints, explicit pin for stability)
        "fastapi[standard]",
        "huggingface_hub==0.21.4" # Pinned due to kwarg conflict in pyannote 3.3.2
    ])
    # Bake the heavy model weights directly into the container image
    .run_function(
        download_models,
        secrets=[modal.Secret.from_name("huggingface-token")]
    )
)

# ── Data Schema ───────────────────────────────────────────────────────────────

@dataclass
class TranscriptionSegment:
    """A single aligned (Whisper + diarization) output segment."""
    speaker: str           # e.g. "SPEAKER_00", "SPEAKER_01"
    text: str              # English text (always translated by Whisper)
    start: float           # Start offset in seconds within this chunk
    end: float             # End offset in seconds within this chunk
    language_detected: str # Original language ISO code detected by Whisper

    def to_dict(self) -> dict:
        return {
            "speaker":           self.speaker,
            "text":              self.text,
            "start":             round(self.start, 3),
            "end":               round(self.end, 3),
            "language_detected": self.language_detected,
        }

    def to_kafka_message(
        self,
        session_id: str,
        chunk_id: int,
        user_id: str = "",
        is_final: bool = False,
    ) -> dict:
        """Format for the Java backend Kafka consumer."""
        return {
            "sessionId":        session_id,
            "userId":           user_id,      # Required on first chunk; backend ignores after meeting creation
            "isFinal":          is_final,     # True only on last chunk of the session
            "chunkId":          chunk_id,
            "speaker":          self.speaker,
            "text":             self.text,
            "startMs":          int(self.start * 1000),
            "endMs":            int(self.end * 1000),
            "detectedLanguage": self.language_detected,
            "timestamp":        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }


# ── Transcriber class — GPU-backed, models cached across invocations ──────────

@app.cls(
    image=transcription_image,
    gpu="T4",
    secrets=[
        modal.Secret.from_name("kafka-credentials"),
        modal.Secret.from_name("huggingface-token"),
    ],
    scaledown_window=300,   # Keep container warm for 5 min between requests
    timeout=120,            # Max seconds per invocation (Whisper ~5s + diarization ~3s)
)
class Transcriber:
    """
    GPU-backed transcription worker.
    Models are loaded ONCE per container lifecycle via @modal.enter(),
    then reused across every request — zero re-loading cost after first call.
    """

    @modal.enter()
    def load_models(self):
        """Run once when the container starts. Loads both ML models into GPU RAM."""
        import torch
        from faster_whisper import WhisperModel
        from pyannote.audio import Pipeline

        # ── Whisper large-v3 ─────────────────────────────────────────────────
        print("[Modal] Loading Whisper large-v3 on CUDA…")
        t0 = time.time()
        self.whisper = WhisperModel(
            "large-v3",
            device="cuda",
            compute_type="float16",  # FP16 is optimal for T4
        )
        print(f"[Modal] Whisper loaded in {time.time() - t0:.1f}s")

        # ── pyannote speaker diarization ─────────────────────────────────────
        hf_token = os.environ.get("HF_TOKEN", "")
        if not hf_token:
            print(
                "[Modal] WARNING: HF_TOKEN not set — "
                "speaker diarization DISABLED. Labels will show as 'UNKNOWN'.\n"
                "       Run: modal secret create huggingface-token HF_TOKEN=hf_..."
            )
            self.diarization = None
        else:
            print("[Modal] Loading pyannote/speaker-diarization-3.1…")
            t1 = time.time()
            
            # Monkeypatch to avoid the 'use_auth_token' crash on newer huggingface_hub versions
            import huggingface_hub
            _orig_download = huggingface_hub.hf_hub_download
            def _patched_download(*args, **kwargs):
                if "use_auth_token" in kwargs:
                    kwargs["token"] = kwargs.pop("use_auth_token")
                return _orig_download(*args, **kwargs)
            huggingface_hub.hf_hub_download = _patched_download

            from pyannote.audio import Pipeline
            self.diarization = Pipeline.from_pretrained(
                "pyannote/speaker-diarization-3.1",
                use_auth_token=hf_token,
            ).to(torch.device("cuda"))
            print(f"[Modal] pyannote loaded in {time.time() - t1:.1f}s")

        print("[Modal] All models ready ✓")

    @modal.fastapi_endpoint(method="POST")  # ← fastapi_endpoint (web_endpoint deprecated)
    async def transcribe_endpoint(self, request: Request) -> JSONResponse:
        """
        HTTPS endpoint — receives multipart/form-data POST:
            audio:      WAV file bytes (16 kHz, mono, 16-bit PCM)
            chunk_id:   integer sequence number
            session_id: UUID string from the local recording session

        Returns JSON:
        {
            "session_id":         "...",
            "chunk_id":           42,
            "detected_language":  "hi",
            "segments":           [ { speaker, text, start, end, language_detected } ],
            "processing_time_ms": 4200,
            "diarization_active": true
        }
        """
        import numpy as np
        import soundfile as sf

        t_start = time.time()

        # ── Parse multipart form (async — required for FastAPI Request) ──────
        form       = await request.form()        # ← must await
        audio_file = form.get("audio")
        chunk_id   = int(form.get("chunk_id", 0))
        session_id = form.get("session_id", "unknown")
        user_id    = form.get("user_id", "")          # UUID string from the desktop client
        is_final   = form.get("is_final", "false").lower() == "true"  # True on last chunk

        if audio_file is None:
            return JSONResponse(
                status_code=400,
                content={"error": "Missing 'audio' field in multipart form"},
            )

        audio_bytes = await audio_file.read()
        print(f"[Modal] Chunk #{chunk_id} received ({len(audio_bytes):,} bytes) "
              f"session={session_id}")

        # ── Decode WAV bytes → numpy float32 ─────────────────────────────────
        try:
            audio_np, sample_rate = sf.read(io.BytesIO(audio_bytes), dtype="float32")
            if audio_np.ndim > 1:            # Stereo → mono safety
                audio_np = audio_np.mean(axis=1)
            print(f"[Modal] Audio: {len(audio_np):,} samples @ {sample_rate}Hz "
                  f"= {len(audio_np)/sample_rate:.1f}s")
        except Exception as e:
            return JSONResponse(
                status_code=400,
                content={"error": f"WAV decode error: {e}"},
            )

        # ── Whisper transcription + English translation ───────────────────────
        segments, detected_language = self._run_whisper(audio_np)

        # ── Speaker diarization ───────────────────────────────────────────────
        if self.diarization is not None:
            turns = self._run_diarization(audio_np, sample_rate)
            segments = self._align_speakers(segments, turns)
            diarization_active = True
        else:
            for seg in segments:
                seg.speaker = "UNKNOWN"
            diarization_active = False

        # ── Publish to Kafka ──────────────────────────────────────────────────
        if segments:
            self._publish_to_kafka(segments, session_id, chunk_id, user_id, is_final)

        processing_ms = int((time.time() - t_start) * 1000)
        print(f"[Modal] Chunk #{chunk_id} done — {len(segments)} segments, "
              f"lang={detected_language}, {processing_ms}ms total")

        return JSONResponse(content={
            "session_id":         session_id,
            "chunk_id":           chunk_id,
            "detected_language":  detected_language,
            "segments":           [s.to_dict() for s in segments],
            "processing_time_ms": processing_ms,
            "diarization_active": diarization_active,
        })

    # ── Private helpers ───────────────────────────────────────────────────────

    def _run_whisper(
        self, audio: "np.ndarray"
    ) -> tuple[list[TranscriptionSegment], str]:
        """
        Run Whisper large-v3 with task='translate'.
        All output is in English regardless of source language
        (Hindi, Tamil, Arabic, French, etc.).
        """
        import numpy as np

        t0 = time.time()
        whisper_segments, info = self.whisper.transcribe(
            audio,
            task="translate",    # ← always outputs English
            language=None,       # Auto-detect source language
            beam_size=5,
            vad_filter=True,
            vad_parameters=dict(
                threshold=0.15,
                min_silence_duration_ms=500,
                speech_pad_ms=400,
            ),
            word_timestamps=False,
        )

        detected_language = info.language if info else "unknown"
        lang_prob         = info.language_probability if info else 0.0
        print(
            f"[Modal] Whisper: lang={detected_language} "
            f"(prob={lang_prob:.2f}) in {time.time()-t0:.1f}s"
        )

        segments: list[TranscriptionSegment] = []
        for seg in whisper_segments:
            text = seg.text.strip()
            if not text:
                continue
            segments.append(TranscriptionSegment(
                speaker="",              # Filled by diarization step
                text=text,
                start=seg.start,
                end=seg.end,
                language_detected=detected_language,
            ))

        print(f"[Modal] Whisper produced {len(segments)} segments")
        return segments, detected_language

    def _run_diarization(
        self, audio: "np.ndarray", sample_rate: int
    ) -> list[tuple[float, float, str]]:
        """
        Run pyannote speaker diarization.
        Returns list of (start_sec, end_sec, speaker_label) tuples.
        """
        import torch

        t0 = time.time()
        # pyannote expects shape [channels, samples]
        waveform    = torch.from_numpy(audio).unsqueeze(0)
        audio_input = {"waveform": waveform, "sample_rate": sample_rate}

        diarization = self.diarization(audio_input)
        turns = [
            (turn.start, turn.end, speaker)
            for turn, _, speaker in diarization.itertracks(yield_label=True)
        ]
        print(f"[Modal] Diarization: {len(turns)} speaker turns in {time.time()-t0:.1f}s")
        return turns

    def _align_speakers(
        self,
        segments: list[TranscriptionSegment],
        turns: list[tuple[float, float, str]],
    ) -> list[TranscriptionSegment]:
        """
        Assign each Whisper segment the speaker with the greatest time overlap.
        Falls back to 'UNKNOWN' if no diarization turn overlaps.
        """
        for seg in segments:
            best_speaker = "UNKNOWN"
            best_overlap = 0.0
            for (turn_start, turn_end, speaker) in turns:
                overlap = max(
                    0.0,
                    min(seg.end, turn_end) - max(seg.start, turn_start),
                )
                if overlap > best_overlap:
                    best_overlap = overlap
                    best_speaker = speaker
            seg.speaker = best_speaker
        return segments

    def _publish_to_kafka(
        self,
        segments: list[TranscriptionSegment],
        session_id: str,
        chunk_id: int,
        user_id: str = "",
        is_final: bool = False,
    ) -> None:
        """
        Publish one Kafka message per segment to the configured topic.
        Reads config from Modal Secret 'kafka-credentials'.
        Silently skips if KAFKA_BOOTSTRAP_SERVERS is not set yet.
        """
        bootstrap_servers = os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "")
        topic             = os.environ.get("KAFKA_TOPIC", "meeting-transcriptions")

        if not bootstrap_servers:
            print(
                "[Modal] Kafka skipped — KAFKA_BOOTSTRAP_SERVERS not set. "
                "Add it to the 'kafka-credentials' Modal Secret."
            )
            return

        from kafka import KafkaProducer
        from kafka.errors import KafkaError

        producer_config: dict = {
            "bootstrap_servers":  bootstrap_servers,
            "value_serializer":   lambda v: json.dumps(v).encode("utf-8"),
            "acks":               "all",
            "retries":            3,
            "request_timeout_ms": 10_000,
        }

        try:
            producer = KafkaProducer(**producer_config)
            for seg in segments:
                msg = seg.to_kafka_message(session_id, chunk_id, user_id, is_final)
                producer.send(topic, value=msg)
                print(
                    f"[Modal] Kafka → {topic}: "
                    f"[{msg['speaker']}] {msg['text'][:70]}…"
                )
            producer.flush(timeout=10)
            producer.close()
            print(f"[Modal] Kafka: {len(segments)} messages published to '{topic}'")
        except KafkaError as e:
            print(f"[Modal] Kafka ERROR: {e}")
        except Exception as e:
            print(f"[Modal] Kafka unexpected ERROR: {e}")


# ── Local smoke test ──────────────────────────────────────────────────────────

@app.local_entrypoint()
def test_local():
    """
    Smoke test — run with: modal run modal_app/modal_transcriber.py
    Just verifies the file parses and imports cleanly without deploying.
    """
    print("✓ modal_transcriber.py parsed successfully.")
    print("  Deploy with: modal deploy modal_app/modal_transcriber.py")
