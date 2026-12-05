"""Force an actual offline CUDA decode without touching application databases."""
import ctypes
import os
import sys

for library in ("libcublas.so.12", "libcublasLt.so.12", "libcudnn.so.9"):
    ctypes.CDLL(library)
    print("Loaded", library, flush=True)

import ctranslate2
from faster_whisper import WhisperModel
import numpy as np

print("CTranslate2:", ctranslate2.__version__, flush=True)
devices = ctranslate2.get_cuda_device_count()
print("CUDA devices:", devices, flush=True)
if not devices:
    raise SystemExit("No CUDA devices visible; check nvidia-smi and driver access.")
model_name = os.environ.get("WHISPER_MODEL", "base.en")
model = WhisperModel(model_name, device="cuda", compute_type="int8_float16", local_files_only=True)
# Supply a local recording for a speech test. Otherwise decode synthetic audio:
# unlike device counting, iteration exercises the inference libraries on GPU.
audio = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else np.zeros(48000, dtype=np.float32)
segments, _ = model.transcribe(audio, language="en", beam_size=1, vad_filter=False)
for segment in segments:
    print(segment.text)
print("PASS: offline CUDA model load and decode completed.")
