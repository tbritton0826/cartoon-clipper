import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

TEST_PAGE_ID = "123456789012345"

from UI.facebook_publishing import (
    GraphAPIError,
    PublishingService,
    TokenVault,
    MetaClient,
    MetaTransport,
    _segment_plan,
)


class FakeVault:
    def __init__(self, token="page-token-that-is-long-enough"):
        self.token = token

    def save(self, token):
        self.token = token

    def load(self):
        return self.token

    def disconnect(self):
        self.token = None

    def configured(self):
        return bool(self.token)


class FakeMetaClient:
    def __init__(self):
        self.connection_error = None
        self.start_error = None
        self.statuses = []
        self.uploads = 0
        self.finishes = 0
        self.starts = 0
        self.finish_error = None
        self.upload_error = None

    def test_connection(self, token):
        if self.connection_error:
            raise self.connection_error
        return {"page_id": TEST_PAGE_ID, "page_name": "Test Page", "expires_at": 2_000_000_000}

    def start_reel(self, token):
        self.starts += 1
        if self.start_error:
            raise self.start_error
        return {"video_id": "video-123", "upload_url": "https://rupload.facebook.com/video-upload/v26.0/video-123"}

    def upload_reel(self, token, upload_url, path, progress):
        self.uploads += 1
        if self.upload_error:
            raise self.upload_error
        progress(47)
        progress(100)
        return {"success": True}

    def finish_reel(self, token, video_id, description):
        self.finishes += 1
        if self.finish_error:
            raise self.finish_error
        return {"success": True, "post_id": "post-456"}

    def reel_status(self, token, video_id):
        if self.statuses:
            return self.statuses.pop(0)
        return {
            "id": video_id,
            "status": {
                "video_status": "published" if self.finishes else "processing",
                "uploading_phase": {"status": "complete"},
                "processing_phase": {"status": "complete" if self.finishes else "not_started"},
                "publishing_phase": {"status": "complete" if self.finishes else "not_started"},
            },
        }


def media_probe(path):
    return {
        "duration": 120.0 if "Output" in path.parts and path.parent.name not in {"Queue", "Published", "Failed"} else 60.0,
        "codec": "h264",
        "pix_fmt": "yuv420p",
        "width": 1080,
        "height": 1920,
        "frame_rate": 30.0,
        "has_audio": True,
        "audio_codec": "aac",
    }


def media_renderer(_source, destination, _start, _duration, _media):
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(b"derived-reel")


class FacebookPublishingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="cartoon-facebook-tests-")
        self.base = Path(self.temporary.name)
        self.clock = [1_800_000_000]
        self.client = FakeMetaClient()
        self.vault = FakeVault()
        self.service = PublishingService(
            self.base,
            client=self.client,
            vault=self.vault,
            probe=media_probe,
            renderer=media_renderer,
            now=lambda: self.clock[0],
        )

    def tearDown(self):
        self.temporary.cleanup()

    def add_master(self, episode, part=1):
        folder = self.base / "Output" / episode
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{episode}_Part_{part:03d}.mp4"
        path.write_bytes(f"{episode}-{part}".encode())
        (self.base / "Processed").mkdir(exist_ok=True)
        (self.base / "Processed" / f"{episode}.mkv.done").touch()
        return path

    def test_connection_status_never_exposes_token_and_defaults_off(self):
        supplied = "secret-page-token-that-must-never-be-returned"
        result = self.service.connect(supplied)
        self.assertTrue(result["connection"]["connected"])
        self.assertEqual(result["connection"]["page_id"], TEST_PAGE_ID)
        self.assertFalse(result["settings"]["auto_enabled"])
        self.assertNotIn(supplied, repr(result))

    def test_page_connection_is_configurable_and_preserves_existing_page(self):
        connected = self.service.connect("valid-page-token-that-is-long-enough", TEST_PAGE_ID)
        self.assertEqual(connected["connection"]["page_id"], TEST_PAGE_ID)
        with self.service._db() as database:
            database.execute("UPDATE publishing_settings SET page_id='987654321012345'")
        restarted = PublishingService(self.base, client=MetaClient(), vault=self.vault, probe=media_probe, renderer=media_renderer)
        self.assertEqual(restarted.client.page_id, '987654321012345')
        self.assertEqual(restarted.public_status()["connection"]["page_id"], '987654321012345')

    def test_page_switch_is_blocked_after_queue_history(self):
        self.service.connect("valid-page-token-that-is-long-enough")
        self.add_master("Episode 1")
        self.service.discover()
        with self.assertRaisesRegex(ValueError, "publishing history"):
            self.service.connect("another-valid-page-token-for-testing", "987654321012345")
        self.assertEqual(self.service.public_status()["connection"]["page_id"], TEST_PAGE_ID)

    def test_page_id_rejects_invalid_input(self):
        with self.assertRaisesRegex(ValueError, "numeric"):
            self.service.connect("valid-page-token-that-is-long-enough", "../../../other")

    def test_token_vault_encrypts_the_page_token_at_rest(self):
        token = "page-token-plaintext-must-not-appear-in-storage"
        vault = TokenVault(self.base / "SecureConfig")
        vault.save(token)
        self.assertEqual(vault.load(), token)
        self.assertNotIn(token.encode(), vault.token_path.read_bytes())

    def test_expired_token_is_detected_and_disables_automatic_uploads(self):
        self.service.connect("valid-page-token-that-is-long-enough")
        self.service.update_settings(auto_enabled=True, paused=False, frequency_seconds=3600)
        self.client.connection_error = GraphAPIError("Token expired", code=190, status=401)
        with self.assertRaises(GraphAPIError):
            self.service.test_connection()
        status = self.service.public_status()
        self.assertEqual(status["connection"]["state"], "expired")
        self.assertFalse(status["settings"]["auto_enabled"])

    def test_discovery_orders_naturally_splits_120_seconds_and_prevents_duplicates(self):
        self.add_master("Episode 2")
        self.add_master("Episode 1")
        self.assertEqual(self.service.discover(), 4)
        queue = self.service.public_status()["queue"]
        self.assertEqual(
            [(item["name"], item["segment_index"]) for item in queue],
            [
                ("Episode 1_Part_001.mp4", 1),
                ("Episode 1_Part_001.mp4", 2),
                ("Episode 2_Part_001.mp4", 1),
                ("Episode 2_Part_001.mp4", 2),
            ],
        )
        self.assertTrue(all(item["segment_duration"] == 60 for item in queue))
        self.assertEqual(self.service.discover(), 0)
        restarted = PublishingService(
            self.base,
            client=self.client,
            vault=self.vault,
            probe=media_probe,
            renderer=media_renderer,
            now=lambda: self.clock[0],
        )
        self.assertEqual(restarted.discover(), 0)
        self.assertEqual(len(restarted.public_status()["queue"]), 4)

    def test_90_second_plan_has_short_final_clip(self):
        self.assertEqual(_segment_plan(185.0, 90), [(0.0, 90.0), (90.0, 90.0), (180.0, 5.0)])
        self.assertEqual(_segment_plan(90.0, 90), [(0.0, 90.0)])
        self.assertEqual(_segment_plan(90.0, 60), [(0.0, 60.0), (60.0, 30.0)])
        self.assertEqual(_segment_plan(92.0, 90), [(0.0, 46.0), (46.0, 46.0)])

    def test_duration_setting_keeps_legacy_queue_and_meta_ids(self):
        self.add_master("Episode 1")
        self.service.discover()
        before = self.service.public_status()["queue"]
        with self.service._db() as database:
            database.execute("UPDATE publishing_clips SET meta_video_id='existing-meta-video', state='uploaded' WHERE id=?", (before[0]['id'],))
        self.service.update_settings(auto_enabled=False, paused=False, frequency_seconds=3600, reel_max_seconds=90)
        restarted = PublishingService(self.base, client=self.client, vault=self.vault, probe=media_probe,
                                      renderer=media_renderer, now=lambda: self.clock[0])
        self.assertEqual(restarted.discover(), 0)
        after = restarted.public_status()["queue"]
        self.assertEqual([row['id'] for row in after], [row['id'] for row in before])
        self.assertEqual(after[0]['meta_video_id'], 'existing-meta-video')
        self.assertEqual(after[0]['segment_count'], 2)
        self.assertEqual(restarted.public_status()['settings']['reel_max_seconds'], 90)
        self.assertFalse(restarted.public_status()['settings']['reel_90_verified'])

    def test_rights_confirmation_is_required_and_publish_now_is_guarded(self):
        self.add_master("Episode 1")
        self.service.discover()
        clip_id = self.service.public_status()["queue"][0]["id"]
        with self.assertRaises(ValueError):
            self.service.approve(clip_id, rights_confirmed=False)
        with self.assertRaises(ValueError):
            self.service.publish_now(clip_id)
        self.service.approve(clip_id, rights_confirmed=True)
        self.assertFalse(self.service.run_once(), "automatic publishing must remain off")
        self.service.connect("valid-page-token-that-is-long-enough")
        self.service.publish_now(clip_id)
        self.assertTrue(self.service.run_once())
        status = self.service.public_status()
        self.assertEqual(status["counts"]["published"], 1)
        self.assertEqual(status["history"][0]["meta_post_id"], "post-456")
        self.assertEqual(self.client.uploads, 1)
        self.assertEqual(self.client.finishes, 1)

    def test_reorder_requires_every_waiting_approved_clip(self):
        self.add_master("Episode 1")
        self.service.discover()
        ids = [item["id"] for item in self.service.public_status()["queue"]]
        for clip_id in ids:
            self.service.approve(clip_id, rights_confirmed=True)
        with self.assertRaises(ValueError):
            self.service.reorder(ids[:1])
        result = self.service.reorder(list(reversed(ids)))
        approved = [item["id"] for item in result["queue"] if item["approved"]]
        self.assertEqual(approved, list(reversed(ids)))

    def test_rate_limit_uses_persistent_retry_backoff(self):
        self.add_master("Episode 1")
        self.service.discover()
        clip_id = self.service.public_status()["queue"][0]["id"]
        self.service.approve(clip_id, rights_confirmed=True)
        self.service.connect("valid-page-token-that-is-long-enough")
        self.service.publish_now(clip_id)
        self.client.start_error = GraphAPIError("Rate limited", status=429, code=4, transient=True, retry_after=900)
        self.assertTrue(self.service.run_once())
        clip = next(item for item in self.service.public_status()["queue"] if item["id"] == clip_id)
        self.assertEqual(clip["state"], "retry_wait")
        self.assertEqual(clip["next_attempt_at"], self.clock[0] + 900)
        self.assertEqual(clip["retry_count"], 1)

    def test_automatic_schedule_waits_until_due_and_pause_stops_work(self):
        self.add_master("Episode 1")
        self.service.discover()
        clip_id = self.service.public_status()["queue"][0]["id"]
        self.service.approve(clip_id, rights_confirmed=True)
        self.service.connect("valid-page-token-that-is-long-enough")
        self.service.update_settings(auto_enabled=True, paused=True, frequency_seconds=3600)
        self.clock[0] += 3600
        self.assertFalse(self.service.run_once())
        self.service.update_settings(auto_enabled=True, paused=False, frequency_seconds=3600)
        self.assertFalse(self.service.run_once())
        self.clock[0] += 3600
        self.assertFalse(self.service.run_once(), 'manual mode must not automatically publish')
        self.service.publish_now(clip_id)
        self.assertTrue(self.service.run_once())
        self.assertEqual(self.service.public_status()["counts"]["published"], 1)

    def test_restart_recovers_an_uploaded_session_without_duplicate_transfer(self):
        self.add_master("Episode 1")
        self.service.discover()
        clip_id = self.service.public_status()["queue"][0]["id"]
        self.service.approve(clip_id, rights_confirmed=True)
        self.service.connect("valid-page-token-that-is-long-enough")
        derived = self.base / "Output" / "Queue" / "resume.mp4"
        derived.write_bytes(b"ready")
        with self.service._db() as database:
            database.execute(
                """UPDATE publishing_clips SET state='uploading', publication_path=?, meta_video_id='resume-video',
                   upload_url='https://rupload.facebook.com/resume', manual_requested=1, finalization_authorized=1 WHERE id=?""",
                (str(derived), clip_id),
            )
        self.client.statuses = [
            {"id": "resume-video", "status": {"uploading_phase": {"status": "complete"}}},
            {"id": "resume-video", "status": {"uploading_phase": {"status": "complete"}, "processing_phase": {"status": "not_started"}, "publishing_phase": {"status": "not_started"}}},
        ]
        restarted = PublishingService(
            self.base,
            client=self.client,
            vault=self.vault,
            probe=media_probe,
            renderer=media_renderer,
            now=lambda: self.clock[0],
        )
        self.assertTrue(restarted.run_once())
        self.assertEqual(self.client.uploads, 0)
        self.assertEqual(restarted.public_status()["counts"]["published"], 1)

    def approved_manual_clip(self):
        self.add_master("Episode 1")
        self.service.discover()
        clip_id = self.service.public_status()["queue"][0]["id"]
        self.service.connect("valid-page-token-that-is-long-enough")
        self.service.approve(clip_id, rights_confirmed=True)
        self.service.publish_now(clip_id)
        return clip_id

    def test_lost_finish_response_reconciles_without_duplicate_publish_or_upload(self):
        clip_id = self.approved_manual_clip()
        self.client.finish_error = GraphAPIError("response lost", transient=True)
        self.service.run_once()
        self.assertEqual(self.service.public_status()["queue"][0]["state"], "retry_wait")
        with self.assertRaises(ValueError):
            self.service.approve(clip_id, rights_confirmed=True)
        with self.assertRaises(ValueError):
            self.service.publish_now(clip_id)
        self.clock[0] += 61
        self.service = PublishingService(self.base, client=self.client, vault=self.vault, probe=media_probe, renderer=media_renderer, now=lambda: self.clock[0])
        self.service.run_once()
        self.assertEqual(self.service.public_status()["counts"]["published"], 1)
        self.assertEqual((self.client.starts, self.client.uploads, self.client.finishes), (1, 1, 1))

    def test_lost_start_response_requires_review_and_blocks_retry(self):
        clip_id = self.approved_manual_clip()
        self.client.start_error = GraphAPIError("connection lost", transient=True)
        self.service.run_once()
        self.assertEqual(self.service.public_status()["queue"][0]["state"], "failed")
        with self.assertRaises(ValueError):
            self.service.retry(clip_id)
        self.clock[0] += 10000
        self.service.run_once()
        self.assertEqual(self.client.starts, 1)

    def test_transfer_timeout_reconciles_same_video(self):
        self.approved_manual_clip()
        self.client.upload_error = GraphAPIError("response lost", transient=True)
        self.service.run_once()
        self.clock[0] += 61
        self.service.run_once()
        self.assertEqual(self.service.public_status()["counts"]["published"], 1)
        self.assertEqual((self.client.starts, self.client.uploads), (1, 1))

    def test_video_processing_complete_is_not_publication_confirmation(self):
        self.approved_manual_clip()
        self.client.statuses = [{"status": {"uploading_phase": {"status": "complete"}, "processing_phase": {"status": "not_started"}, "publishing_phase": {"status": "not_started"}}}, {"status": {"video_status": "complete", "publishing_phase": {"status": "not_started"}}}]
        self.service.run_once()
        self.assertEqual(self.service.public_status()["counts"]["published"], 0)
        self.assertEqual(self.client.finishes, 1)
        self.assertFalse(self.service.run_once())

    def test_worker_lock_prevents_concurrent_network_calls(self):
        self.approved_manual_clip()
        with self.service.worker_lock() as acquired:
            self.assertTrue(acquired)
            self.assertFalse(self.service.run_once())
        self.assertEqual(self.client.starts, 0)

    def test_completed_marker_and_immutable_approval_are_required(self):
        source = self.add_master("Episode 1")
        marker = self.base / "Processed/Episode 1.mkv.done"
        marker.unlink()
        self.assertEqual(self.service.discover(), 0)
        marker.touch()
        self.service.discover()
        clip_id = self.service.public_status()["queue"][0]["id"]
        self.service.connect("valid-page-token-that-is-long-enough")
        self.service.approve(clip_id, rights_confirmed=True)
        source.write_bytes(b"different-content")
        self.service.publish_now(clip_id)
        self.service.run_once()
        self.assertEqual(self.client.starts, 0)

    def test_new_earlier_episode_is_ordered_before_existing_waiting_clips(self):
        self.add_master("Episode 2")
        self.service.discover()
        self.add_master("Episode 1")
        self.service.discover()
        self.assertTrue(self.service.public_status()["queue"][0]["name"].startswith("Episode 1_"))

    def test_expiry_pause_and_disconnect_block_manual_requests(self):
        clip_id = self.approved_manual_clip()
        self.service.update_settings(auto_enabled=False, paused=True, frequency_seconds=1800)
        self.assertFalse(self.service.run_once())
        self.service.update_settings(auto_enabled=False, paused=False, frequency_seconds=1800)
        self.clock[0] = 2_000_000_001
        self.assertFalse(self.service.run_once())
        with self.assertRaises(ValueError):
            self.service.publish_now(clip_id)
        self.service.disconnect()
        self.assertFalse(self.vault.configured())

    def test_rate_limit_retry_survives_manual_mode_and_does_not_skip_backoff(self):
        clip_id = self.approved_manual_clip()
        self.client.start_error = GraphAPIError("Rate limited", status=429, retry_after=900)
        self.service.run_once()
        self.service.retry(clip_id)
        self.assertFalse(self.service.run_once())
        self.clock[0] += 901
        self.client.start_error = None
        self.service.run_once()
        self.assertEqual(self.service.public_status()["counts"]["published"], 1)

    def test_page_identity_uses_me_and_rejects_other_page(self):
        class Transport:
            def request_json(inner, method, url, **kwargs):
                self.assertTrue(url.endswith('/me'))
                return {"id": "987654321012345", "name": "Other"}
        with self.assertRaises(GraphAPIError) as caught:
            MetaClient(page_id=TEST_PAGE_ID, transport=Transport()).test_connection("long-page-token-for-testing")
        self.assertEqual(str(caught.exception), 'The token is not authorized for the configured Facebook Page.')

    def test_upload_destination_rejects_untrusted_hosts_before_network(self):
        for url in ['http://rupload.facebook.com/x', 'https://evil.facebook.com/x', 'https://rupload.facebook.com@evil.example/x']:
            with self.assertRaises(GraphAPIError):
                MetaTransport().upload_file(url, self.base / 'absent.mp4', token='secret')

    def test_missing_key_does_not_silently_replace_it(self):
        vault = TokenVault(self.base / 'Secrets')
        vault.save('long-token-for-encryption-testing')
        vault.key_path.unlink()
        with self.assertRaises(RuntimeError):
            vault.load()
        self.assertFalse(vault.key_path.exists())

    def test_finish_starts_processing_and_pending_is_not_failed(self):
        self.approved_manual_clip()
        pending = {"status": {"uploading_phase": {"status": "complete"}, "processing_phase": {"status": "in_progress"}, "publishing_phase": {"status": "not_started"}}}
        self.client.statuses = [{"status": {"uploading_phase": {"status": "complete"}, "processing_phase": {"status": "not_started"}, "publishing_phase": {"status": "not_started"}}}] + [pending] * 15
        self.service.run_once()
        self.assertEqual(self.client.finishes, 1)
        self.assertEqual(self.service.public_status()["counts"]["published"], 0)
        for _ in range(12):
            self.clock[0] += 61
            self.service.run_once()
        self.assertEqual(self.client.finishes, 1)
        self.assertEqual(self.service.public_status()["counts"]["failed"], 0)
        self.assertEqual(self.client.starts, 1)

    def test_legacy_uploaded_dog_requires_explicit_resume_and_reuses_video_id(self):
        clip_id = self.approved_manual_clip()
        with self.service._db() as database:
            database.execute("UPDATE publishing_clips SET state='uploaded', meta_video_id='1339337228190643', finalization_authorized=0 WHERE id=?", (clip_id,))
        self.assertFalse(self.service.run_once())
        self.assertEqual((self.client.starts, self.client.uploads, self.client.finishes), (0, 0, 0))
        self.service.resume_uploaded(clip_id)
        self.service.run_once()
        self.assertEqual((self.client.starts, self.client.uploads, self.client.finishes), (0, 0, 1))
        self.assertEqual(self.service.public_status()['history'][0]['meta_video_id'], '1339337228190643')

    def test_v120_database_migration_preserves_sessions_and_page(self):
        self.add_master('Episode 1')
        self.service.discover()
        ids = [item['id'] for item in self.service.public_status()['queue']]
        with self.service._db() as database:
            database.execute("UPDATE publishing_settings SET page_id='998877665544332', auto_enabled=0")
            database.execute("UPDATE publishing_clips SET state='uploaded', approved=1, rights_confirmed=1, meta_video_id='1339337228190643', manual_requested=1 WHERE id=?", (ids[0],))
            database.execute("UPDATE publishing_clips SET state='failed', approved=1, rights_confirmed=1, meta_video_id='1529627788998029', resume_state='uploaded' WHERE id=?", (ids[1],))
            database.execute('ALTER TABLE publishing_clips DROP COLUMN finalization_authorized')
        restarted = PublishingService(self.base, client=self.client, vault=self.vault, probe=media_probe, renderer=media_renderer, now=lambda: self.clock[0])
        with restarted._db() as database:
            rows = database.execute('SELECT state,meta_video_id,finalization_authorized FROM publishing_clips ORDER BY id').fetchall()
            self.assertEqual([tuple(row) for row in rows], [('uploaded','1339337228190643',0), ('failed','1529627788998029',0)])
            self.assertEqual(database.execute('SELECT page_id FROM publishing_settings').fetchone()[0], "998877665544332")
        self.assertFalse(restarted.run_once())
        self.assertEqual((self.client.starts,self.client.uploads,self.client.finishes), (0,0,0))

    def test_legacy_failed_chalkzone_is_not_resumed(self):
        clip_id = self.approved_manual_clip()
        with self.service._db() as database:
            database.execute("UPDATE publishing_clips SET state='failed', meta_video_id='1529627788998029', finalization_authorized=0 WHERE id=?", (clip_id,))
        self.assertFalse(self.service.run_once())
        with self.assertRaises(ValueError): self.service.resume_uploaded(clip_id)
        self.assertEqual((self.client.starts, self.client.uploads, self.client.finishes), (0, 0, 0))

    def test_legacy_uploaded_retry_wait_cannot_fall_back_to_new_upload(self):
        clip_id = self.approved_manual_clip()
        with self.service._db() as database:
            database.execute("UPDATE publishing_clips SET state='retry_wait', resume_state='uploaded', meta_video_id='1339337228190643', finalization_authorized=0 WHERE id=?", (clip_id,))
        self.assertFalse(self.service.run_once())
        self.assertEqual((self.client.starts, self.client.uploads, self.client.finishes), (0, 0, 0))

    def test_check_session_is_read_only(self):
        clip_id = self.approved_manual_clip()
        with self.service._db() as database:
            database.execute("UPDATE publishing_clips SET state='uploaded', meta_video_id='1339337228190643', finalization_authorized=0 WHERE id=?", (clip_id,))
        status = self.service.check_session(clip_id)
        self.assertEqual(status['uploading'], 'complete')
        self.assertEqual(status['publishing'], 'not_started')
        self.assertEqual((self.client.starts, self.client.uploads, self.client.finishes), (0, 0, 0))
        self.assertFalse(self.service.run_once())

    def test_already_started_remote_processing_never_reissues_finish(self):
        clip_id = self.approved_manual_clip()
        with self.service._db() as database:
            database.execute("UPDATE publishing_clips SET state='uploaded', meta_video_id='existing', finalization_authorized=0 WHERE id=?", (clip_id,))
        self.service.resume_uploaded(clip_id)
        self.client.statuses = [{"status": {"uploading_phase": {"status": "complete"}, "processing_phase": {"status": "in_progress"}, "publishing_phase": {"status": "not_started"}}}]*2
        self.service.run_once()
        self.assertEqual(self.client.finishes, 0)
        self.assertEqual(self.service.public_status()['counts']['published'], 0)

    def test_resume_requires_rights_and_rejects_prior_finish_attempt(self):
        clip_id = self.approved_manual_clip()
        with self.service._db() as database:
            database.execute("UPDATE publishing_clips SET state='uploaded', meta_video_id='existing', approved=0, rights_confirmed=0 WHERE id=?", (clip_id,))
        with self.assertRaises(ValueError): self.service.resume_uploaded(clip_id)
        self.service.approve(clip_id, rights_confirmed=True)
        with self.service._db() as database:
            database.execute("UPDATE publishing_clips SET publish_requested_at=? WHERE id=?", (self.clock[0], clip_id))
        with self.assertRaises(ValueError): self.service.resume_uploaded(clip_id)

    def test_permission_error_is_redacted_and_failed_retry_preserves_approval(self):
        clip_id = self.approved_manual_clip()
        token = self.vault.load()
        self.client.start_error = GraphAPIError('Permission denied ' + token, code=200, status=403)
        self.service.run_once()
        status = self.service.public_status()
        self.assertEqual(status['connection']['state'], 'authorization_error')
        self.assertNotIn(token, repr(status))
        self.assertEqual(status['queue'][0]['state'], 'failed')
        self.assertTrue(list(self.service.failed_dir.glob('*.mp4')))
        self.client.start_error = None
        self.service.test_connection()
        self.service.retry(clip_id)
        self.service.run_once()
        self.assertEqual(self.service.public_status()['counts']['published'], 1)

    def test_identical_content_under_another_name_is_not_queued_twice(self):
        first = self.add_master('Episode 1')
        self.service.discover()
        second = self.add_master('Episode 2')
        second.write_bytes(first.read_bytes())
        self.assertEqual(self.service.discover(), 0)
        self.assertEqual(len(self.service.public_status()['queue']), 2)

    def test_real_client_builds_official_workflow_with_mocked_transport(self):
        calls = []
        class Transport:
            def request_json(inner, method, url, **kwargs):
                calls.append((method, url, kwargs['params']))
                if url.endswith('/me'):
                    return {'id': TEST_PAGE_ID, 'name': 'Test Page'}
                if kwargs['params'].get('upload_phase') == 'start':
                    return {'video_id': '123', 'upload_url': 'https://rupload.facebook.com/123'}
                if kwargs['params'].get('upload_phase') == 'finish':
                    return {'success': True, 'post_id': '456'}
                return {'status': {'publishing_phase': {'status': 'complete'}}}
        client = MetaClient(page_id=TEST_PAGE_ID, transport=Transport())
        with patch.dict('os.environ', {'CARTOON_CLIPPER_META_APP_ACCESS_TOKEN': ''}):
            client.test_connection('mock-page-token')
        self.assertEqual(client.start_reel('mock-page-token')['video_id'], '123')
        self.assertEqual(client.finish_reel('mock-page-token', '123', 'test')['post_id'], '456')
        client.reel_status('mock-page-token', '123')
        self.assertTrue(calls[1][1].endswith('/' + TEST_PAGE_ID + '/video_reels'))
        self.assertEqual(calls[2][2]['video_state'], 'PUBLISHED')
        self.assertEqual(calls[3][2], {'fields': 'status'})

    def test_local_daily_limit_holds_publication_until_window_expires(self):
        for index in range(1, 17):
            self.add_master(f'Episode {index}')
        self.service.discover()
        ids = [clip['id'] for clip in self.service.public_status()['queue']]
        with self.service._db() as database:
            database.executemany("UPDATE publishing_clips SET state='published', publish_requested_at=? WHERE id=?", [(self.clock[0], clip_id) for clip_id in ids[:30]])
        self.service.connect('valid-page-token-that-is-long-enough')
        self.service.approve(ids[30], rights_confirmed=True)
        self.service.publish_now(ids[30])
        self.service.run_once()
        self.assertEqual(self.client.finishes, 0)
        self.clock[0] += 86402
        self.service.run_once()
        self.assertEqual(self.client.finishes, 1)


if __name__ == "__main__":
    unittest.main()
