"""Posts posts.csv to X, one at a time, with random gaps. Standard library only.

python scheduler.py check     validate posts.csv
python scheduler.py preview   show upcoming posts with sample times (posts nothing)
python scheduler.py login     connect your X account (opens a browser)
python scheduler.py run       start posting for real
python scheduler.py status    show progress
"""
import base64, csv, hashlib, http.server, json, os, random, re, secrets, socket
import sys, time, unicodedata, urllib.error, urllib.parse, urllib.request, webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from time import sleep as pause

HERE = Path(__file__).resolve().parent
POSTS, STATE, TOKENS, ENV = (HERE / n for n in ("posts.csv", "state.json", "tokens.json", ".env"))
API = "https://api.x.com/2"
AUTHORIZE = "https://x.com/i/oauth2/authorize"
REDIRECT = "http://127.0.0.1:8765/callback"
SCOPES = "tweet.read tweet.write users.read offline.access"
LOCK_PORT = 8766

MIN_GAP, MAX_GAP = 23, 37   # minutes between posts
DAILY_CAP = 48              # max in any 24 hours; X reportedly allows unverified accounts 50
DAY = 86400


class Stop(Exception):
    """A problem that needs a person."""


class NotSent(Exception):
    """The request definitely did not reach X, so retrying is safe."""


def load(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    for attempt in range(50):            # Windows antivirus can lock the file for a moment
        try:
            return os.replace(tmp, path)
        except PermissionError:
            pause(0.1)
    raise Stop(f"Windows would not let me save {path.name}. Close anything using it and run again.")


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}", flush=True)


# ---------- posts ----------

def weight(text):
    # Conservative: anything outside basic Latin counts as 2, as X does for emoji and CJK.
    return sum(1 if ord(c) < 0x1100 else 2 for c in unicodedata.normalize("NFC", text))


def read_posts():
    with POSTS.open(encoding="utf-8-sig", newline="") as f:
        posts = [{k: (v or "").strip() for k, v in row.items() if k} for row in csv.DictReader(f)]
    errors, ids, texts = [], set(), set()
    for p in posts:
        text = p["text"]
        key = re.sub(r"\W+", "", text.lower())
        if not p["id"] or p["id"] in ids:
            errors.append(f"id {p['id']!r}: missing or repeated id")
        if not text or weight(text) > 280:
            errors.append(f"post {p['id']}: length {weight(text)} (must be 1-280)")
        if key in texts:
            errors.append(f"post {p['id']}: duplicate text")
        if re.search(r"https?://|\b[\w-]+\.[a-z]{2,}\b", text, re.I):
            errors.append(f"post {p['id']}: looks like a link (X charges far more for those)")
        if re.search(r"@\w|\$[A-Za-z]", text):
            errors.append(f"post {p['id']}: contains an @mention or $cashtag")
        ids.add(p["id"])
        texts.add(key)
    if errors:
        raise Stop("Fix posts.csv first:\n  " + "\n  ".join(errors))
    return posts


def new_state():
    return load(STATE, {"done": {}, "times": [], "next_at": 0})


def pending(posts, state):
    return [p for p in posts if p["id"] not in state["done"]]


# ---------- X API ----------

def http_call(url, *, form=None, body=None, headers=None):
    """Returns (status, json, headers). Raises NotSent or OSError on network trouble."""
    headers = dict(headers or {})
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    headers["User-Agent"] = "post-scheduler/1.0"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=30) as r:
            status, raw, head = r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        status, raw, head = e.code, e.read(), e.headers
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.gaierror, ConnectionRefusedError)):
            raise NotSent(str(e.reason)) from e
        raise
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}, head


def client():
    env = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("\"'")
    if not env.get("X_CLIENT_ID"):
        raise Stop("Copy .env.example to .env and add your X_CLIENT_ID (and secret) first.")
    return env["X_CLIENT_ID"], env.get("X_CLIENT_SECRET", "")


