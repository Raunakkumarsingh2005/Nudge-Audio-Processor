"""
Nudge Audio Processor — Audio Capture
Captures system audio via WASAPI loopback using PyAudioWPatch.

SIMPLIFIED: No probing. Opens the default loopback directly and starts
reading immediately — matching the approach used in diag_capture_test.py
which successfully captured 22 seconds of audio from the same device.
"""

import logging
import os
import queue
import threading
import time
import wave
from typing import Optional

import numpy as np

import config

# Directory to dump raw audio chunks for offline verification
DIAG_AUDIO_DIR = os.path.join(config.BASE_DIR, "_diag_audio")

logger = logging.getLogger(__name__)


class AudioCapture:
    """
    Captures system (loopback) audio via WASAPI and pushes fixed-duration
    numpy chunks into a queue for downstream processing.
    """

    def __init__(self, chunk_queue: Optional[queue.Queue] = None):
        self._chunk_queue = chunk_queue or queue.Queue()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._stream_loopback = None
        self._stream_mic = None
        self._pyaudio = None
        self._chunk_count = 0
        logger.info("[AudioCapture.__init__] Initialized (queue=%s)", id(self._chunk_queue))

    # ── Public API ────────────────────────────────────────────────────────

    @property
    def chunk_queue(self) -> queue.Queue:
        return self._chunk_queue

    def start(self):
        """Start capturing system audio in a background thread."""
        if self._running:
            logger.warning("[AudioCapture.start] Already running — ignoring duplicate start")
            return
        self._running = True
        self._chunk_count = 0
        self._thread = threading.Thread(target=self._capture_loop, daemon=True, name="AudioCapture")
        self._thread.start()
        logger.info("[AudioCapture.start] Audio capture thread started")

    def stop(self):
        """Stop capturing."""
        logger.info("[AudioCapture.stop] Stop requested (running=%s)", self._running)
        self._running = False
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None
        logger.info("[AudioCapture.stop] Audio capture stopped. Total chunks produced: %d", self._chunk_count)

    # ── Main Capture Loop ─────────────────────────────────────────────────

    def _capture_loop(self):
        """
        Main capture loop — opens WASAPI loopback directly and reads audio.
        No probing, no device switching. Matches diag_capture_test.py approach.
        """
        try:
            import pyaudiowpatch as pyaudio

            logger.info("[AudioCapture._capture_loop] Initializing PyAudio...")
            self._pyaudio = pyaudio.PyAudio()

            # Get the default WASAPI loopback device — EXACTLY like diag_capture_test.py
            loopback_device = None
            mic_device = None

            # 1. Setup Loopback
            if hasattr(config, 'AUDIO_DEVICE_INDEX') and config.AUDIO_DEVICE_INDEX is not None:
                loopback_device = self._pyaudio.get_device_info_by_index(config.AUDIO_DEVICE_INDEX)
                logger.info("[AudioCapture._capture_loop] Using manual device index: %d", config.AUDIO_DEVICE_INDEX)
            else:
                try:
                    loopback_device = self._pyaudio.get_default_wasapi_loopback()
                    logger.info("[AudioCapture._capture_loop] Got default WASAPI loopback: '%s'",
                                loopback_device.get("name", "?"))
                except Exception as e:
                    logger.warning("[AudioCapture._capture_loop] get_default_wasapi_loopback() failed: %s — trying fallback", e)
                    for device in self._pyaudio.get_loopback_device_info_generator():
                        loopback_device = device
                        logger.info("[AudioCapture._capture_loop] Fallback loopback: '%s'", device.get("name", "?"))
                        break

            if loopback_device is None:
                logger.error("[AudioCapture._capture_loop] No loopback device found — cannot capture!")
                return

            device_rate = int(loopback_device["defaultSampleRate"])
            device_channels = int(loopback_device["maxInputChannels"])

            logger.info(
                "[AudioCapture._capture_loop] ═══ USING LOOPBACK: '%s' (index=%d, rate=%d, channels=%d) ═══",
                loopback_device["name"], loopback_device["index"], device_rate, device_channels,
            )

            # 2. Setup Mic (Optional)
            if getattr(config, 'CAPTURE_MICROPHONE', False):
                try:
                    mic_device = self._pyaudio.get_default_input_device_info()
                    logger.info("[AudioCapture._capture_loop] Got default microphone: '%s'", mic_device.get("name", "?"))
                except Exception as e:
                    logger.warning("[AudioCapture._capture_loop] Failed to get default microphone: %s", e)

            # Open stream IMMEDIATELY — no probing, no delay
            frames_per_buffer = 1024
            target_samples = config.AUDIO_SAMPLE_RATE * config.AUDIO_CHUNK_DURATION
            accumulator = np.empty(0, dtype=np.float32)

            logger.info(
                "[AudioCapture._capture_loop] Target chunk: %d samples (%ds at %dHz). Frames per buffer: %d",
                target_samples, config.AUDIO_CHUNK_DURATION, config.AUDIO_SAMPLE_RATE, frames_per_buffer,
            )

            self._stream_loopback = self._pyaudio.open(
                format=pyaudio.paFloat32,
                channels=device_channels,
                rate=device_rate,
                input=True,
                input_device_index=loopback_device["index"],
                frames_per_buffer=frames_per_buffer,
            )

            if mic_device:
                mic_rate = int(mic_device["defaultSampleRate"])
                mic_channels = int(mic_device["maxInputChannels"])
                logger.info(
                    "[AudioCapture._capture_loop] ═══ USING MIC: '%s' (index=%d, rate=%d, channels=%d) ═══",
                    mic_device["name"], mic_device["index"], mic_rate, mic_channels,
                )
                try:
                    self._stream_mic = self._pyaudio.open(
                        format=pyaudio.paFloat32,
                        channels=mic_channels,
                        rate=mic_rate,
                        input=True,
                        input_device_index=mic_device["index"],
                        frames_per_buffer=frames_per_buffer,
                    )
                except Exception as e:
                    logger.warning("[AudioCapture._capture_loop] Failed to open mic stream: %s", e)
                    self._stream_mic = None

            logger.info("[AudioCapture._capture_loop] Streams opened — capturing audio NOW")

            read_count = 0
            read_errors = 0

            target_loopback_samples = config.AUDIO_CHUNK_DURATION * device_rate
            target_mic_samples = config.AUDIO_CHUNK_DURATION * mic_rate if mic_device else 0
            desired_samples = config.AUDIO_CHUNK_DURATION * config.AUDIO_SAMPLE_RATE

            accumulator_loopback = np.empty(0, dtype=np.float32)
            accumulator_mic = np.empty(0, dtype=np.float32)

            while self._running:
                try:
                    # Read loopback natively
                    raw_loopback = self._stream_loopback.read(frames_per_buffer, exception_on_overflow=False)
                    audio_loopback = np.frombuffer(raw_loopback, dtype=np.float32)
                    
                    if device_channels > 1:
                        audio_loopback = audio_loopback.reshape(-1, device_channels).mean(axis=1)
                    accumulator_loopback = np.concatenate([accumulator_loopback, audio_loopback])
                        
                    # Read mic natively (if enabled)
                    if self._stream_mic:
                        available = self._stream_mic.get_read_available()
                        if available > 0:
                            raw_mic = self._stream_mic.read(available, exception_on_overflow=False)
                            audio_mic = np.frombuffer(raw_mic, dtype=np.float32)
                            
                            if mic_channels > 1:
                                audio_mic = audio_mic.reshape(-1, mic_channels).mean(axis=1)
                            accumulator_mic = np.concatenate([accumulator_mic, audio_mic])

                    read_count += 1
                except Exception as e:
                    if not self._running:
                        break
                    read_errors += 1
                    logger.error("[AudioCapture._capture_loop] Error reading stream (error #%d): %s", read_errors, e)
                    time.sleep(0.1)
                    continue

                if read_count % 100 == 0:
                    logger.info(
                        "[DIAG-A] Read frame #%d: acc_loopback=%d/%d | acc_mic=%d/%d",
                        read_count, len(accumulator_loopback), target_loopback_samples, len(accumulator_mic), target_mic_samples
                    )

                # Process chunk when loopback has 15 seconds
                while len(accumulator_loopback) >= target_loopback_samples:
                    # 1. Extract exactly 15s of loopback audio natively
                    chunk_loopback = accumulator_loopback[:target_loopback_samples]
                    accumulator_loopback = accumulator_loopback[target_loopback_samples:]
                    
                    if device_rate != config.AUDIO_SAMPLE_RATE:
                        chunk_loopback = self._resample(chunk_loopback, device_rate, config.AUDIO_SAMPLE_RATE)
                        
                    chunk = chunk_loopback

                    # 2. Extract 15s of mic audio natively (if enabled)
                    if self._stream_mic:
                        if len(accumulator_mic) >= target_mic_samples:
                            chunk_mic = accumulator_mic[:target_mic_samples]
                            accumulator_mic = accumulator_mic[target_mic_samples:]
                        else:
                            chunk_mic = accumulator_mic
                            accumulator_mic = np.empty(0, dtype=np.float32)
                            
                        if mic_rate != config.AUDIO_SAMPLE_RATE and len(chunk_mic) > 0:
                            chunk_mic = self._resample(chunk_mic, mic_rate, config.AUDIO_SAMPLE_RATE)
                            
                        # Scale mic
                        mic_scale = getattr(config, 'MIC_VOLUME_SCALE', 0.8)
                        chunk_mic *= mic_scale
                        
                        # Mix them seamlessly
                        max_len = max(len(chunk), len(chunk_mic))
                        mixed = np.zeros(max_len, dtype=np.float32)
                        mixed[:len(chunk)] += chunk
                        mixed[:len(chunk_mic)] += chunk_mic
                        chunk = mixed

                    # 3. Ensure exactly 15 seconds length for consistency
                    if len(chunk) > desired_samples:
                        chunk = chunk[:desired_samples]
                    elif len(chunk) < desired_samples:
                        chunk = np.pad(chunk, (0, desired_samples - len(chunk)))

                    # Measure audio levels BEFORE any processing
                    raw_peak = float(np.abs(chunk).max())
                    raw_rms = float(np.sqrt(np.mean(chunk ** 2)))
                    mean_abs = float(np.mean(np.abs(chunk)))

                    self._chunk_count += 1
                    logger.info(
                        "[DIAG-A] Chunk #%d: samples=%d | duration=%.1fs | "
                        "peak=%.8f | rms=%.8f | mean_abs=%.8f | silent=%s",
                        self._chunk_count, len(chunk), len(chunk) / config.AUDIO_SAMPLE_RATE,
                        raw_peak, raw_rms, mean_abs,
                        "YES" if mean_abs < 0.001 else "NO",
                    )

                    # Save first 3 chunks as WAV for offline verification
                    if self._chunk_count <= 3:
                        self._save_diag_wav(chunk, self._chunk_count, config.AUDIO_SAMPLE_RATE)

                    # Amplify if audio has meaningful content (RMS-based)
                    if raw_rms > config.SILENCE_THRESHOLD:
                        target_rms = 0.1
                        gain = target_rms / raw_rms
                        max_gain = 0.95 / raw_peak if raw_peak > 0 else 1.0
                        gain = min(gain, max_gain)
                        if gain > 1.0:
                            chunk = chunk * gain
                        amplified_peak = float(np.abs(chunk).max())
                        amplified_rms = float(np.sqrt(np.mean(chunk ** 2)))
                        logger.info(
                            "[DIAG-A] Chunk #%d amplified: gain=%.2f → peak=%.6f, rms=%.6f",
                            self._chunk_count, gain, amplified_peak, amplified_rms,
                        )
                    else:
                        logger.info(
                            "[DIAG-A] Chunk #%d NOT amplified — RMS below threshold (%.8f < %.4f)",
                            self._chunk_count, raw_rms, config.SILENCE_THRESHOLD,
                        )

                    self._chunk_queue.put(chunk)
                    logger.info("[DIAG-A] Chunk #%d queued — queue_size=%d", self._chunk_count, self._chunk_queue.qsize())

            # Flush any remaining audio
            if len(accumulator_loopback) > device_rate * 2:
                chunk_loopback = accumulator_loopback
                if device_rate != config.AUDIO_SAMPLE_RATE:
                    chunk_loopback = self._resample(chunk_loopback, device_rate, config.AUDIO_SAMPLE_RATE)
                chunk = chunk_loopback

                if self._stream_mic:
                    chunk_mic = accumulator_mic
                    if mic_rate != config.AUDIO_SAMPLE_RATE and len(chunk_mic) > 0:
                        chunk_mic = self._resample(chunk_mic, mic_rate, config.AUDIO_SAMPLE_RATE)
                    chunk_mic *= getattr(config, 'MIC_VOLUME_SCALE', 0.8)
                    
                    max_len = max(len(chunk), len(chunk_mic))
                    mixed = np.zeros(max_len, dtype=np.float32)
                    mixed[:len(chunk)] += chunk
                    mixed[:len(chunk_mic)] += chunk_mic
                    chunk = mixed

                logger.info("[AudioCapture._capture_loop] Flushing final chunk (%d samples)", len(chunk))
                self._chunk_queue.put(chunk)

            logger.info(
                "[AudioCapture._capture_loop] Capture loop ended. Total reads=%d, errors=%d, chunks=%d",
                read_count, read_errors, self._chunk_count,
            )

        except Exception:
            logger.exception("[AudioCapture._capture_loop] Fatal error in audio capture loop")
        finally:
            self._cleanup()

    def _cleanup(self):
        """Close the stream and terminate PyAudio."""
        logger.info("[AudioCapture._cleanup] Cleaning up audio resources...")
        if self._stream_loopback:
            try:
                self._stream_loopback.stop_stream()
                self._stream_loopback.close()
                logger.info("[AudioCapture._cleanup] Loopback stream closed")
            except Exception as e:
                logger.warning("[AudioCapture._cleanup] Error closing loopback stream: %s", e)
            self._stream_loopback = None
            
        if self._stream_mic:
            try:
                self._stream_mic.stop_stream()
                self._stream_mic.close()
                logger.info("[AudioCapture._cleanup] Mic stream closed")
            except Exception as e:
                logger.warning("[AudioCapture._cleanup] Error closing mic stream: %s", e)
            self._stream_mic = None
            
        if self._pyaudio:
            try:
                self._pyaudio.terminate()
                logger.info("[AudioCapture._cleanup] PyAudio terminated")
            except Exception as e:
                logger.warning("[AudioCapture._cleanup] Error terminating PyAudio: %s", e)
            self._pyaudio = None

    def _save_diag_wav(self, chunk: np.ndarray, chunk_num: int, orig_rate: int):
        """Save a chunk as WAV file for offline diagnostic verification."""
        try:
            os.makedirs(DIAG_AUDIO_DIR, exist_ok=True)
            wav_path = os.path.join(DIAG_AUDIO_DIR, f"diag_chunk_{chunk_num:03d}.wav")
            int16_audio = (chunk * 32767).clip(-32768, 32767).astype(np.int16)
            with wave.open(wav_path, "w") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(config.AUDIO_SAMPLE_RATE)
                wf.writeframes(int16_audio.tobytes())
            logger.info("[DIAG-A] Saved diagnostic WAV: %s (%d samples)", wav_path, len(chunk))
        except Exception as e:
            logger.error("[DIAG-A] Failed to save diagnostic WAV: %s", e)

    @staticmethod
    def _resample(audio: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
        """High-quality resampling with anti-aliasing."""
        if orig_sr == target_sr:
            return audio
            
        import librosa
        # librosa.resample handles proper anti-aliasing filtering,
        # preventing high-frequency noise from corrupting the 16kHz signal
        return librosa.resample(audio, orig_sr=orig_sr, target_sr=target_sr).astype(np.float32)
