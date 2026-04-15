"""List ALL audio devices to find where Google Meet routes audio."""
import pyaudiowpatch as pyaudio

pa = pyaudio.PyAudio()

print("=" * 70)
print("  ALL AUDIO OUTPUT & LOOPBACK DEVICES")
print("=" * 70)

for i in range(pa.get_device_count()):
    d = pa.get_device_info_by_index(i)
    api = pa.get_host_api_info_by_index(d["hostApi"])
    name = d["name"]
    api_name = api["name"]
    
    if d["maxOutputChannels"] > 0 or "Loopback" in name:
        kind = "LOOPBACK" if "Loopback" in name else "OUTPUT"
        print(
            "  [%2d] [%-8s] [%-20s] %s (rate=%d, out_ch=%d, in_ch=%d)"
            % (i, kind, api_name, name, int(d["defaultSampleRate"]),
               d["maxOutputChannels"], d["maxInputChannels"])
        )

print()
print("WASAPI DEFAULTS:")
try:
    defout = pa.get_default_output_device_info()
    print("  Default output:       [%d] %s" % (defout["index"], defout["name"]))
except Exception as e:
    print("  Default output: FAILED - %s" % e)

try:
    deflb = pa.get_default_wasapi_loopback()
    print("  Default loopback:     [%d] %s" % (deflb["index"], deflb["name"]))
except Exception as e:
    print("  Default loopback: FAILED - %s" % e)

print()
print("ALL LOOPBACK DEVICES (via generator):")
count = 0
for d in pa.get_loopback_device_info_generator():
    count += 1
    print("  [%d] %s (rate=%d, ch=%d)" % (d["index"], d["name"],
          int(d["defaultSampleRate"]), d["maxInputChannels"]))
print("  Total loopback devices: %d" % count)

pa.terminate()
