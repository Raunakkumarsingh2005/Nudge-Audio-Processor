"""
Standalone diagnostic script — tests WASAPI loopback capture WITHOUT any
Whisper/transcription/speaker identification.

Purpose: Isolate whether the audio capture is working by recording 30 seconds
         of system audio and saving it to a WAV file you can listen to.

Usage:
    python diag_capture_test.py

Output:
    _diag_audio/loopback_test.wav — 30-second capture from your default speakers
    Console output: per-second audio stats (peak, rms, mean_abs)
"""

import os
import sys
import time
import wave
import numpy as np

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config

DURATION = 30  # seconds to record
OUTPUT_DIR = os.path.join(config.BASE_DIR, "_diag_audio")
OUTPUT_WAV = os.path.join(OUTPUT_DIR, "loopback_test.wav")


def main():
    import pyaudiowpatch as pyaudio

    print("=" * 60)
    print("  WASAPI Loopback Diagnostic Capture")
    print(f"  Recording {DURATION} seconds of system audio...")
    print("=" * 60)

    pa = pyaudio.PyAudio()

    # List all host APIs
    print(f"\nHost APIs ({pa.get_host_api_count()}):")
    for i in range(pa.get_host_api_count()):
        api = pa.get_host_api_info_by_index(i)
        print(f"  [{i}] {api['name']} (devices={api.get('deviceCount', 0)})")

    # Find loopback device
    loopback = None
    try:
        loopback = pa.get_default_wasapi_loopback()
        print(f"\nDefault WASAPI loopback: '{loopback['name']}'")
    except Exception as e:
        print(f"\nget_default_wasapi_loopback() failed: {e}")
        default_out = pa.get_default_output_device_info()
        print(f"Default output: '{default_out['name']}'")
        for dev in pa.get_loopback_device_info_generator():
            print(f"  Loopback option: '{dev['name']}'")
            if dev["name"].startswith(default_out["name"][:30]):
                loopback = dev
                break

    if loopback is None:
        print("\n!!! ERROR: No loopback device found. Cannot capture system audio.")
        pa.terminate()
        return

    device_rate = int(loopback["defaultSampleRate"])
    device_channels = int(loopback["maxInputChannels"])
    print(f"\nUsing: '{loopback['name']}' (index={loopback['index']}, rate={device_rate}, ch={device_channels})")

    # Open stream
    stream = pa.open(
        format=pyaudio.paFloat32,
        channels=device_channels,
        rate=device_rate,
        input=True,
        input_device_index=loopback["index"],
        frames_per_buffer=1024,
    )
    print("Stream opened successfully.\n")

    # Record
    all_audio = []
    start = time.time()
    read_count = 0
    second_counter = 0

    print("PLAY SOME AUDIO ON YOUR SPEAKERS NOW! (YouTube, music, etc.)")
    print("-" * 60)

    while (time.time() - start) < DURATION:
        raw = stream.read(1024, exception_on_overflow=False)
        audio = np.frombuffer(raw, dtype=np.float32)
        all_audio.append(audio)
        read_count += 1

        # Print stats every ~1 second
        elapsed = time.time() - start
        current_second = int(elapsed)
        if current_second > second_counter:
            second_counter = current_second
            peak = float(np.abs(audio).max())
            rms = float(np.sqrt(np.mean(audio ** 2)))
            mean_abs = float(np.mean(np.abs(audio)))
            bar_len = min(50, int(mean_abs * 5000))
            bar = "█" * bar_len + "░" * (50 - bar_len)
            silent = "SILENT" if mean_abs < 0.001 else "AUDIO "
            print(f"  [{current_second:3d}s] {silent} peak={peak:.8f} rms={rms:.8f} mean_abs={mean_abs:.8f} |{bar}|")

    stream.stop_stream()
    stream.close()

    # Combine and convert
    combined = np.concatenate(all_audio)
    print(f"\n{'=' * 60}")
    print(f"  Total captured: {len(combined)} samples ({len(combined) / device_rate:.1f}s at {device_rate}Hz)")
    print(f"  Overall peak: {float(np.abs(combined).max()):.8f}")
    print(f"  Overall RMS:  {float(np.sqrt(np.mean(combined ** 2))):.8f}")
    print(f"  Overall mean_abs: {float(np.mean(np.abs(combined))):.8f}")

    # Mono mix
    if device_channels > 1:
        combined = combined.reshape(-1, device_channels).mean(axis=1)
        print(f"  Mixed to mono: {len(combined)} samples")

    # Save WAV
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    int16_audio = (combined * 32767).clip(-32768, 32767).astype(np.int16)
    with wave.open(OUTPUT_WAV, "w") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(device_rate)
        wf.writeframes(int16_audio.tobytes())

    print(f"\n  Saved WAV: {OUTPUT_WAV}")
    print(f"  >>> Open this file in any audio player and check if you hear your system audio <<<")
    print(f"{'=' * 60}")

    pa.terminate()


if __name__ == "__main__":
    main()
