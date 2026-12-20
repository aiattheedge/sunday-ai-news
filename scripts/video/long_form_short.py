"""Weekly Short cut from a finished long-form video, uploaded private to Side Of My Desk(TM).

Usage:
    python3 scripts/video/long_form_short.py --pick                       # print the release to use, or nothing
    python3 scripts/video/long_form_short.py --date 2026-11-29 --video V.mp4 --captions captions.srt \
        --out DIR [--upload]

How it picks: the newest issue release that has a rendered video and captions, no short.json yet,
and a script that isn't a TEST render. In a week with no new video that is simply the next older
one, so every long-form video gets its Short in turn. short.json on the release marks it done.

How it cuts: from the captions, the first run of whole sentences lasting MIN to MAX seconds that
starts after the opening (so it doesn't open on the disclosure line) and ends before the end card.
The 16:9 video is fit to a 1080x1920 frame over a blurred, enlarged copy of itself, so nothing is
cropped (the burned-in captions and AI label stay visible).

Upload: only with the Side Of My Desk(TM) sign-in (SOMD_YOUTUBE_REFRESH_TOKEN, same OAuth client as
YOUTUBE_CLIENT_ID/SECRET), and only when that sign-in's channel handle is CHANNEL. Always private,
marked as altered or synthetic content. Without the sign-in the Short is still made.
Ian split the Shorts by channel on Dec 20, 2026: these belong on @sideofmydesk, never @aiattheedge.
Stdlib only, plus ffmpeg.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(__file__))
import youtube_upload as yt  # noqa: E402

REPO_ROOT = yt.REPO_ROOT
CHANNEL = "@sideofmydesk"
MIN_SECONDS, MAX_SECONDS = 30.0, 58.0
SKIP_START_SECONDS = 15.0        # past the hook and the AI disclosure line
END_CARD_SECONDS = 5.0           # every render ends on a 5 second end card
SENTENCE_END = re.compile(r"[.!?][\"')\]]*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
API = "https://www.googleapis.com/youtube/v3"
TAGS = ["Claude Code", "AI agents", "software engineering", "AI for developers", "Side Of My Desk", "Shorts"]


# --- picking the video ----------------------------------------------------------------------------

def script_title(date: str) -> str:
    """The title from video/script-DATE.md's front matter, or '' when there is none."""
    path = os.path.join(REPO_ROOT, "video", f"script-{date}.md")
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"^---\s*\n(.*?)\n---", text, re.S)
    if not m:
        return ""
    for line in m.group(1).splitlines():
        if line.lower().startswith("title:"):
            return line.split(":", 1)[1].strip()
    return ""


def pick_release(releases: list[dict]) -> str:
    """Newest issue release with a video and captions, no short.json yet, not a TEST render."""
    dated = sorted((r for r in releases if DATE_RE.match(r.get("tag_name", ""))), key=lambda r: r["tag_name"],
                   reverse=True)
    for release in dated:
        names = {a["name"] for a in release.get("assets", [])}
        date = release["tag_name"]
        if "short.json" in names or "captions.srt" not in names or f"claude-code-latest-{date}.mp4" not in names:
            continue
        if script_title(date).upper().startswith("TEST"):
            continue
        return date
    return ""


# --- captions and the window ----------------------------------------------------------------------

def parse_srt(text: str) -> list[tuple[float, float, str]]:
    cues = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [l for l in block.strip().splitlines() if l.strip()]
        stamp = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if stamp is None:
            continue
        a, b = (part.strip() for part in lines[stamp].split("-->"))
        cues.append((_seconds(a), _seconds(b), " ".join(lines[stamp + 1:]).strip()))
    return cues


def _seconds(stamp: str) -> float:
    h, m, rest = stamp.replace(",", ".").split(":")
    return int(h) * 3600 + int(m) * 60 + float(rest)


def _stamp(seconds: float) -> str:
    ms = max(0, round(seconds * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def pick_window(cues, duration: float, lo: float = MIN_SECONDS, hi: float = MAX_SECONDS):
    """(start, end) of the first run of whole sentences lasting lo to hi seconds, after the opening
    and before the end card; None when there is none."""
    last_end = duration - END_CARD_SECONDS
    starts = [i for i, c in enumerate(cues)
              if c[0] >= SKIP_START_SECONDS and (i == 0 or SENTENCE_END.search(cues[i - 1][2]))]
    for i in starts:
        for j in range(i, len(cues)):
            length = cues[j][1] - cues[i][0]
            if length > hi or cues[j][1] > last_end:
                break
            if length >= lo and SENTENCE_END.search(cues[j][2]):
                return cues[i][0], cues[j][1]
    return None


def window_srt(cues, start: float, end: float) -> str:
    inside = [c for c in cues if c[0] >= start - 0.01 and c[1] <= end + 0.01]
    return "\n".join(f"{n}\n{_stamp(a - start)} --> {_stamp(b - start)}\n{t}\n" for n, (a, b, t) in enumerate(inside, 1))


# --- the cut --------------------------------------------------------------------------------------

def duration_of(path: str) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
                         check=True, capture_output=True, text=True).stdout
    return float(json.loads(out)["format"]["duration"])


def cut_vertical(video: str, start: float, end: float, output: str) -> str:
    """The window, fit to 1080x1920 over a blurred, enlarged copy of itself, with a short audio fade."""
    length = end - start
    graph = ("[0:v]split=2[bg][fg];"
             "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=24:2,"
             "eq=brightness=-0.12[bgb];"
             "[fg]scale=1080:-2[fgs];"
             "[bgb][fgs]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v]")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", video,
                    "-filter_complex", graph, "-map", "[v]", "-map", "0:a?",
                    "-af", f"afade=t=out:st={max(length - 0.4, 0):.3f}:d=0.4",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-r", "30",
                    "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", output], check=True)
    return output