def token_request(form):
    cid, secret = client()
    headers = {}
    if secret:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{cid}:{secret}".encode()).decode()
    else:
        form = {**form, "client_id": cid}
    status, data, _ = http_call(f"{API}/oauth2/token", form=form, headers=headers)
    if status >= 500 or status == 429:
        raise OSError(f"X login server returned {status}")
    if status != 200 or "access_token" not in data:
        why = data.get("error_description") or data.get("detail") or data.get("error") or ""
        raise Stop(f"X refused the login ({status}) {why}\nRun: python scheduler.py login")
    old = load(TOKENS, {})
    # Refresh tokens work once, so the new one is written to disk immediately.
    save(TOKENS, {"access_token": data["access_token"],
                  "refresh_token": data.get("refresh_token", old.get("refresh_token")),
                  "expires_at": time.time() + data.get("expires_in", 7200)})
    return data["access_token"]


def access_token(force=False):
    t = load(TOKENS, None)
    if not t:
        raise Stop("Not connected yet. Run: python scheduler.py login")
    if not force and t["expires_at"] - time.time() > 300:
        return t["access_token"]
    if not t.get("refresh_token"):
        raise Stop("Login expired. Run: python scheduler.py login")
    return token_request({"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})


def cmd_login():
    cid, _ = client()
    verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(24)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    url = AUTHORIZE + "?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": cid, "redirect_uri": REDIRECT, "scope": SCOPES,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    }, quote_via=urllib.parse.quote)
    got = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parts = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
            ok = parts.path == "/callback" and secrets.compare_digest(q.get("state", ""), state)
            if ok:
                got.update(q)
            self.send_response(200 if ok else 400)
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab." if ok else b"Unexpected request.")

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 8765), Handler) as server:
        server.timeout = 5
        print("Opening X in your browser. If nothing opens, visit:\n" + url)
        webbrowser.open(url)
        deadline = time.time() + 300
        while not got and time.time() < deadline:
            server.handle_request()
    if "code" not in got:
        raise Stop(f"Login did not finish: {got.get('error', 'timed out after 5 minutes')}")
    token = token_request({"grant_type": "authorization_code", "code": got["code"],
                           "redirect_uri": REDIRECT, "code_verifier": verifier})
    status, data, _ = http_call(f"{API}/users/me", headers={"Authorization": f"Bearer {token}"})
    name = data.get("data", {}).get("username")
    print(f"Connected as @{name}. Posts will go to this account." if name
          else f"Connected, but X would not confirm the username (status {status}).")


def send(post, token):
    key = hashlib.sha256(f"{post['id']}:{post['text']}".encode()).hexdigest()
    return http_call(f"{API}/tweets", body={"text": post["text"]},
                     headers={"Authorization": f"Bearer {token}", "Idempotency-Key": key})


# ---------- running ----------

def next_gap():
    return random.uniform(MIN_GAP, MAX_GAP) * 60


def wait_until(ts):
    # Short sleeps, so a laptop waking from sleep notices the time quickly.
    while (left := ts - time.time()) > 0:
        time.sleep(min(left, 30))


def cap_wait(state, now):
    """Earliest time another post fits under DAILY_CAP."""
    recent = sorted(t for t in state["times"] if t > now - DAY)
    return recent[-DAILY_CAP] + DAY if len(recent) >= DAILY_CAP else now


def finish(state, post, result, **extra):
    state["done"][post["id"]] = {"result": result, "at": f"{datetime.now():%Y-%m-%d %H:%M}", **extra}
    if result in ("posted", "unknown"):
        state["times"] = [t for t in state["times"] if t > time.time() - DAY] + [time.time()]
    state["next_at"] = time.time() + next_gap()
    save(STATE, state)


