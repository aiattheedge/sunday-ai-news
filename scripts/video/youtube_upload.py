"""Upload a rendered video to YouTube with the Data API v3.

Usage:
    python3 scripts/video/youtube_upload.py --date 2026-11-29 --video DIR/claude-code-latest-2026-11-29.mp4 \
        [--captions DIR/captions.srt] [--out DIR/youtube.json] [--dry-run]
    python3 scripts/video/youtube_upload.py --date 2026-11-29 --dry-run     # check the metadata only

Metadata comes from video/youtube-YYYY-MM-DD.json:
    {"title": "...", "description": "...", "tags": ["..."],
     "category_id": "28", "publish_at": "2026-12-13T01:00:00Z"}

The video is always uploaded private, marked as altered or synthetic content
(status.containsSyntheticMedia) and not made for kids. YouTube keeps every upload
from an API project that has not passed its compliance audit private, so
publish_at is only sent when YOUTUBE_AUDITED=true.

Environment (not needed for --dry-run):
    YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN   repo secrets
    YOUTUBE_AUDITED                                                   "true" after the audit passes
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
CAPTIONS_URL = "https://www.googleapis.com/upload/youtube/v3/captions"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DISCLOSURE_RE = re.compile(r"\bai-generated\b|\bai twin\b|\bdigital twin\b", re.I)
CHUNK = 8 * 1024 * 1024
DEFAULT_CATEGORY = "28"  # Science & Technology


class UploadError(Exception):
    pass


def now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def metadata_path(date: str) -> str:
    return os.path.join(REPO_ROOT, "video", f"youtube-{date}.json")


def tags_length(tags) -> int:
    """YouTube counts a tag with a space as if it were quoted, plus a comma between tags."""
    return sum(len(t) + (2 if " " in t else 0) for t in tags) + max(len(tags) - 1, 0)


def load_metadata(path: str) -> dict:
    if not os.path.isfile(path):
        raise UploadError(f"No YouTube metadata file {os.path.relpath(path, REPO_ROOT)}")
    with open(path, encoding="utf-8") as f:
        meta = json.load(f)
    title = str(meta.get("title", "")).strip()
    description = str(meta.get("description", "")).strip()
    tags = [str(t).strip() for t in meta.get("tags", []) if str(t).strip()]
    category = str(meta.get("category_id", DEFAULT_CATEGORY))
    if not 1 <= len(title) <= 100:
        raise UploadError("title must be 1 to 100 characters")
    if not description or len(description.encode("utf-8")) > 5000:
        raise UploadError("description must be 1 to 5000 bytes")
    for name, value in (("title", title), ("description", description), *(("tag", t) for t in tags)):
        if "<" in value or ">" in value:
            raise UploadError(f"{name} must not contain < or >")
    if not DISCLOSURE_RE.search(description[:300]):
        raise UploadError("description must say the video is AI-generated within its first 300 characters")
    if tags_length(tags) > 500:
        raise UploadError("tags must total 500 characters or fewer")
    if not category.isdigit():
        raise UploadError("category_id must be a number")
    publish_at = meta.get("publish_at")
    if publish_at:
        try:
            when = datetime.datetime.strptime(publish_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            raise UploadError("publish_at must look like 2026-12-13T01:00:00Z") from None
        if when <= now_utc():
            raise UploadError("publish_at must be in the future")
    return {"title": title, "description": description, "tags": tags,
            "category_id": category, "publish_at": publish_at or None}


def video_body(meta: dict, audited: bool) -> dict:
    status = {"privacyStatus": "private", "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True}
    if audited and meta["publish_at"]:
        status["publishAt"] = meta["publish_at"]
    return {
        "snippet": {"title": meta["title"], "description": meta["description"], "tags": meta["tags"],
                    "categoryId": meta["category_id"], "defaultLanguage": "en", "defaultAudioLanguage": "en"},
        "status": status,
    }


def request(url, *, method="GET", headers=None, data=None, attempts=4):
    """Send a request; retry 429, 5xx and network errors. Returns (status, headers, body bytes)."""
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            body = e.read()
            if e.code == 308:  # resumable upload: chunk accepted, more to send
                return 308, e.headers, body
            if (e.code == 429 or e.code >= 500) and attempt < attempts:
                time.sleep(5 * attempt)
                continue
            raise UploadError(f"{method} {url.split('?')[0]} failed: HTTP {e.code} {body[:500]!r}") from None
        except urllib.error.URLError as e:
            if attempt < attempts:
                time.sleep(5 * attempt)
                continue
            raise UploadError(f"{method} {url.split('?')[0]} failed: {e.reason}") from None


def access_token(env=os.environ) -> str:
    missing = [k for k in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN") if not env.get(k)]
    if missing:
        raise UploadError("Missing secrets: " + ", ".join(missing))
    form = urllib.parse.urlencode({"grant_type": "refresh_token", "client_id": env["YOUTUBE_CLIENT_ID"],
                                   "client_secret": env["YOUTUBE_CLIENT_SECRET"],
                                   "refresh_token": env["YOUTUBE_REFRESH_TOKEN"]}).encode()
    _, _, body = request(TOKEN_URL, method="POST", data=form,
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
    return json.loads(body)["access_token"]


def upload_video(token: str, path: str, body: dict) -> dict:
    size = os.path.getsize(path)
    query = urllib.parse.urlencode({"uploadType": "resumable", "part": "snippet,status"})
    _, headers, _ = request(f"{UPLOAD_URL}?{query}", method="POST", data=json.dumps(body).encode(), headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)})
    session = headers.get("Location")
    if not session:
        raise UploadError("YouTube did not return an upload session")
    offset = 0
    with open(path, "rb") as f:
        while True:
            f.seek(offset)
            chunk = f.read(CHUNK)
            end = offset + len(chunk) - 1
            status, headers, resp = request(session, method="PUT", data=chunk, headers={
                "Authorization": f"Bearer {token}", "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {offset}-{end}/{size}"})
            if status in (200, 201):
                return json.loads(resp)
            rng = headers.get("Range")  # e.g. "bytes=0-8388607"
            offset = int(rng.split("-")[1]) + 1 if rng else 0


def upload_captions(token: str, video_id: str, path: str) -> str:
    boundary = uuid.uuid4().hex
    meta = {"snippet": {"videoId": video_id, "language": "en", "name": "English", "isDraft": False}}
    with open(path, "rb") as f:
        srt = f.read()
    data = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n"
            f"--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n").encode() + srt + \
        f"\r\n--{boundary}--\r\n".encode()
    query = urllib.parse.urlencode({"uploadType": "multipart", "part": "snippet"})
    _, _, resp = request(f"{CAPTIONS_URL}?{query}", method="POST", data=data, headers={
        "Authorization": f"Bearer {token}", "Content-Type": f"multipart/related; boundary={boundary}"})
    return json.loads(resp)["id"]


def run(args, env=os.environ, out=print) -> dict:
    if not DATE_RE.match(args.date):
        raise UploadError("--date must be YYYY-MM-DD")
    meta = load_metadata(args.metadata or metadata_path(args.date))
    if not args.video and not args.dry_run:
        raise UploadError("--video is required to upload")
    for p in [f for f in (args.video, args.captions) if f]:
        if not os.path.isfile(p):
            raise UploadError(f"Missing file {p}")
    audited = env.get("YOUTUBE_AUDITED", "").lower() == "true"
    body = video_body(meta, audited)
    out(f"Title: {meta['title']}")
    out(f"Tags: {', '.join(meta['tags']) or '(none)'}")
    out(f"Privacy: private, AI-altered content declared"
        + (f", scheduled for {meta['publish_at']}" if "publishAt" in body["status"] else ""))
    if args.dry_run:
        out("Dry run: nothing uploaded.")
        return {"dry_run": True}
    token = access_token(env)
    video = upload_video(token, args.video, body)
    video_id = video["id"]
    result = {"video_id": video_id, "url": f"https://youtu.be/{video_id}", "privacy": "private",
              "publish_at": body["status"].get("publishAt"),
              "uploaded_at": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")}
    out(f"Uploaded {result['url']} (private)")
    if args.captions:
        try:
            result["caption_id"] = upload_captions(token, video_id, args.captions)
            out("Captions added")
        except UploadError as e:  # the video is up; say so rather than fail the run
            out(f"::warning::Captions not added: {e}")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
    return result


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--date", required=True)
    p.add_argument("--video", help="the MP4; optional with --dry-run, which then checks the metadata only")
    p.add_argument("--captions")
    p.add_argument("--metadata", help="defaults to video/youtube-DATE.json")
    p.add_argument("--out", help="write the result (video id and URL) here")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    try:
        run(args)
    except UploadError as e:
        print(f"::error::{e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
