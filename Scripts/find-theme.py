import os
import sys
import wave

import numpy as np
from scipy.signal import correlate


def read_wav(path: str) -> tuple[int, np.ndarray]:
    with wave.open(path, "rb") as source:
        if source.getsampwidth() != 2:
            raise SystemExit(f"Unsupported WAV sample width in {path}; expected 16-bit PCM")
        rate = source.getframerate()
        channels = source.getnchannels()
        frames = source.getnframes()
        data = np.frombuffer(source.readframes(frames), dtype="<i2").astype(np.float32)
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return rate, data


if len(sys.argv) != 3:
    raise SystemExit("Usage: find-theme.py reference.wav episode.wav")

reference_rate, reference = read_wav(sys.argv[1])
episode_rate, episode = read_wav(sys.argv[2])
if reference_rate != episode_rate:
    raise SystemExit("Sample rates do not match")
if reference.size < reference_rate // 2:
    raise SystemExit("Theme reference must be at least 0.5 seconds long")
if episode.size < reference.size:
    raise SystemExit("Theme reference is longer than the episode")

# Downsample the correlation pass to control memory use on full episodes. The
# retained time resolution remains far smaller than a video frame.
step = max(1, reference_rate // 4000)
reference_search = reference[::step]
episode_search = episode[::step]
reference_search = reference_search - reference_search.mean()
reference_energy = float(np.dot(reference_search, reference_search))
if reference_energy <= 1e-9:
    raise SystemExit("Theme reference contains no usable audio")

correlation = correlate(episode_search, reference_search, mode="valid", method="fft")
window = reference_search.size
prefix = np.concatenate(([0.0], np.cumsum(episode_search, dtype=np.float64)))
square_prefix = np.concatenate(
    ([0.0], np.cumsum(np.square(episode_search, dtype=np.float64), dtype=np.float64))
)
window_sum = prefix[window:] - prefix[:-window]
window_square_sum = square_prefix[window:] - square_prefix[:-window]
window_energy = np.maximum(window_square_sum - np.square(window_sum) / window, 0.0)
denominator = np.sqrt(window_energy * reference_energy)
scores = np.divide(
    correlation,
    denominator,
    out=np.full(correlation.shape, -1.0, dtype=np.float64),
    where=denominator > 1e-9,
)

position = int(np.argmax(scores))
score = float(scores[position])
minimum_score = float(os.environ.get("CARTOON_CLIPPER_THEME_MIN_SCORE", "0.20"))
review_score = float(os.environ.get("CARTOON_CLIPPER_THEME_REVIEW_SCORE", "0.50"))
if not np.isfinite(score) or score < minimum_score:
    raise SystemExit(
        f"Theme match confidence {score:.3f} is below the required {minimum_score:.3f}"
    )

start = position * step / episode_rate
end = start + reference.size / reference_rate
if end > episode.size / episode_rate + 0.05:
    raise SystemExit("Detected theme timing falls outside the episode")

print(f"THEME_START={start:.3f}")
print(f"THEME_END={end:.3f}")
print(f"THEME_SCORE={score:.4f}")
print(f"THEME_REVIEW={1 if score < review_score else 0}")