def cmd_run():
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
    except OSError:
        raise Stop("The scheduler is already running in another window.")
    posts = read_posts()
    state = new_state()
    for d in state["done"].values():
        if d["result"] == "sending":     # stopped mid-request: may be live, so never resend
            d["result"] = "unknown"
    save(STATE, state)
    client()
    if not TOKENS.exists():
        raise Stop("Not connected yet. Run: python scheduler.py login")
    log(f"{len(pending(posts, state))} posts to go. Press Ctrl+C to stop; it resumes where it left off.")
    limited = 0
    while todo := pending(posts, state):
        due = max(state["next_at"], cap_wait(state, time.time()))
        if due > time.time():
            log(f"Next post at {datetime.fromtimestamp(due):%d %b %H:%M}")
            wait_until(due)
        post = todo[0]
        try:
            token = access_token()
        except OSError as e:
            log(f"Can't reach X to renew the login ({e}). Trying again in 5 minutes.")
            time.sleep(300)
            continue
        except NotSent as e:
            log(f"No connection ({e}). Trying again in 5 minutes.")
            time.sleep(300)
            continue

        state["done"][post["id"]] = {"result": "sending"}
        save(STATE, state)
        try:
            status, data, head = send(post, token)
            if status == 401:
                status, data, head = send(post, access_token(force=True))
        except NotSent as e:
            del state["done"][post["id"]]
            save(STATE, state)
            log(f"No connection ({e}). Trying again in 5 minutes.")
            time.sleep(300)
            continue
        except Stop:
            del state["done"][post["id"]]
            save(STATE, state)
            raise
        except OSError as e:
            finish(state, post, "unknown")
            log(f"Post {post['id']}: connection dropped ({e}). It may be live, so it won't be resent.")
            continue

        detail = str(data.get("detail") or data.get("title") or "")
        if status in (200, 201):
            limited = 0
            finish(state, post, "posted", x_id=data.get("data", {}).get("id"))
            log(f"Posted {post['id']}: {post['text'][:70]}")
        elif status >= 500:
            finish(state, post, "unknown")
            log(f"Post {post['id']}: X returned {status}. It may be live, so it won't be resent.")
        elif status == 403 and "duplicate" in detail.lower():
            finish(state, post, "skipped", why=detail)
            log(f"Post {post['id']}: X says it's a duplicate. Skipped.")
        else:
            del state["done"][post["id"]]
            limited += status == 429
            if status == 429 and limited < 3:
                try:
                    asked = int(head.get("retry-after") or 0)
                except ValueError:
                    asked = 0
                state["next_at"] = time.time() + max(asked, 3600)
                save(STATE, state)
                log("X says slow down. Waiting at least an hour.")
                continue
            save(STATE, state)
            hint = {401: "Run login again.", 402: "Check your credits at console.x.com.",
                    403: "Check your app's permissions and whether your account is limited.",
                    429: "Limited three times in a row. Wait a day before restarting."}.get(status, "")
            raise Stop(f"X refused post {post['id']} (status {status}). {detail} {hint}")
    log("All posts are done.")


def cmd_check():
    print(f"{len(read_posts())} posts, all valid.")


def cmd_preview():
    todo = pending(read_posts(), new_state())
    t = datetime.now()
    for i, p in enumerate(todo):
        if i < 20:
            print(f"{t:%a %d %b %H:%M}  [{p['topic']}] {p['text']}")
        t += timedelta(seconds=next_gap())
    print(f"\n{len(todo)} posts to go, finishing around {t:%d %b} if this runs non-stop. "
          "Times are samples. Nothing was posted.")


def cmd_status():
    posts, state = read_posts(), new_state()
    counts = {}
    for d in state["done"].values():
        counts[d["result"]] = counts.get(d["result"], 0) + 1
    print(f"Done: {counts or 'none yet'}. To go: {len(pending(posts, state))}.")
    if state["next_at"]:
        print(f"Next due: {datetime.fromtimestamp(state['next_at']):%d %b %H:%M}")


if __name__ == "__main__":
    commands = {"check": cmd_check, "preview": cmd_preview, "login": cmd_login,
                "run": cmd_run, "status": cmd_status}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    try:
        commands[sys.argv[1]]()
    except Stop as e:
        sys.exit(f"\n{e}")
    except KeyboardInterrupt:
        sys.exit("\nStopped. Run it again to continue.")