# --- metadata and upload --------------------------------------------------------------------------

def metadata(date: str, title: str) -> dict:
    title = (title or f"Claude Code Latest, {date}").strip()
    if len(title) > 100:
        title = title[:99].rsplit(" ", 1)[0] + "…"
    description = "\n".join([
        f"{title}: a clip from my longer video on this.",
        "",
        "This video is AI-generated from my own script, presented by my HeyGen digital twin.",
        "",
        "Side Of My Desk™ builds business automation and websites with AI.",
        "Get the weekly email, free every Sunday: https://side-of-my-desk.kit.com/df7eef8a14",
        "",
        "#Shorts #ClaudeCode #AI",
    ])
    return {"title": title.replace("<", "").replace(">", ""), "description": description, "tags": TAGS,
            "category_id": yt.DEFAULT_CATEGORY}


def channel_handle(token: str) -> str:
    _, _, body = yt.request(f"{API}/channels?{urllib.parse.urlencode({'part': 'snippet', 'mine': 'true'})}",
                            headers={"Authorization": f"Bearer {token}"})
    items = json.loads(body).get("items", [])
    return str(items[0]["snippet"].get("customUrl", "")).lower() if items else ""


def somd_token(env=os.environ) -> str:
    """An access token from the Side Of My Desk(TM) sign-in; never the @aiattheedge one."""
    if not env.get("SOMD_YOUTUBE_REFRESH_TOKEN"):
        raise yt.UploadError("Missing secrets: SOMD_YOUTUBE_REFRESH_TOKEN")
    return yt.access_token({**env, "YOUTUBE_REFRESH_TOKEN": env["SOMD_YOUTUBE_REFRESH_TOKEN"]})


def run(args, env=os.environ, out=print) -> dict:
    with open(args.captions, encoding="utf-8") as f:
        cues = parse_srt(f.read())
    window = pick_window(cues, duration_of(args.video))
    if window is None:
        raise SystemExit(f"No {MIN_SECONDS:.0f} to {MAX_SECONDS:.0f} second run of whole sentences in {args.date}")
    start, end = window
    os.makedirs(args.out, exist_ok=True)
    short = cut_vertical(args.video, start, end, os.path.join(args.out, f"short-{args.date}.mp4"))
    srt = os.path.join(args.out, f"short-{args.date}.srt")
    with open(srt, "w", encoding="utf-8") as f:
        f.write(window_srt(cues, start, end))
    meta = metadata(args.date, script_title(args.date))
    record = {"date": args.date, "start": round(start, 2), "end": round(end, 2), "title": meta["title"],
              "channel": CHANNEL, "uploaded": False}
    out(f"Short: {meta['title']} ({end - start:.0f} s from {start:.0f} s)")
    if args.upload:
        try:
            token = somd_token(env)
        except yt.UploadError as exc:
            out(f"Not uploaded: no {CHANNEL} sign-in yet ({exc})")
            token = ""
        if token:
            handle = channel_handle(token)
            if handle != CHANNEL:
                out(f"Not uploaded: the sign-in is for {handle or 'another channel'}, not {CHANNEL}")
            else:
                body = yt.video_body({**meta, "publish_at": None}, audited=False)
                video = yt.upload_video(token, short, body)
                try:
                    yt.upload_captions(token, video["id"], srt)
                except yt.UploadError as exc:
                    out(f"Warning: captions not set: {exc}")
                record["uploaded"] = True
                out(f"Uploaded private to {CHANNEL}: https://youtu.be/{video['id']}")
    with open(os.path.join(args.out, "short.json"), "w", encoding="utf-8") as f:
        json.dump(record, f, indent=2)
    return record


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pick", action="store_true", help="print the release to use (reads RELEASES_JSON)")
    parser.add_argument("--date")
    parser.add_argument("--video")
    parser.add_argument("--captions")
    parser.add_argument("--out", default="short-out")
    parser.add_argument("--upload", action="store_true")
    args = parser.parse_args(argv)
    if args.pick:
        with open(os.environ["RELEASES_JSON"], encoding="utf-8") as f:
            print(pick_release(json.load(f)))
        return 0
    if not (args.date and args.video and args.captions):
        parser.error("--date, --video and --captions are needed")
    run(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
