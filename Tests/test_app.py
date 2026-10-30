import io
import os
import re
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch


TEST_DATA = tempfile.TemporaryDirectory(prefix="cartoon-clipper-tests-")
os.environ["CARTOON_CLIPPER_BASE"] = TEST_DATA.name

from UI.app import _normalize_settings, app, TrustedProxyProto  # noqa: E402


class CartoonClipperAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=True)
        cls.client = app.test_client()
        cls.base = Path(TEST_DATA.name)

    @classmethod
    def tearDownClass(cls):
        TEST_DATA.cleanup()

    def test_settings_and_bulk_upload(self):
        settings = {
            "exclude_theme": False,
            "exclude_credits": True,
            "clip_length": 75,
            "vertical_render": True,
            "output_width": 720,
            "output_height": 1280,
            "bulk_naming": True,
            "series_name": "Test Series",
            "season_number": 2,
            "starting_episode": 7,
        }
        response = self.client.put("/api/settings", json=settings)
        self.assertEqual(response.status_code, 200)

        response = self.client.post(
            "/api/upload",
            data={
                **{key: str(value).lower() if isinstance(value, bool) else str(value) for key, value in settings.items()},
                "files": [
                    (io.BytesIO(b"video-one"), "episode 1.mkv"),
                    (io.BytesIO(b"video-two"), "episode 2.mp4"),
                ],
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            [item["name"] for item in response.json["added"]],
            ["Test Series - S02E07.mkv", "Test Series - S02E08.mp4"],
        )
        self.assertEqual(
            (self.base / "Status/Test Series - S02E07.mkv.job").read_text(),
            "exclude_theme=0\nexclude_credits=1\nclip_length=75\n"
            "vertical_render=1\noutput_width=720\noutput_height=1280\n"
            "profile_id=\nprofile_name=\nepisode_override=\n"
            "opening_mode=disabled\nopening_start=\nopening_end=\n"
            "credits_mode=automatic\ncredits_start=\ncredits_final_duration=\n",
        )

    def test_profiles_include_chalkzone_sample_and_reject_invalid_ranges(self):
        response = self.client.get("/api/profiles")
        self.assertEqual(response.status_code, 200)
        chalkzone = next(profile for profile in response.json["profiles"] if profile["name"] == "ChalkZone")
        self.assertEqual(chalkzone["series_match"], "ChalkZone")
        self.assertEqual(chalkzone["opening"], {"mode": "manual", "start": 0.0, "end": 45.0})

        chalkzone["opening"] = {"mode": "manual", "start": 45, "end": 10}
        response = self.client.put("/api/profiles", json={"version": 1, "profiles": [chalkzone]})
        self.assertEqual(response.status_code, 400)
        self.assertIn("later", response.json["error"])

    def test_review_approval_writes_manual_job_options(self):
        source = self.base / "Input/Review Episode.mkv"
        source.write_bytes(b"synthetic-placeholder")
        (self.base / "Status/Review Episode.mkv.status").write_text(
            "state=review\n"
            "stage=Trim timing needs review\n"
            "suggested_opening_start=1.25\n"
            "suggested_opening_end=42.5\n"
            "suggested_credits_start=1190\n"
        )
        (self.base / "Status/Review Episode.mkv.job").write_text("clip_length=120\n")

        with patch("UI.app.shutil.which", return_value=None):
            response = self.client.post(
                "/api/jobs/Review%20Episode.mkv/trim-review",
                json={"opening_start": 1.5, "opening_end": 43, "credits_start": 1188},
            )
        self.assertEqual(response.status_code, 200)
        job = (self.base / "Status/Review Episode.mkv.job").read_text()
        self.assertIn("opening_mode=manual\n", job)
        self.assertIn("opening_start=1.5\n", job)
        self.assertIn("opening_end=43\n", job)
        self.assertIn("credits_mode=manual_start\n", job)
        self.assertIn("credits_start=1188\n", job)
        status = (self.base / "Status/Review Episode.mkv.status").read_text()
        self.assertIn("state=queued\n", status)

    def test_v1_settings_are_preserved_and_new_options_get_defaults(self):
        settings = _normalize_settings(
            {
                "exclude_theme": False,
                "exclude_credits": False,
                "clip_length": 90,
                "bulk_naming": False,
                "series_name": "",
                "season_number": 1,
                "starting_episode": 1,
            }
        )
        self.assertFalse(settings["exclude_theme"])
        self.assertFalse(settings["exclude_credits"])
        self.assertEqual(settings["clip_length"], 90)
        self.assertTrue(settings["vertical_render"])
        self.assertEqual(settings["output_width"], 1080)
        self.assertEqual(settings["output_height"], 1920)

        defaults = _normalize_settings({})
        self.assertEqual(defaults["clip_length"], 90)
        self.assertTrue(defaults["vertical_render"])

    def test_resolution_is_bounded_and_even(self):
        settings = _normalize_settings({"output_width": 721, "output_height": 99999})
        self.assertEqual(settings["output_width"], 720)
        self.assertEqual(settings["output_height"], 7680)

    def test_reel_limit_setting_is_bounded_and_exposed_without_enabling_uploads(self):
        headers = {"X-Cartoon-Clipper": "dashboard"}
        payload = {"auto_enabled": False, "paused": False, "frequency_seconds": 3600, "reel_max_seconds": 90}
        response = self.client.put('/api/facebook/settings', json=payload, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['settings']['reel_max_seconds'], 90)
        self.assertFalse(response.json['settings']['auto_enabled'])
        payload['reel_max_seconds'] = 91
        self.assertEqual(self.client.put('/api/facebook/settings', json=payload, headers=headers).status_code, 400)
        payload['reel_max_seconds'] = 60
        self.assertEqual(self.client.put('/api/facebook/settings', json=payload, headers=headers).status_code, 200)

    def test_theme_reference_and_health(self):
        audio = io.BytesIO()
        with wave.open(audio, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(16000)
            handle.writeframes(b"\x00\x00" * 1600)
        audio.seek(0)

        response = self.client.post(
            "/api/theme-reference",
            data={"reference": (audio, "theme.wav")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json["reference"]["installed"])

        (self.base / "Status/watcher.heartbeat").write_text("ok")
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["ok"])

    def test_dashboard_control_ids_are_unique(self):
        page = self.client.get("/").get_data(as_text=True)
        ids = re.findall(r'\bid="([^"]+)"', page)
        self.assertEqual(len(ids), len(set(ids)))
        for expected in (
            "exclude-theme",
            "exclude-credits",
            "vertical-render",
            "output-width",
            "output-height",
            "profile-select",
            "profile-opening-mode",
            "profile-credits-mode",
            "override-list",
            "bulk-naming",
            "series-name",
            "facebook-token",
            "facebook-connect",
            "facebook-auto",
            "facebook-frequency",
            "facebook-reel-limit",
            "facebook-queue",
            "facebook-history",
        ):
            self.assertIn(expected, ids)

    def test_facebook_connection_api_never_returns_submitted_token(self):
        token = "secret-facebook-page-token-that-must-not-leak"

        class FakeFacebook:
            def connect(self, supplied, page_id=""):
                self.supplied = supplied
                return {
                    "connection": {
                        "connected": True,
                        "state": "connected",
                        "page_name": "Test Page",
                        "page_id": "123456789012345",
                        "token_expires_at": None,
                        "expiration_known": False,
                        "error": "",
                    },
                    "settings": {"auto_enabled": False, "paused": False, "frequency_seconds": 3600, "next_scheduled_at": None},
                    "counts": {"waiting": 0, "approval": 0, "published": 0, "failed": 0},
                    "current": None,
                    "queue": [],
                    "history": [],
                }

        fake = FakeFacebook()
        with patch("UI.app.FACEBOOK", fake):
            response = self.client.post("/api/facebook/connect", json={"token": token}, headers={"X-Cartoon-Clipper": "dashboard"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(fake.supplied, token)
        self.assertNotIn(token, response.get_data(as_text=True))

    def test_facebook_controls_reject_cross_site_and_insecure_token_entry(self):
        self.assertEqual(self.client.post('/api/facebook/disconnect').status_code, 403)
        headers = {'X-Cartoon-Clipper': 'dashboard', 'Origin': 'https://other.example'}
        self.assertEqual(self.client.post('/api/facebook/disconnect', headers=headers).status_code, 403)
        response = self.client.post('/api/facebook/connect', headers={'X-Cartoon-Clipper': 'dashboard'}, json={'token': 'secret'}, environ_overrides={'REMOTE_ADDR': '10.0.0.10'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get('/api/facebook').headers['Cache-Control'], 'no-store')

    def test_session_status_is_read_only_and_resume_requires_dashboard_header(self):
        class FakeFacebook:
            def check_session(self, clip_id):
                return {'video_id': str(clip_id), 'uploading': 'complete', 'processing': 'not_started', 'publishing': 'not_started'}
            def resume_uploaded(self, clip_id):
                return {'resumed': clip_id}
        with patch('UI.app.FACEBOOK', FakeFacebook()):
            response = self.client.get('/api/facebook/clips/25/session')
            self.assertEqual(response.json['uploading'], 'complete')
            self.assertEqual(self.client.post('/api/facebook/clips/25/resume-upload').status_code, 403)
            self.assertEqual(self.client.post('/api/facebook/clips/25/resume-upload', headers={'X-Cartoon-Clipper': 'dashboard'}).json['resumed'], 25)

    def test_source_management_and_mode_through_dashboard_api(self):
        folder=self.base/'Input'/'Personal'
        folder.mkdir(exist_ok=True)
        headers={'X-Cartoon-Clipper':'dashboard'}
        data={'name':'Personal videos','scope':'folder','path':'Personal','rights_basis':'original','reference':'Owner recordings','authorized_by':'Owner','authorized_date':'2020-01-01','auto_publish':True,'recursive':True}
        self.assertEqual(self.client.post('/api/sources',json=data).status_code,403)
        response=self.client.post('/api/sources',json=data,headers=headers)
        self.assertEqual(response.status_code,201)
        ident=response.json['id']
        self.assertEqual(self.client.get('/api/sources').json['sources'][0]['name'],'Personal videos')
        response=self.client.put('/api/facebook/mode',json={'mode':'approved_sources'},headers=headers)
        self.assertEqual(response.json['settings']['publishing_mode'],'approved_sources')
        self.assertFalse(response.json['settings']['auto_enabled'])
        self.assertEqual(self.client.post(f'/api/sources/{ident}/controls',json={'enabled':False,'auto_publish':True},headers=headers).status_code,200)
        self.assertEqual(self.client.post(f'/api/sources/{ident}/revoke',headers=headers).status_code,200)
        self.assertTrue(self.client.get('/api/sources').json['sources'][0]['revoked_at'])

    def test_sensitive_controls_block_direct_lan_access(self):
        response=self.client.post('/api/sources',json={},headers={'X-Cartoon-Clipper':'dashboard'},environ_overrides={'REMOTE_ADDR':'10.0.0.50'})
        self.assertEqual(response.status_code,403)

    def test_forwarded_https_requires_explicit_trusted_proxy(self):
        with patch.dict(os.environ, {'CARTOON_CLIPPER_TRUST_PROXY':'1','CARTOON_CLIPPER_TRUSTED_PROXY_CIDRS':'10.100.0.3/32'}):
            headers={'X-Forwarded-Proto':'https','X-Forwarded-For':'127.0.0.1','X-Forwarded-Host':'clipper.example.test'}
            for path in ('/api/sources','/api/facebook','/api/facebook/clips/99/session'):
                self.assertEqual(self.client.get(path,headers=headers,environ_overrides={'REMOTE_ADDR':'10.100.0.4'}).status_code,403)
                self.assertEqual(self.client.get(path,headers=headers,environ_overrides={'REMOTE_ADDR':'10.100.0.4','wsgi.url_scheme':'https'}).status_code,403)
            for path in ('/api/sources','/api/facebook'):
                self.assertEqual(self.client.get(path,headers=headers,environ_overrides={'REMOTE_ADDR':'10.100.0.3'}).status_code,200)
            for proto in ('http','https, http','', 'https,https'):
                self.assertEqual(self.client.get('/api/sources',headers={'X-Forwarded-Proto':proto},environ_overrides={'REMOTE_ADDR':'10.100.0.3'}).status_code,403)

    def test_trusted_proxy_does_not_rewrite_peer_or_host(self):
        from werkzeug.test import EnvironBuilder
        from werkzeug.wrappers import Response
        import json
        def inspect(environ, start_response):
            body=json.dumps({'peer':environ['REMOTE_ADDR'],'original':environ['cartoon_clipper.original_peer'], 'scheme':environ['wsgi.url_scheme'], 'host':environ['HTTP_HOST'], 'trusted':environ['cartoon_clipper.trusted_proxy_https']}).encode()
            start_response('200 OK',[('Content-Type','application/json')]); return [body]
        with patch.dict(os.environ, {'CARTOON_CLIPPER_TRUST_PROXY':'1','CARTOON_CLIPPER_TRUSTED_PROXY_CIDRS':'10.100.0.3/32'}):
            for peer,expected_scheme,expected_trusted in [('10.100.0.3','https',True),('10.100.0.4','http',False),('127.0.0.1','http',False)]:
                env=EnvironBuilder(path='/',base_url='http://real.example',headers={'X-Forwarded-Proto':'https','X-Forwarded-For':'127.0.0.1','X-Forwarded-Host':'evil.example','X-Forwarded-Port':'443'}).get_environ()
                env['REMOTE_ADDR']=peer
                result=Response.from_app(TrustedProxyProto(inspect),env).get_json()
                self.assertEqual(result,{'peer':peer,'original':peer,'scheme':expected_scheme,'host':'real.example','trusted':expected_trusted})

    def test_sensitive_requests_require_enabled_exact_proxy_and_same_origin(self):
        class FakeFacebook:
            def set_publishing_mode(self, mode): return {'mode':mode}
        common={'Host':'clipper.example.test','X-Forwarded-Proto':'https','X-Forwarded-For':'127.0.0.1','X-Forwarded-Host':'evil.example'}
        with patch('UI.app.FACEBOOK',FakeFacebook()), patch.dict(os.environ, {'CARTOON_CLIPPER_TRUST_PROXY':'1','CARTOON_CLIPPER_TRUSTED_PROXY_CIDRS':'10.100.0.3/32'}):
            peer={'REMOTE_ADDR':'10.100.0.3'}
            self.assertEqual(self.client.put('/api/facebook/mode',json={'mode':'manual'},headers=common,environ_overrides=peer).status_code,403)
            headers={**common,'X-Cartoon-Clipper':'dashboard','Origin':'https://evil.example'}
            self.assertEqual(self.client.put('/api/facebook/mode',json={'mode':'manual'},headers=headers,environ_overrides=peer).status_code,403)
            headers['Origin']='https://clipper.example.test'
            self.assertEqual(self.client.put('/api/facebook/mode',json={'mode':'manual'},headers=headers,environ_overrides=peer).status_code,200)
            self.assertEqual(self.client.put('/api/facebook/mode',json={'mode':'manual'},headers=headers,environ_overrides={'REMOTE_ADDR':'10.100.0.4'}).status_code,403)
        with patch.dict(os.environ, {'CARTOON_CLIPPER_TRUST_PROXY':'0','CARTOON_CLIPPER_TRUSTED_PROXY_CIDRS':'10.100.0.3/32'}):
            self.assertEqual(self.client.get('/api/sources',headers=common,environ_overrides={'REMOTE_ADDR':'10.100.0.3'}).status_code,403)
        with patch.dict(os.environ, {'CARTOON_CLIPPER_TRUST_PROXY':'1','CARTOON_CLIPPER_TRUSTED_PROXY_CIDRS':'bad-cidr'}):
            self.assertEqual(self.client.get('/api/sources',headers=common,environ_overrides={'REMOTE_ADDR':'10.100.0.3'}).status_code,403)
        self.assertEqual(self.client.get('/api/sources',environ_overrides={'REMOTE_ADDR':'127.0.0.1'}).status_code,200)


if __name__ == "__main__":
    unittest.main()
