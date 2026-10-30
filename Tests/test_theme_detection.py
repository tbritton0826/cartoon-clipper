import os
import random
import subprocess
import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "Scripts" / "find-theme.py"


def write_wav(path: Path, samples: list[int], rate: int = 16000) -> None:
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(array("h", samples).tobytes())


class ThemeDetectionTests(unittest.TestCase):
    def test_reports_validated_theme_timing_and_confidence(self):
        with tempfile.TemporaryDirectory(prefix="cartoon-theme-test-") as directory:
            root = Path(directory)
            generator = random.Random(110)
            reference = [generator.randint(-12000, 12000) for _ in range(16000)]
            episode = [generator.randint(-800, 800) for _ in range(64000)]
            episode[20000:36000] = reference
            reference_path = root / "reference.wav"
            episode_path = root / "episode.wav"
            write_wav(reference_path, reference)
            write_wav(episode_path, episode)

            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(reference_path), str(episode_path)],
                check=True,
                capture_output=True,
                text=True,
                timeout=120,
            )
            values = dict(line.split("=", 1) for line in result.stdout.splitlines())
            self.assertAlmostEqual(float(values["THEME_START"]), 1.25, places=2)
            self.assertAlmostEqual(float(values["THEME_END"]), 2.25, places=2)
            self.assertGreater(float(values["THEME_SCORE"]), 0.95)
            self.assertEqual(values["THEME_REVIEW"], "0")

            environment = os.environ.copy()
            environment["CARTOON_CLIPPER_THEME_REVIEW_SCORE"] = "1.01"
            review = subprocess.run(
                [sys.executable, str(SCRIPT), str(reference_path), str(episode_path)],
                check=True,
                capture_output=True,
                text=True,
                timeout=120,
                env=environment,
            )
            review_values = dict(line.split("=", 1) for line in review.stdout.splitlines())
            self.assertEqual(review_values["THEME_REVIEW"], "1")

    def test_rejects_a_low_confidence_match(self):
        with tempfile.TemporaryDirectory(prefix="cartoon-theme-test-") as directory:
            root = Path(directory)
            reference_generator = random.Random(11)
            episode_generator = random.Random(22)
            reference_path = root / "reference.wav"
            episode_path = root / "episode.wav"
            write_wav(reference_path, [reference_generator.randint(-12000, 12000) for _ in range(16000)])
            write_wav(episode_path, [episode_generator.randint(-12000, 12000) for _ in range(48000)])
            environment = os.environ.copy()
            environment["CARTOON_CLIPPER_THEME_MIN_SCORE"] = "0.90"

            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(reference_path), str(episode_path)],
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
                env=environment,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("below the required", result.stderr)


if __name__ == "__main__":
    unittest.main()
