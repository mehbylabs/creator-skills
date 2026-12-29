"""Offline contract tests. Run with python3 scripts/test_deftrouter.py."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared/scripts"))
import connect
import creator as c


TASK = "task_" + "a" * 32
ROOT = "https://api.deftrouter.com/v1/videos"
MP4 = b"\0\0\0\x14ftypisom"


class VideoTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.image = root / "frame.png"
        self.image.write_bytes(b"first")
        self.args = SimpleNamespace(prompt="  夜景 café 🎬 " * 300, duration=7, ratio="9:16", resolution="720p",
                                    out=root / "clip.mp4", start=str(self.image), end=None, ref=[], model=None,
                                    timeout=600, profile=None, provider=None)
        env = patch.dict(os.environ, {"DEFTROUTER_API_KEY": "fixture"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_detection_and_connection_check(self):
        self.assertTrue(c.detect_one("deftrouter", {})["available"])
        self.assertFalse(c.detect_one("deftrouter", {"disabled": ["deftrouter"]})["available"])
        with patch.object(connect.urllib.request, "urlopen") as get:
            get.return_value.__enter__.return_value.status = 200
            self.assertEqual(connect.verify("deftrouter")["status"], "ok")
            request = get.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.deftrouter.com/v1/balance")
            self.assertEqual(request.get_header("Authorization"), "Bearer fixture")
            self.assertNotIn("Authorization", request.headers)
        del os.environ["DEFTROUTER_API_KEY"]
        self.assertFalse(c.detect_one("deftrouter", {})["available"])

    def test_an_ambient_key_does_not_add_a_paid_fallback(self):
        status = [dict(id=pid, available=pid == "deftrouter", reason="offline") for pid in c.PROVIDERS]
        with patch.object(c, "detect", return_value=status):
            for profile in ("quality", "cost"):
                self.assertFalse(c.plan({}, "video", set(), profile=profile)["order"])
                self.assertFalse(c.plan({"order": {"video": None}}, "video", set(), profile=profile)["order"])
                explicit = c.plan({}, "video", set(), profile=profile, only="deftrouter")
                configured = c.plan({"order": {"video": ["deftrouter"]}}, "video", set(), profile=profile)
                self.assertEqual(explicit["order"][0]["id"], "deftrouter")
                self.assertEqual(configured["order"], explicit["order"])

    def test_frames_and_transient_status_read(self):
        self.args.end = self.args.start
        results = [{"id": TASK}, c.ProviderError("transient", "503"), {"status": "queued"},
                   {"status": "completed", "url": "https://example.invalid"}, MP4]
        with patch.object(c, "_send", side_effect=results) as send, patch.object(c.time, "sleep"):
            path, model = c.vid_deftrouter(self.args, {})
        self.assertEqual(path.read_bytes(), MP4)
        self.assertEqual(model, "seedance-2.0-fast")
        calls = [call.args[0] for call in send.call_args_list]
        self.assertEqual([(req.get_method(), req.full_url) for req in calls],
                         [("POST", ROOT)] + [("GET", ROOT + "/" + TASK)] * 3 + [("GET", ROOT + "/" + TASK + "/content")])
        self.assertTrue(all(req.get_header("Authorization") == "Bearer fixture" for req in calls))
        self.assertEqual(json.loads(calls[0].data), {
            "model": model, "seconds": 7, "resolution": "720p", "aspect_ratio": "9:16", "generate_audio": False,
            "prompt": self.args.prompt, "first_frame": "Zmlyc3Q=", "last_frame": "Zmlyc3Q=",
        })

    def test_reference_and_model_override(self):
        self.args.start, self.args.ref = None, [str(self.image)]
        self.args.ratio, self.args.resolution, self.args.model = "1:1", "1080p", "seedance-2.0"
        with patch.object(c, "_send", side_effect=[{"id": TASK}, {"status": "completed"}, MP4]) as send:
            c.vid_deftrouter(self.args, {})
        body = json.loads(send.call_args_list[0].args[0].data)
        self.assertEqual(body["image_urls"], ["Zmlyc3Q="])
        self.assertEqual(body["model"], self.args.model)
        self.assertEqual(body["aspect_ratio"], "1:1")
        self.assertNotIn("first_frame", body)

    def test_incompatible_options_do_not_submit(self):
        with patch.object(c, "_send") as send:
            self.args.ref = [str(self.image)]
            with self.assertRaises(c.ProviderError):
                c.vid_deftrouter(self.args, {})
            self.args.ref, self.args.resolution = [], "1080p"
            with self.assertRaises(c.ProviderError):
                c.vid_deftrouter(self.args, {})
            send.assert_not_called()

    def test_definitive_key_rejection_allows_existing_fallback(self):
        with patch.object(c, "_send", side_effect=c.ProviderError("auth", "HTTP 401: rejected")):
            with self.assertRaises(c.ProviderError) as err:
                c.vid_deftrouter(self.args, {})
        self.assertEqual(err.exception.kind, "auth")

    def test_no_second_order_or_browser_fallback_after_possible_submission(self):
        plan = {"order": [{"id": pid, "manual": False} for pid in ("deftrouter", "google-api")], "skipped": []}
        cases = [
            ([TimeoutError()], 1),
            ([c.ProviderError("quota", "HTTP 503: quota lookup unavailable")], 1),
            ([{"id": TASK}, {"status": "completed"}, b"invalid"], 1),
            ([{"id": TASK}, {"status": "failed", "error": "content policy"}], 4),
        ]
        for responses, code in cases:
            output = io.StringIO()
            with patch.object(c, "plan", return_value=plan), patch.object(c, "_send", side_effect=responses) as send, \
                    patch.dict(c.ADAPTERS["video"], {"google-api": self.fail}), redirect_stdout(output):
                self.assertEqual(c.run_task("video", self.args, {}), code)
            result = json.loads(output.getvalue())
            self.assertEqual(len(result["attempts"]), 1)
            self.assertEqual(sum(call.args[0].get_method() == "POST" for call in send.call_args_list), 1)
            if len(responses) == 3:
                self.assertIn(TASK, result["detail"])


if __name__ == "__main__":
    unittest.main()
