"""Tests for the weekly long-form Short. Never calls YouTube."""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts", "video"))

import long_form_short as lfs  # noqa: E402


def srt(cues):
    return "\n".join(f"{n}\n{lfs._stamp(a)} --> {lfs._stamp(b)}\n{t}\n" for n, (a, b, t) in enumerate(cues, 1))


def release(tag, *names):
    return {"tag_name": tag, "assets": [{"name": n} for n in names]}


CUES = [(0, 5, "Hook line."), (5, 12, "Quick note: this is an AI-generated video."), (12, 20, "Intro here."),
        (20, 30, "First idea starts here"), (30, 40, "and ends here."), (40, 52, "Second point."),
        (52, 62, "Third point."), (62, 80, "A long tail sentence."), (80, 95, "Sign-off.")]


class Window(unittest.TestCase):
    def test_parse_round_trip(self):
        self.assertEqual(lfs.parse_srt(srt(CUES))[3], (20.0, 30.0, "First idea starts here"))

    def test_window_is_whole_sentences_after_the_opening(self):
        start, end = lfs.pick_window(CUES, 100.0)
        self.assertEqual((start, end), (20, 52))

    def test_window_never_reaches_the_end_card(self):
        self.assertIsNone(lfs.pick_window(CUES[:4] + [(30, 96, "Ends in the card.")], 100.0))

    def test_window_captions_start_at_zero(self):
        text = lfs.window_srt(CUES, 20, 52)
        self.assertTrue(text.startswith("1\n00:00:00,000 --> 00:00:10,000\nFirst idea"))


class Pick(unittest.TestCase):
    def test_newest_without_a_short_and_skips_tests(self):
        rels = [release("2026-11-29", "captions.srt", "claude-code-latest-2026-11-29.mp4", "short.json"),
                release("2026-11-18", "captions.srt", "claude-code-latest-2026-11-18.mp4"),
                release("slide-renders", "x.png"),
                release("2026-10-31", "captions.srt", "claude-code-latest-2026-10-31.mp4")]
        self.assertEqual(lfs.pick_release(rels), "2026-11-18")
        self.assertEqual(lfs.pick_release(rels[2:]), "")   # 2026-10-31 is a TEST render

    def test_metadata_never_spells_the_brand_wrong_or_names_an_employer(self):
        meta = lfs.metadata("2026-11-29", "Claude Ship, and the wait for human approval")
        self.assertIn("Side Of My Desk™", meta["description"])
        self.assertIn("AI-generated", meta["description"])
        self.assertNotIn("Travelers", meta["description"] + meta["title"])


class Upload(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        video = os.path.join(self.tmp, "v.mp4")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=8",
                        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "100", "-c:v", "libx264",
                        "-preset", "ultrafast", "-c:a", "aac", "-shortest", video], check=True)
        caps = os.path.join(self.tmp, "c.srt")
        with open(caps, "w") as f:
            f.write(srt(CUES))
        self.args = mock.Mock(date="2026-11-29", video=video, captions=caps, out=os.path.join(self.tmp, "out"),
                              upload=True)

    def test_vertical_cut_and_no_upload_without_the_sign_in(self):
        with mock.patch.object(lfs.yt, "upload_video") as up:
            record = lfs.run(self.args, env={}, out=lambda *_: None)
        up.assert_not_called()
        self.assertFalse(record["uploaded"])
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=width,height", "-of", "csv=p=0",
                                os.path.join(self.args.out, "short-2026-11-29.mp4")],
                               capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(probe, "1080,1920")

    def test_never_uploads_to_another_channel(self):
        env = {"SOMD_YOUTUBE_REFRESH_TOKEN": "t", "YOUTUBE_CLIENT_ID": "i", "YOUTUBE_CLIENT_SECRET": "s"}
        with mock.patch.object(lfs.yt, "access_token", return_value="tok"), \
                mock.patch.object(lfs, "channel_handle", return_value="@aiattheedge"), \
                mock.patch.object(lfs.yt, "upload_video") as up:
            record = lfs.run(self.args, env=env, out=lambda *_: None)
        up.assert_not_called()
        self.assertFalse(record["uploaded"])

    def test_uploads_private_to_side_of_my_desk(self):
        env = {"SOMD_YOUTUBE_REFRESH_TOKEN": "t", "YOUTUBE_CLIENT_ID": "i", "YOUTUBE_CLIENT_SECRET": "s",
               "YOUTUBE_REFRESH_TOKEN": "aiattheedge-token"}
        with mock.patch.object(lfs.yt, "access_token", return_value="tok") as tok, \
                mock.patch.object(lfs, "channel_handle", return_value="@sideofmydesk"), \
                mock.patch.object(lfs.yt, "upload_video", return_value={"id": "abc"}) as up, \
                mock.patch.object(lfs.yt, "upload_captions", return_value="cap"):
            record = lfs.run(self.args, env=env, out=lambda *_: None)
        self.assertTrue(record["uploaded"])
        self.assertEqual(tok.call_args[0][0]["YOUTUBE_REFRESH_TOKEN"], "t")   # the SOMD sign-in, not @aiattheedge's
        self.assertEqual(up.call_args[0][2]["status"]["privacyStatus"], "private")


if __name__ == "__main__":
    unittest.main()
