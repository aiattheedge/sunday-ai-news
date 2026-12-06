"""Tests for the YouTube upload step. Runs against a local fake of Google's endpoints; never calls YouTube."""
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts", "video"))

import youtube_upload as yt  # noqa: E402

GOOD = {"title": "Claude Code Latest, Dec 13", "description": "This video is AI-generated from my own script.\nMore.",
        "tags": ["claude code", "ai"], "category_id": "28"}


def write(tmp, data, name="youtube-2026-12-13.json"):
    path = os.path.join(tmp, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return path


class Metadata(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_good(self):
        meta = yt.load_metadata(write(self.tmp, GOOD))
        self.assertEqual(meta["tags"], ["claude code", "ai"])
        self.assertIsNone(meta["publish_at"])

    def test_rejects(self):
        cases = [
            {**GOOD, "title": ""},
            {**GOOD, "title": "x" * 101},
            {**GOOD, "title": "a <b>"},
            {**GOOD, "description": "No disclosure here."},
            {**GOOD, "description": "x" * 400 + " AI-generated"},
            {**GOOD, "tags": ["x" * 250, "y" * 250]},
            {**GOOD, "category_id": "tech"},
            {**GOOD, "publish_at": "next sunday"},
            {**GOOD, "publish_at": "2020-01-01T00:00:00Z"},
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(yt.UploadError):
                yt.load_metadata(write(self.tmp, case))

    def test_missing_file(self):
        with self.assertRaises(yt.UploadError):
            yt.load_metadata(os.path.join(self.tmp, "nope.json"))

    def test_tags_length_counts_quotes_and_commas(self):
        self.assertEqual(yt.tags_length(["a b", "c"]), 5 + 1 + 1)

    def test_body_private_and_synthetic(self):
        meta = yt.load_metadata(write(self.tmp, {**GOOD, "publish_at": "2099-01-01T00:00:00Z"}))
        body = yt.video_body(meta, audited=False)
        self.assertEqual(body["status"], {"privacyStatus": "private", "selfDeclaredMadeForKids": False,
                                          "containsSyntheticMedia": True})
        self.assertEqual(yt.video_body(meta, audited=True)["status"]["publishAt"], "2099-01-01T00:00:00Z")


class FakeGoogle(http.server.BaseHTTPRequestHandler):
    received = []

    def log_message(self, *a):
        pass

    def _body(self):
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def _json(self, code, data, headers=()):
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        payload = json.dumps(data).encode() if data is not None else b""
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        body = self._body()
        if self.path.startswith("/token"):
            self._json(200, {"access_token": "AT"})
        elif self.path.startswith("/upload/videos"):
            FakeGoogle.received.append(("meta", json.loads(body), self.headers["X-Upload-Content-Length"]))
            port = self.server.server_port
            self._json(200, None, [("Location", f"http://127.0.0.1:{port}/session")])
        elif self.path.startswith("/upload/captions"):
            FakeGoogle.received.append(("captions", body))
            self._json(200, {"id": "CAP1"})

    def do_PUT(self):
        body = self._body()
        rng = self.headers["Content-Range"]  # bytes a-b/total
        start, rest = rng.split(" ")[1].split("-")
        end, total = rest.split("/")
        FakeGoogle.received.append(("chunk", int(start), len(body)))
        if int(end) + 1 < int(total):
            self._json(308, None, [("Range", f"bytes=0-{end}")])
        else:
            self._json(200, {"id": "VID123"})


class Upload(unittest.TestCase):
    def setUp(self):
        FakeGoogle.received = []
        self.server = http.server.HTTPServer(("127.0.0.1", 0), FakeGoogle)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.server.server_port}"
        patches = [mock.patch.object(yt, "TOKEN_URL", base + "/token"),
                   mock.patch.object(yt, "UPLOAD_URL", base + "/upload/videos"),
                   mock.patch.object(yt, "CAPTIONS_URL", base + "/upload/captions"),
                   mock.patch.object(yt, "CHUNK", 256 * 1024)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.tmp = tempfile.mkdtemp()
        self.video = os.path.join(self.tmp, "v.mp4")
        with open(self.video, "wb") as f:
            f.write(os.urandom(600 * 1024))
        self.srt = os.path.join(self.tmp, "c.srt")
        with open(self.srt, "w") as f:
            f.write("1\n00:00:00,000 --> 00:00:01,000\nHi\n")
        self.meta = write(self.tmp, GOOD)
        self.env = {"YOUTUBE_CLIENT_ID": "c", "YOUTUBE_CLIENT_SECRET": "s", "YOUTUBE_REFRESH_TOKEN": "r"}

    def args(self, **kw):
        a = dict(date="2026-12-13", video=self.video, captions=self.srt, metadata=self.meta,
                 out=os.path.join(self.tmp, "youtube.json"), dry_run=False)
        a.update(kw)
        return mock.Mock(**a)

    def test_dry_run_calls_nothing(self):
        result = yt.run(self.args(dry_run=True), env={}, out=lambda *_: None)
        self.assertEqual(result, {"dry_run": True})
        self.assertEqual(FakeGoogle.received, [])

    def test_upload_in_chunks_then_captions(self):
        result = yt.run(self.args(), env=self.env, out=lambda *_: None)
        self.assertEqual(result["video_id"], "VID123")
        self.assertEqual(result["caption_id"], "CAP1")
        kinds = [r[0] for r in FakeGoogle.received]
        self.assertEqual(kinds, ["meta", "chunk", "chunk", "chunk", "captions"])
        self.assertEqual([r[1] for r in FakeGoogle.received if r[0] == "chunk"], [0, 262144, 524288])
        meta = FakeGoogle.received[0][1]
        self.assertEqual(meta["status"]["privacyStatus"], "private")
        self.assertTrue(meta["status"]["containsSyntheticMedia"])
        with open(os.path.join(self.tmp, "youtube.json")) as f:
            self.assertEqual(json.load(f)["url"], "https://youtu.be/VID123")

    def test_dry_run_without_video_checks_metadata(self):
        result = yt.run(self.args(dry_run=True, video=None, captions=None), env={}, out=lambda *_: None)
        self.assertEqual(result, {"dry_run": True})

    def test_upload_needs_video(self):
        with self.assertRaises(yt.UploadError):
            yt.run(self.args(video=None), env=self.env, out=lambda *_: None)

    def test_needs_secrets(self):
        with self.assertRaises(yt.UploadError):
            yt.run(self.args(), env={}, out=lambda *_: None)

    def test_bad_date(self):
        with self.assertRaises(yt.UploadError):
            yt.run(self.args(date="Dec 13"), env=self.env, out=lambda *_: None)


if __name__ == "__main__":
    unittest.main()
