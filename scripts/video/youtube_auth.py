"""One-time sign-in that gets the YouTube refresh token for the upload step. Run it on your own computer.

    python3 scripts/video/youtube_auth.py client_secret.json | gh secret set YOUTUBE_REFRESH_TOKEN -R aiattheedge/sunday-ai-news

client_secret.json is the "Desktop app" OAuth client downloaded from Google Cloud. With --prompt in
its place, the script asks for the client ID and secret instead (the secret isn't shown), for when
they're kept in a password manager rather than a file:

    python3 scripts/video/youtube_auth.py --prompt | gh secret set SOMD_YOUTUBE_REFRESH_TOKEN -R aiattheedge/sunday-ai-news
 The script opens
Google's consent page in your browser (pick the AI At The Edge channel), catches the reply on
127.0.0.1, and writes only the refresh token to stdout, so it goes straight into the repo secret and
never shows on screen. Everything else goes to stderr. Stdlib only.
"""
import base64
import getpass
import hashlib
import http.server
import json
import secrets
import sys
import urllib.parse
import urllib.request
import webbrowser

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
# force-ssl covers uploads and captions; youtube.upload alone cannot add captions.
SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def load_client(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    client = data.get("installed")
    if not client:
        raise SystemExit("Expected a Desktop app OAuth client (an \"installed\" block) in " + path)
    return client


def prompt_client() -> dict:
    """Client ID and secret typed in the terminal (pasted from a password manager); the secret isn't echoed."""
    sys.stderr.write("OAuth client ID: ")
    sys.stderr.flush()
    client_id = sys.stdin.readline().strip()
    client_secret = getpass.getpass("OAuth client secret (hidden): ").strip()
    if not client_id.endswith(".apps.googleusercontent.com") or not client_secret:
        raise SystemExit("That doesn't look like a Google OAuth client ID and secret.")
    return {"client_id": client_id, "client_secret": client_secret}


def main(argv) -> int:
    if len(argv) != 2:
        log(__doc__)
        return 2
    client = prompt_client() if argv[1] == "--prompt" else load_client(argv[1])
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] == state:
                result.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab and go back to the terminal.")

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{server.server_port}"
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    log("Opening Google sign-in. If no browser opens, visit:\n" + url)
    webbrowser.open(url)
    while "code" not in result and "error" not in result:
        server.handle_request()
    if "error" in result:
        log("Google returned: " + result["error"])
        return 1
    form = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": result["code"], "redirect_uri": redirect,
        "client_id": client["client_id"], "client_secret": client["client_secret"],
        "code_verifier": verifier}).encode()
    with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=form)) as resp:
        tokens = json.load(resp)
    if "refresh_token" not in tokens:
        log("No refresh token came back. Remove the app's access at myaccount.google.com/permissions and run again.")
        return 1
    sys.stdout.write(tokens["refresh_token"])
    log("Refresh token written to stdout.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
