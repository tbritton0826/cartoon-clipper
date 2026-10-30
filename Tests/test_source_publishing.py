import hashlib
import json
import tempfile
import unittest
import threading
import time
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from UI.facebook_publishing import GraphAPIError, PublishingService
from UI.provenance import sign
from Tests.test_facebook_publishing import FakeMetaClient, FakeVault, media_probe, media_renderer


class SourcePublishingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.clock = [1_800_000_000]
        self.client = FakeMetaClient()
        self.vault = FakeVault()
        self.service = PublishingService(self.base, client=self.client, vault=self.vault, probe=media_probe, renderer=media_renderer, now=lambda:self.clock[0])
        (self.base/'Input'/'Owned').mkdir()
        self.source = self.base/'Input'/'Owned'/'episode.mp4'
        self.source.write_bytes(b'owned-original')
        folder = self.base/'Output'/'Episode'
        folder.mkdir()
        self.master = folder/'Episode_Part_001.mp4'
        self.master.write_bytes(b'master')
        (self.base/'Processed').mkdir()
        (self.base/'Processed'/'Episode.mkv.done').touch()
        manifest={'version':1,'input_path':'Owned/episode.mp4','input_sha256':hashlib.sha256(self.source.read_bytes()).hexdigest(),'clips':{self.master.name:hashlib.sha256(self.master.read_bytes()).hexdigest()}}
        manifest['signature']=sign(self.base,manifest,create_key=True)
        (folder/'.cartoon-clipper-provenance.json').write_text(json.dumps(manifest))
        self.auth_id = self.service.source_auth.create(name='Owner footage', scope='folder', path='Owned', rights_basis='original', reference='Owner recording', authorized_by='Owner', authorized_date='2020-01-01', auto_publish=True)

    def tearDown(self): self.temp.cleanup()

    def prepare(self):
        self.service.connect('valid-page-token-that-is-long-enough')
        self.service.set_publishing_mode('approved_sources')
        self.service.update_settings(auto_enabled=True, paused=False, frequency_seconds=900)
        self.assertEqual(self.service.discover(), 2)

    def test_provenance_inherits_and_schedules_after_interval(self):
        self.prepare()
        queue=self.service.public_status()['queue']
        self.assertTrue(all(row['approved'] and row['authorization_id']==self.auth_id for row in queue))
        self.assertFalse(self.service.run_once())
        self.clock[0] += 901
        self.assertTrue(self.service.run_once())
        self.assertEqual(self.service.public_status()['counts']['published'], 1)
        self.assertEqual(self.client.starts, 1)

    def test_revocation_stops_new_requests_and_preserves_queue(self):
        self.prepare()
        self.service.source_auth.revoke(self.auth_id)
        self.clock[0] += 901
        self.assertFalse(self.service.run_once())
        self.assertEqual((self.client.starts,self.client.uploads,self.client.finishes),(0,0,0))
        self.assertEqual(len(self.service.public_status()['queue']),2)

    def test_changed_original_and_unverified_output_are_not_authorized(self):
        self.source.write_bytes(b'changed')
        self.prepare()
        self.assertTrue(all(not row['approved'] for row in self.service.public_status()['queue']))
        self.clock[0] += 901
        self.assertFalse(self.service.run_once())

    def test_master_switch_blocks_source_upload(self):
        self.prepare()
        self.service.update_settings(auto_enabled=False, paused=False, frequency_seconds=900)
        self.clock[0] += 1000
        self.assertFalse(self.service.run_once())
        self.assertEqual(self.client.starts,0)

    def test_explicit_publish_now_works_with_automatic_upload_off(self):
        self.prepare()
        clip_id=self.service.public_status()['queue'][0]['id']
        self.service.update_settings(auto_enabled=False,paused=False,frequency_seconds=900)
        self.service.publish_now(clip_id)
        self.assertTrue(self.service.run_once())
        self.assertEqual(self.client.starts,1)

    def test_90_second_master_is_uploaded_intact_after_manual_trial(self):
        self.service.probe = lambda path: {**media_probe(path), 'duration': 90.0}
        self.service.renderer = lambda *_args: self.fail('A compatible 90-second master must not be re-encoded or split')
        uploaded = []
        original_upload = self.client.upload_reel
        def record_upload(token, url, path, progress):
            uploaded.append((path.parent, hashlib.sha256(path.read_bytes()).hexdigest()))
            return original_upload(token, url, path, progress)
        self.client.upload_reel = record_upload
        before = hashlib.sha256(self.master.read_bytes()).hexdigest()
        self.service.connect('valid-page-token-that-is-long-enough')
        self.service.set_publishing_mode('approved_sources')
        self.service.update_settings(auto_enabled=True, paused=False, frequency_seconds=900, reel_max_seconds=90)
        self.assertEqual(self.service.discover(), 1)
        clip = self.service.public_status()['queue'][0]
        self.assertEqual((clip['segment_count'], clip['segment_duration']), (1, 90.0))
        self.clock[0] += 901
        self.assertFalse(self.service.run_once(), 'unverified 90-second Reels must not publish automatically')
        self.assertEqual(self.client.starts, 0)
        self.service.update_settings(auto_enabled=False, paused=False, frequency_seconds=900, reel_max_seconds=90)
        self.service.publish_now(clip['id'])
        self.assertTrue(self.service.run_once())
        self.assertEqual(uploaded, [(self.service.queue_dir, before)])
        self.assertEqual(hashlib.sha256(self.master.read_bytes()).hexdigest(), before)
        self.assertEqual(hashlib.sha256(next(self.service.published_dir.glob('*.mp4')).read_bytes()).hexdigest(), before)
        self.assertTrue(self.service.public_status()['settings']['reel_90_verified'])
        with patch('UI.facebook_publishing.GRAPH_API_VERSION', 'v99.0'):
            self.assertFalse(self.service.public_status()['settings']['reel_90_verified'])
        self.assertEqual(self.service.public_status()['counts']['published'], 1)
        self.assertEqual(self.service.discover(), 0)

    def test_rejected_90_second_trial_keeps_meta_session_and_60_second_fallback(self):
        self.service.probe = lambda path: {**media_probe(path), 'duration': 90.0}
        self.service.connect('valid-page-token-that-is-long-enough')
        self.service.set_publishing_mode('approved_sources')
        self.service.update_settings(auto_enabled=False, paused=False, frequency_seconds=900, reel_max_seconds=90)
        self.assertEqual(self.service.discover(), 1)
        clip = self.service.public_status()['queue'][0]
        self.service.publish_now(clip['id'])
        self.client.finish_error = GraphAPIError('Unsupported duration', status=400)
        self.assertTrue(self.service.run_once())
        failed = self.service.public_status()['queue'][0]
        self.assertEqual(failed['state'], 'failed')
        self.assertEqual(failed['meta_video_id'], 'video-123')
        self.assertFalse(self.service.public_status()['settings']['reel_90_verified'])
        self.service.update_settings(auto_enabled=False, paused=False, frequency_seconds=900, reel_max_seconds=60)
        self.assertEqual(self.service.discover(), 0)
        self.assertFalse(self.service.run_once())
        self.assertEqual((self.client.starts, self.client.uploads, self.client.finishes), (1, 1, 1))

    def test_regenerated_episode_with_new_duration_cannot_duplicate_discovery(self):
        self.service.probe = lambda path: {**media_probe(path), 'duration': 90.0}
        self.service.set_publishing_mode('approved_sources')
        self.service.update_settings(auto_enabled=False, paused=False, frequency_seconds=900, reel_max_seconds=90)
        self.assertEqual(self.service.discover(), 1)
        old_id = self.service.public_status()['queue'][0]['id']
        with self.service._db() as db:
            db.execute("UPDATE publishing_clips SET state='published', meta_video_id='saved-video', meta_post_id='saved-post' WHERE id=?", (old_id,))
        second = self.master.with_name('Episode_Part_002.mp4')
        second.write_bytes(b'new-duration-part-two')
        self.master.write_bytes(b'new-duration-part-one')
        manifest_path = self.master.parent/'.cartoon-clipper-provenance.json'
        manifest = json.loads(manifest_path.read_text())
        manifest['clips'] = {part.name:hashlib.sha256(part.read_bytes()).hexdigest() for part in (self.master,second)}
        manifest.pop('signature')
        manifest['signature'] = sign(self.base, manifest)
        manifest_path.write_text(json.dumps(manifest))
        self.assertEqual(self.service.discover(), 0)
        self.assertEqual(self.service.public_status()['history'][0]['meta_video_id'], 'saved-video')
        self.assertEqual(self.service.public_status()['counts']['published'], 1)

    def test_disabling_auto_during_upload_stops_finalization(self):
        self.prepare(); self.clock[0]+=901
        upload=self.client.upload_reel
        def delayed(*args):
            result=upload(*args)
            with self.service._db() as db: db.execute('UPDATE publishing_settings SET auto_enabled=0 WHERE id=1')
            return result
        self.client.upload_reel=delayed
        self.service.run_once()
        self.assertEqual(self.client.uploads,1)
        self.assertEqual(self.client.finishes,0)

    def test_automation_pause_stops_watcher_and_scheduler(self):
        self.prepare()
        self.service.set_automation_paused(True)
        tool=Path(__file__).resolve().parent.parent/'Scripts'/'automation-status.py'
        self.assertEqual(subprocess.run([sys.executable,str(tool),str(self.service.db_path)]).returncode,1)
        guard=tool.parent/'start-guarded-job.py'
        self.assertEqual(subprocess.run([sys.executable,str(guard),str(self.base),'nonexistent.sh']).returncode,3)
        self.clock[0]+=901
        self.assertFalse(self.service.run_once())
        self.service.set_automation_paused(False)
        self.assertEqual(subprocess.run([sys.executable,str(tool),str(self.service.db_path)]).returncode,0)
        self.assertTrue(self.service.run_once())

    def test_forged_or_modified_manifest_does_not_authorize(self):
        manifest=self.master.parent/'.cartoon-clipper-provenance.json'
        data=json.loads(manifest.read_text()); data['input_path']='Owned/other.mp4'
        manifest.write_text(json.dumps(data))
        self.prepare()
        self.assertTrue(all(not row['approved'] for row in self.service.public_status()['queue']))

    def test_bulk_review_preserves_rights_gate_and_revoke(self):
        self.service.set_publishing_mode('review_first')
        self.service.discover()
        ids=[x['id'] for x in self.service.public_status()['queue']]
        self.service.bulk_action(ids, 'approve')
        rows=self.service.public_status()['queue']
        self.assertTrue(all(x['approval_kind']=='source_review' for x in rows))
        self.service.change_source(self.auth_id, revoke=True)
        self.assertFalse(self.service._source_permits(self._row(ids[0])))

    def _row(self, clip_id):
        with self.service._db() as db:
            return db.execute('SELECT * FROM publishing_clips WHERE id=?',(clip_id,)).fetchone()

    def test_bulk_remove_holds_and_cannot_replace_existing_meta_session(self):
        self.prepare()
        ids=[x['id'] for x in self.service.public_status()['queue']]
        self.service.bulk_action([ids[0]],'remove')
        self.service.queue_authorized()
        self.assertTrue(self._row(ids[0])['queue_hold'])
        with self.service._db() as db:
            db.execute("UPDATE publishing_clips SET state='uploading',meta_video_id='already-created' WHERE id=?",(ids[1],))
        with self.assertRaises(ValueError): self.service.bulk_action([ids[1]],'remove')

    def test_caption_templates_and_license_attribution(self):
        self.prepare()
        row=self._row(self.service.public_status()['queue'][0]['id'])
        self.service.set_caption('{source}: {title} {part}/{total_parts}')
        self.assertEqual(self.service._caption(row), 'Owner footage: episode 1/2')
        with self.assertRaises(ValueError): self.service.set_caption('{title.__class__}')

    def test_regenerated_same_clip_can_gain_signed_provenance_without_duplicate(self):
        manifest=self.master.parent/'.cartoon-clipper-provenance.json'
        signed=manifest.read_bytes(); manifest.unlink()
        self.assertEqual(self.service.discover(),2)
        self.assertTrue(all(not r['origin_path'] for r in self.service.public_status()['queue']))
        manifest.write_bytes(signed)
        stat=self.master.stat(); os.utime(self.master, ns=(stat.st_atime_ns,stat.st_mtime_ns+2_000_000_000))
        self.service.set_publishing_mode('approved_sources')
        self.assertEqual(self.service.discover(),0)
        rows=self.service.public_status()['queue']
        self.assertEqual(len(rows),2)
        self.assertTrue(all(row['approved'] and row['origin_path']=='Owned/episode.mp4' for row in rows))

    def test_license_attribution_is_not_truncated_by_caption_limit(self):
        self.prepare()
        self.service.source_auth.update(self.auth_id,name='Licensed',scope='folder',path='Owned',rights_basis='licensed',reference='Attribution required',authorized_by='Owner',authorized_date='2020-01-01',auto_publish=True)
        self.service.set_caption('x'*2200)
        text=self.service._caption(self._row(self.service.public_status()['queue'][0]['id']))
        self.assertEqual(len(text),2200)
        self.assertTrue(text.endswith('Attribution required'))

    def test_newly_added_mode_defaults_manual_and_auto_off(self):
        status=self.service.public_status()
        self.assertEqual(status['settings']['publishing_mode'],'manual')
        self.assertFalse(status['settings']['auto_enabled'])

    def test_upgrade_keeps_legacy_sessions_and_disables_automation(self):
        self.service.discover()
        ids=[row['id'] for row in self.service.public_status()['queue']]
        with self.service._db() as db:
            db.execute("UPDATE publishing_clips SET state='uploaded',approved=1,rights_confirmed=1,meta_video_id='1339337228190643',finalization_authorized=1,manual_requested=1 WHERE id=?",(ids[0],))
            db.execute("UPDATE publishing_clips SET state='failed',meta_video_id='1529627788998029' WHERE id=?",(ids[1],))
            db.execute('UPDATE publishing_settings SET auto_enabled=1')
            db.execute('ALTER TABLE publishing_settings DROP COLUMN publishing_mode')
        restarted=PublishingService(self.base,client=self.client,vault=self.vault,probe=media_probe,renderer=media_renderer,now=lambda:self.clock[0])
        status=restarted.public_status()
        self.assertFalse(status['settings']['auto_enabled'])
        self.assertEqual(status['settings']['publishing_mode'],'manual')
        self.assertEqual([(r['state'],r['meta_video_id']) for r in status['queue']],[('uploaded','1339337228190643'),('failed','1529627788998029')])
        self.assertTrue(status['queue'][0]['queue_hold'])
        self.assertFalse(restarted.run_once())
        self.assertEqual(self.client.starts,0)

    def test_revoke_after_transfer_prevents_finalization(self):
        self.prepare()
        original_upload=self.client.upload_reel
        def interrupted(token,url,path,progress):
            result=original_upload(token,url,path,progress)
            # Simulate a revoke committed while an upload request was in flight.
            self.service.source_auth.revoke(self.auth_id)
            return result
        self.client.upload_reel=interrupted
        self.clock[0]+=901
        self.service.run_once()
        self.assertEqual(self.client.uploads,1)
        self.assertEqual(self.client.finishes,0)
        self.assertEqual(self.service.public_status()['queue'][0]['meta_video_id'],'video-123')

    def test_concurrent_revocation_blocks_next_outbound_step(self):
        self.prepare(); self.clock[0]+=901
        entered=threading.Event(); release=threading.Event(); failures=[]
        upload=self.client.upload_reel
        def delayed(*args):
            result=upload(*args); entered.set()
            if not release.wait(10): raise RuntimeError('test timed out')
            return result
        self.client.upload_reel=delayed
        worker=threading.Thread(target=lambda: self.service.run_once())
        def revoke():
            try: self.service.change_source(self.auth_id,revoke=True)
            except Exception as error: failures.append(error)
        worker.start()
        self.assertTrue(entered.wait(10))
        revoker=threading.Thread(target=revoke); revoker.start()
        for _ in range(100):
            if self.service.source_auth.list()[0]['revoked_at']: break
            time.sleep(.02)
        self.assertTrue(self.service.source_auth.list()[0]['revoked_at'])
        release.set(); worker.join(15); revoker.join(15)
        self.assertFalse(worker.is_alive() or revoker.is_alive())
        self.assertEqual(failures,[])
        self.assertEqual((self.client.starts,self.client.uploads,self.client.finishes),(1,1,0))


if __name__ == '__main__': unittest.main()
