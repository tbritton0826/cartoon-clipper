import unittest

from UI.profile_rules import DEFAULT_PROFILE_DATA, normalize_profiles, resolve_profile


class TrimmingProfileTests(unittest.TestCase):
    def test_chalkzone_sample_resolves_manual_opening(self):
        resolved = resolve_profile(DEFAULT_PROFILE_DATA, "ChalkZone - S01E01.mkv")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["opening_mode"], "manual")
        self.assertEqual(resolved["opening_start"], 0.0)
        self.assertEqual(resolved["opening_end"], 45.0)
        self.assertEqual(resolved["credits_mode"], "automatic")

    def test_episode_override_takes_priority(self):
        profiles = {
            "profiles": [
                {
                    "id": "example",
                    "enabled": True,
                    "name": "Example Show",
                    "series_match": "Example Show",
                    "opening": {"mode": "manual", "start": 0, "end": 30},
                    "credits": {"mode": "final_duration", "final_duration": 45},
                    "episode_overrides": [
                        {
                            "episode_match": "S01E03",
                            "opening": {"mode": "disabled"},
                            "credits": {"mode": "manual_start", "start": 1175},
                        }
                    ],
                }
            ]
        }
        resolved = resolve_profile(profiles, "Example Show - S01E03.mp4")
        self.assertEqual(resolved["episode_override"], "S01E03")
        self.assertEqual(resolved["opening_mode"], "disabled")
        self.assertEqual(resolved["credits_mode"], "manual_start")
        self.assertEqual(resolved["credits_start"], 1175.0)

    def test_invalid_manual_ranges_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "later"):
            normalize_profiles(
                {
                    "profiles": [
                        {
                            "name": "Broken",
                            "series_match": "Broken",
                            "opening": {"mode": "manual", "start": 40, "end": 10},
                            "credits": {"mode": "disabled"},
                        }
                    ]
                }
            )


if __name__ == "__main__":
    unittest.main()
