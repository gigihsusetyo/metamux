#!/usr/bin/env python3
"""MetaMux 2.4 - a tiny, dependency-free, multi-account scheduler for Meta platforms.

v2.4 adds Threads carousels: a Threads job with 2-20 media publishes a
real carousel (child containers, then a CAROUSEL parent carrying the
caption) instead of posting only the first media. In a thread_posts
chain the carousel is the first post and the rest stay text replies.

v2.3 adds scenarios: one install can serve several publishing setups.
A scenario picks a source - the classic JSON-file queue ("queue", the
default when accounts.json defines no scenarios) or a Supabase table
("supabase_table", e.g. TNI Tangguh's tni_content: rows listed as antri,
claimed, published, then marked live) - plus its own queue folders and an
optional accounts allowlist, so a scenario can only publish through its
own brand's accounts. A per-scenario daemon lock guarantees two daemons
never publish for the same scenario at once (the double-post guard behind
Dino's TNI procedure point 2).

v2.2 adds Threads thread chains: a job with "thread_posts": [text, ...]
publishes the posts as a reply chain (reply_to_id), verifying each post
live after it lands, and a retry resumes the chain instead of duplicating
it. v2.1 completes the last roadmap item from the v1.x line: Facebook Page
Reels via the three-phase video_reels upload ("format": "reel", or any
single-video Page job). v2.0 added Stories: "format": "story" publishes a
single photo or video as
an Instagram Story (media_type STORIES) or a Facebook Page Story
(photo_stories / three-phase video_stories). v1.1 added Instagram Reels and
Threads video posts: a single video job is published as a Reel on Instagram
(auto-detected from the media URL, or forced with "format": "reel"), and as
a video post on Threads.

One JSON file per job, one folder-based queue, one daemon. MetaMux publishes
to Facebook Pages, Instagram and Threads through the *official* Meta Graph API
and Threads API - no browser automation, no unofficial endpoints.

Commands:
  init             create folders + a starter accounts.json from the example
  add <job.json>   enqueue a job file into queue/
  list [scenario]  show the queue (or the pending rows of a table scenario)
  run [scenario]   process the queue / table once
  loop [scenario]  daemon mode: process every 60 seconds
  check            verify every configured account token (no secrets printed)

The runner only executes jobs whose status is "approved" and whose
publish_at is due. Jobs with status "draft" are never touched - that gate is
the whole point: a human (or an AI orchestrator) proposes, a human approves,
the daemon publishes.

Targets are "<platform>:<account-alias>", e.g. "page:main", "ig:main",
"threads:main", where the alias is a key in accounts.json. One job can fan
out to several targets and several accounts at once - that's the mux.
"""
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
QUEUE = os.path.join(BASE, "queue")
DONE = os.path.join(BASE, "done")
FAILED = os.path.join(BASE, "failed")
LOGS = os.path.join(BASE, "logs")
LOCKS = os.path.join(BASE, "locks")
PUBLISH_LOG = os.path.join(LOGS, "publish.log")
CONFIG = os.path.join(BASE, "accounts.json")
CONFIG_EXAMPLE = os.path.join(BASE, "accounts.example.json")

GRAPH_API = "https://graph.facebook.com/v21.0"
THREADS_API = "https://graph.threads.net/v1.0"
MAX_ATTEMPTS = 2
TRANSIENT_BACKOFF_MIN = 15
RATE_LIMIT_CODES = {4, 17, 32, 613, 80004, 80005, 80006}


class JobError(Exception):
    """A normal job failure (counts toward attempts)."""


class TransientError(JobError):
    """Rate limit / temporary platform error: back off, don't count attempts."""


class ConfigError(JobError):
    """accounts.json is missing or incomplete."""


# ------------------------------------------------------------------ config

def resolve_secret(value):
    """A config value is either a literal or 'env:VAR_NAME'."""
    if isinstance(value, str) and value.startswith("env:"):
        return os.environ.get(value[4:], "")
    return value or ""


def load_config():
    if not os.path.exists(CONFIG):
        raise ConfigError(
            "accounts.json not found - run `python3 metamux.py init` first")
    with open(CONFIG, encoding="utf-8") as f:
        return json.load(f)


def load_accounts():
    data = load_config()
    accounts = data.get("accounts")
    if not isinstance(accounts, dict) or not accounts:
        raise ConfigError("accounts.json: 'accounts' must be a non-empty object")
    return accounts


DEFAULT_SCENARIO = {"name": "default", "source": "queue"}


def resolve_scenario(name=None):
    """A scenario profile from accounts.json ("scenarios"), or the default.

    No "scenarios" key means one implicit scenario: the plain JSON-file
    queue in queue/ - exactly how MetaMux has always run. A named scenario
    picks a source ("queue" or "supabase_table"), its own queue folders,
    and optionally an "accounts" allowlist so a scenario can only publish
    through its own brand's accounts. When scenarios exist, a bare
    `run`/`loop` refuses to guess and asks for one by name - silently
    publishing the wrong brand's queue is worse than stopping.
    """
    data = load_config()
    scenarios = data.get("scenarios") or {}
    if not isinstance(scenarios, dict):
        raise ConfigError("accounts.json: 'scenarios' must be an object")
    if name is None:
        if not scenarios:
            return dict(DEFAULT_SCENARIO)
        raise ConfigError("accounts.json defines scenarios - "
                          "pick one: " + ", ".join(sorted(scenarios)))
    raw = scenarios.get(name)
    if raw is None:
        raise ConfigError(
            f"unknown scenario: {name!r} (configured: "
            f"{', '.join(sorted(scenarios)) or 'none'})")
    if not isinstance(raw, dict):
        raise ConfigError(f"scenario {name!r} must be an object")
    sc = dict(DEFAULT_SCENARIO)
    sc.update(raw)
    sc["name"] = name
    source = sc.get("source", "queue")
    if source not in ("queue", "supabase_table"):
        raise ConfigError(f"scenario {name!r}: unknown source {source!r} "
                          f"(want 'queue' or 'supabase_table')")
    if source == "supabase_table" and not isinstance(sc.get("table"), dict):
        raise ConfigError(f"scenario {name!r}: a 'supabase_table' source "
                          f"needs a 'table' block")
    return sc


def scenario_dirs(scenario):
    """(queue, done, failed) folders for a scenario (queue source)."""
    def _dir(key, default):
        value = scenario.get(key)
        if not value:
            return default
        return value if os.path.isabs(value) else os.path.join(BASE, value)
    return (_dir("queue_dir", QUEUE), _dir("done_dir", DONE),
            _dir("failed_dir", FAILED))


def check_target_allowed(scenario, target):
    """A scenario with an "accounts" allowlist may only use those aliases."""
    allowed = scenario.get("accounts")
    if not allowed:
        return
    kind, _, alias = target.partition(":")
    if kind != "dryrun" and alias not in allowed:
        raise JobError(f"scenario {scenario['name']!r} may only use "
                       f"accounts {sorted(allowed)} - "
                       f"target {target!r} is not allowed")


def get_account(alias):
    accounts = load_accounts()
    acc = accounts.get(alias)
    if acc is None:
        raise ConfigError(f"unknown account alias: {alias!r} "
                          f"(configured: {', '.join(sorted(accounts))})")
    return acc


def account_token(acc, *fields):
    for field in fields:
        token = resolve_secret(acc.get(field, ""))
        if token:
            return token
    raise ConfigError(f"account is missing a token (tried: {', '.join(fields)})")


# ------------------------------------------------------------------ http

def _api_call(base, path, token, params=None, method="POST"):
    url = f"{base}/{path.lstrip('/')}"
    data = dict(params or {})
    data["access_token"] = token
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body if method == "POST" else None,
                                 method=method)
    if method == "GET":
        url = url + "?" + urllib.parse.urlencode(data)
        req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8"))
        except Exception:
            raise JobError(f"HTTP {e.code} calling {path}")
    except urllib.error.URLError as e:
        raise TransientError(f"network error calling {path}: {e.reason}")
    err = payload.get("error") if isinstance(payload, dict) else None
    if err:
        code = err.get("code")
        msg = err.get("message", "unknown API error")
        if code in RATE_LIMIT_CODES:
            raise TransientError(f"rate limited on {path} (code {code}): {msg}")
        raise JobError(f"API error on {path} (code {code}): {msg}")
    return payload


def graph(path, token, params=None, method="POST"):
    return _api_call(GRAPH_API, path, token, params, method)


def threads_api(path, token, params=None, method="POST"):
    return _api_call(THREADS_API, path, token, params, method)


def graph_upload_photo(page_id, token, file_path, published=True, caption=""):
    """Upload a local image file to a Page via multipart/form-data."""
    boundary = "----metamux" + uuid.uuid4().hex
    mime = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
    with open(file_path, "rb") as f:
        file_bytes = f.read()
    fields = {"access_token": token,
              "published": "true" if published else "false"}
    if caption:
        fields["caption"] = caption
    parts = []
    for name, value in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f"name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"source\"; "
        f"filename=\"{os.path.basename(file_path)}\"\r\n"
        f"Content-Type: {mime}\r\n\r\n".encode() + file_bytes + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    req = urllib.request.Request(
        f"{GRAPH_API}/{page_id}/photos", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8"))
        except Exception:
            raise JobError(f"HTTP {e.code} uploading photo to Page {page_id}")
    if isinstance(payload, dict) and payload.get("error"):
        raise JobError("photo upload failed: "
                       + str(payload["error"].get("message", payload["error"])))
    return payload


def fetch_media_bytes(item):
    """Raw bytes for a job media item: download a public URL, or read a file."""
    if is_url(item):
        req = urllib.request.Request(
            item, headers={"User-Agent": "metamux/2.1"})
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                return resp.read()
        except urllib.error.URLError as e:
            raise TransientError(f"could not download media {item}: {e.reason}")
    with open(item, "rb") as f:
        return f.read()


def rupload_binary(upload_url, token, data):
    """POST raw bytes to a Meta resumable-upload (rupload) URL, single chunk.

    Used by the Page video_stories flow. Very large videos may need chunked
    uploads; a single POST covers the file sizes Stories accept in practice.
    """
    req = urllib.request.Request(
        upload_url, data=data, method="POST",
        headers={"Authorization": f"OAuth {token}",
                 "file_offset": "0",
                 "Content-Type": "application/octet-stream"})
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        msg = ""
        try:
            msg = json.loads(e.read().decode("utf-8")) \
                      .get("error", {}).get("message", "")
        except Exception:
            pass
        raise JobError(f"video upload failed (HTTP {e.code}): {msg}")
    except urllib.error.URLError as e:
        raise TransientError(f"network error during video upload: {e.reason}")


# ------------------------------------------------------------------ queue util

def ensure_dirs(*dirs):
    for d in (dirs or (QUEUE, DONE, FAILED, LOGS)):
        os.makedirs(d, exist_ok=True)


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class ScenarioLock:
    """One daemon per scenario: a pid lock file, reclaimed when stale.

    Two daemons publishing for the same brand double-post - that is the
    failure Dino's TNI procedure guards against, so the guard lives in
    the code, not just in the procedure. A lock whose pid is dead (the
    host was replaced, the daemon crashed) is reclaimed; a lock whose
    pid is alive makes run_once() skip the round and loop() stop.
    """

    def __init__(self, name):
        self.name = name
        self.path = os.path.join(LOCKS, f".metamux-{name}.lock")
        self.fd = None

    def acquire(self):
        ensure_dirs(LOCKS)
        for _ in range(2):
            try:
                self.fd = os.open(self.path,
                                  os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, str(os.getpid()).encode())
                return True
            except FileExistsError:
                try:
                    with open(self.path, encoding="utf-8") as f:
                        pid = int(f.read().strip())
                except Exception:
                    pid = None
                if pid and _pid_alive(pid):
                    return False
                try:
                    os.remove(self.path)
                except FileNotFoundError:
                    pass
        return False

    def release(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
            try:
                os.remove(self.path)
            except FileNotFoundError:
                pass

    def __enter__(self):
        if not self.acquire():
            raise JobError(f"scenario {self.name!r} is already running "
                           f"(lock held by a live daemon)")
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def log(line):
    ensure_dirs()
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    with open(PUBLISH_LOG, "a", encoding="utf-8") as f:
        f.write(f"[{stamp}] {line}\n")


def parse_time(s):
    dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def load_job(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_job(path, job):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(job, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def is_url(value):
    return str(value).startswith(("http://", "https://"))


VIDEO_EXTS = (".mp4", ".mov", ".m4v")


def is_video_url(value):
    path = str(value).split("?")[0].split("#")[0].lower()
    return path.endswith(VIDEO_EXTS)


# ------------------------------------------------------------------ adapters

def publish_dryrun(job, alias=None):
    fake_id = f"dryrun-{job['id']}-{int(time.time())}"
    log(f"DRYRUN job={job['id']} -> {fake_id}")
    return fake_id


def _wait_video_ready(token, video_id, tries=36, delay=5):
    """Poll a Page video's processing status until Meta reports it ready."""
    for _ in range(tries):
        st = graph(video_id, token, {"fields": "status"}, method="GET")
        status = st.get("status") or {}
        vstatus = status.get("video_status")
        if vstatus is None or vstatus == "ready":
            return
        if vstatus == "error":
            raise JobError(f"video {video_id} processing finished with error")
        time.sleep(delay)
    raise JobError(f"video {video_id} not ready after {tries} checks")


def publish_page_reel(page_id, token, item, caption=""):
    """Facebook Page Reel: three-phase /video_reels upload.

    start -> upload the binary to the rupload host -> wait until Meta has
    processed the video -> finish with video_state=PUBLISHED. The caption
    becomes the Reel description. Media may be a public URL or a local file.
    """
    start = graph(f"{page_id}/video_reels", token, {"upload_phase": "start"})
    video_id, upload_url = start["video_id"], start["upload_url"]
    rupload_binary(upload_url, token, fetch_media_bytes(item))
    _wait_video_ready(token, video_id)
    params = {"upload_phase": "finish", "video_id": video_id,
              "video_state": "PUBLISHED"}
    if caption:
        params["description"] = caption
    out = graph(f"{page_id}/video_reels", token, params)
    return str(out.get("post_id") or out.get("id") or video_id)


def publish_page_story(page_id, token, media):
    """Facebook Page Story: exactly one photo or one video.

    Photo: upload unpublished, then promote via /photo_stories.
    Video: three-phase /video_stories (start -> rupload binary -> finish).
    The API attaches no caption and no interactive stickers to Stories.
    """
    if len(media) != 1:
        raise JobError("page story: exactly one media item per story job")
    item = str(media[0])
    if is_video_url(item):
        start = graph(f"{page_id}/video_stories", token,
                      {"upload_phase": "start"})
        video_id, upload_url = start["video_id"], start["upload_url"]
        rupload_binary(upload_url, token, fetch_media_bytes(item))
        out = graph(f"{page_id}/video_stories", token,
                    {"upload_phase": "finish", "video_id": video_id})
        return str(out.get("post_id") or out.get("id") or video_id)
    if is_url(item):
        up = graph(f"{page_id}/photos", token,
                   {"url": item, "published": "false"})
    else:
        up = graph_upload_photo(page_id, token, item, published=False)
    out = graph(f"{page_id}/photo_stories", token, {"photo_id": up["id"]})
    return str(out.get("post_id") or out.get("id") or up["id"])


def publish_page(job, alias):
    """Facebook Page: text/photo/multi-photo feed posts; a Reel for a single
    video (or "format": "reel"); a Story for "format": "story"."""
    acc = get_account(alias)
    page_id = acc.get("page_id")
    if not page_id:
        raise ConfigError(f"account {alias!r}: 'page_id' is not set")
    token = account_token(acc, "page_token", "graph_token")
    caption = job.get("caption", "")
    media = job.get("media", [])

    fmt = str(job.get("format", "")).lower()
    if fmt == "story":
        if not media:
            raise JobError("page story: a story job needs one photo or video")
        return publish_page_story(page_id, token, media)

    if fmt == "reel":
        if len(media) != 1:
            raise JobError("page reel: exactly one video per reel job")
        if not is_video_url(str(media[0])):
            raise JobError("page reel: media must be a video "
                           "(.mp4/.mov/.m4v), as a URL or a local file")
        return publish_page_reel(page_id, token, str(media[0]), caption)

    if len(media) == 1 and is_video_url(str(media[0])):
        # A lone video on a Page is a Reel - same convention as Instagram.
        return publish_page_reel(page_id, token, str(media[0]), caption)

    if not media:
        out = graph(f"{page_id}/feed", token, {"message": caption})
        return str(out["id"])

    if len(media) == 1:
        item = str(media[0])
        if is_url(item):
            out = graph(f"{page_id}/photos", token,
                        {"url": item, "caption": caption})
        else:
            out = graph_upload_photo(page_id, token, item,
                                     published=True, caption=caption)
        return str(out.get("post_id") or out["id"])

    # Multiple photos: upload unpublished, then attach them to one feed post.
    attached = []
    for item in media:
        item = str(item)
        if is_url(item):
            up = graph(f"{page_id}/photos", token,
                       {"url": item, "published": "false"})
        else:
            up = graph_upload_photo(page_id, token, item, published=False)
        attached.append(up["id"])
    params = {"message": caption}
    for i, media_id in enumerate(attached):
        params[f"attached_media[{i}]"] = json.dumps({"media_fbid": media_id})
    out = graph(f"{page_id}/feed", token, params)
    return str(out["id"])


def _wait_container(api_fn, token, container_id, status_field, ok="FINISHED",
                    tries=10, delay=3):
    for _ in range(tries):
        st = api_fn(container_id, token, {"fields": status_field}, method="GET")
        code = st.get(status_field)
        if code == ok:
            return
        if code == "ERROR":
            raise JobError(f"container {container_id} finished with ERROR")
        time.sleep(delay)
    raise JobError(f"container {container_id} not {ok} after {tries} checks")


def publish_ig(job, alias):
    """Instagram (professional account): image, carousel, Reel, or Story.

    Media must be public URLs - the Instagram Graph API does not accept
    local file uploads.
    """
    acc = get_account(alias)
    ig_id = acc.get("ig_business_id")
    if not ig_id:
        raise ConfigError(f"account {alias!r}: 'ig_business_id' is not set")
    token = account_token(acc, "graph_token", "ig_token")
    media = job.get("media", [])
    if not media:
        raise JobError("ig: a job needs at least one media URL")
    for item in media:
        if not is_url(item):
            raise JobError("ig: media must be public URLs "
                           "(the Graph API rejects local files): " + str(item))
    caption = job.get("caption", "")
    video = False
    fmt = str(job.get("format", "")).lower()
    if fmt == "story" and len(media) != 1:
        raise JobError("ig story: exactly one media item per story job")
    if len(media) == 1:
        item = str(media[0])
        if fmt == "story":
            # Stories take no caption via the API, and no stickers.
            if is_video_url(item):
                params = {"media_type": "STORIES", "video_url": item}
                video = True
            else:
                params = {"media_type": "STORIES", "image_url": item}
            container = graph(f"{ig_id}/media", token, params)
        elif fmt == "reel" or is_video_url(item):
            # The Graph API publishes single videos as Reels; there is no
            # separate feed-video type. "format": "reel" also covers video
            # URLs whose filename has no extension.
            container = graph(f"{ig_id}/media", token,
                              {"media_type": "REELS", "video_url": item,
                               "caption": caption, "share_to_feed": "true"})
            video = True
        else:
            container = graph(f"{ig_id}/media", token,
                              {"image_url": item, "caption": caption})
        creation_id = container["id"]
    else:
        children = []
        for item in media:
            if is_video_url(item):
                params = {"video_url": str(item), "is_carousel_item": "true"}
                video = True
            else:
                params = {"image_url": str(item), "is_carousel_item": "true"}
            child = graph(f"{ig_id}/media", token, params)
            children.append(child["id"])
        container = graph(f"{ig_id}/media", token,
                          {"media_type": "CAROUSEL",
                           "children": ",".join(children),
                           "caption": caption})
        creation_id = container["id"]
    if video:
        # Video containers process much longer than images.
        _wait_container(graph, token, creation_id, "status_code",
                        tries=60, delay=5)
    else:
        _wait_container(graph, token, creation_id, "status_code")
    out = graph(f"{ig_id}/media_publish", token, {"creation_id": creation_id})
    return str(out["id"])


def _threads_publish_one(user_id, token, text, media, reply_to_id=None):
    """Create and publish one Threads post; return the published post id.

    No media is a text post, one media item (a public URL) an image or
    video post, and 2-20 media a real carousel: one child container per
    item with is_carousel_item=true and no text, each waited to
    FINISHED, then a parent container with media_type=CAROUSEL and
    children=<child ids>; the caption lives on the parent, never on the
    children. Media over the 20-item carousel limit, or not a public
    URL, is rejected before any API call, so no orphan children are
    created. reply_to_id chains the new post as a reply to an
    already-published post (on the carousel parent, for a carousel).
    """
    media = [str(item) for item in (media or [])]
    if len(media) > 20:
        raise JobError("threads: carousel holds at most 20 media, "
                       f"job has {len(media)}")
    for item in media:
        if not is_url(item):
            raise JobError("threads: media must be a public URL: " + item)

    def item_params(item):
        if is_video_url(item):
            return {"media_type": "VIDEO", "video_url": item}
        return {"media_type": "IMAGE", "image_url": item}

    video = False
    if len(media) >= 2:
        child_ids = []
        for item in media:
            params = item_params(item)
            params["is_carousel_item"] = "true"
            child = threads_api(f"{user_id}/threads", token, params)
            if params["media_type"] == "VIDEO":
                _wait_container(threads_api, token, child["id"], "status",
                                tries=60, delay=5)
            else:
                _wait_container(threads_api, token, child["id"], "status")
            child_ids.append(str(child["id"]))
        params = {"media_type": "CAROUSEL",
                  "children": ",".join(child_ids), "text": text}
    elif media:
        params = item_params(media[0])
        params["text"] = text
        video = params["media_type"] == "VIDEO"
    else:
        params = {"media_type": "TEXT", "text": text}
    if reply_to_id:
        params["reply_to_id"] = str(reply_to_id)
    container = threads_api(f"{user_id}/threads", token, params)
    creation_id = container["id"]
    if video:
        _wait_container(threads_api, token, creation_id, "status",
                        tries=60, delay=5)
    else:
        _wait_container(threads_api, token, creation_id, "status")
    out = threads_api(f"{user_id}/threads_publish", token,
                      {"creation_id": creation_id})
    return str(out["id"])


def _threads_verify_post(token, post_id, expect_text=None):
    """Live-verify a published Threads post: GET it back and require the
    id (and the text, when the API returns one) to match what was sent."""
    data = threads_api(str(post_id), token, {"fields": "id,text"},
                       method="GET")
    if str(data.get("id")) != str(post_id):
        raise JobError(f"threads: post {post_id} could not be verified")
    if expect_text is not None and data.get("text") is not None \
            and str(data["text"]) != expect_text:
        raise JobError(f"threads: post {post_id} text mismatch on verify")
    return data


def _publish_threads_chain(job, alias, user_id, token, texts):
    """Publish a Threads thread: post 1, then each following post as a
    reply to the previous one (reply_to_id), verifying every post live
    right after it lands.

    Any failure raises, so the whole job fails and retries as one unit -
    never half a thread by design. A retry cannot duplicate the thread:
    published post ids are recorded on the job (thread_progress), which
    the runner saves back to the queue file whenever a job fails, and a
    retry verifies and reuses those posts instead of republishing them.
    If the daemon died mid-chain before that save could happen (say the
    host was replaced), a retry with no recorded progress adopts the
    already-live first post when its text matches exactly - the same
    caption-identity rule the dedup guard relies on.
    """
    key = f"threads:{alias}"
    progress = job.setdefault("thread_progress", {})
    ids = [str(x) for x in (progress.get(key) or [])]
    if len(ids) > len(texts):
        raise JobError("threads: saved thread progress is longer than "
                       "thread_posts - refusing to guess")
    if not ids and (int(job.get("attempts", 0)) > 0 or job.get("last_error")):
        recent = threads_api(f"{user_id}/threads", token,
                             {"fields": "id,text", "limit": 10},
                             method="GET")
        for item in recent.get("data", []):
            if str(item.get("text") or "") == texts[0]:
                ids = [str(item["id"])]
                progress[key] = list(ids)
                break
    media = job.get("media", [])
    for i, text in enumerate(texts):
        if i < len(ids):
            _threads_verify_post(token, ids[i], text)
            continue
        pid = _threads_publish_one(user_id, token, text,
                                   media if i == 0 else [],
                                   reply_to_id=ids[i - 1] if i else None)
        _threads_verify_post(token, pid, text)
        ids.append(pid)
        progress[key] = list(ids)
    return ids


def publish_threads(job, alias):
    """Threads: a single text/image/video post, or a chained thread.

    A job with "thread_posts": [text, text, ...] (2 or more items)
    publishes a thread - see _publish_threads_chain. A single-item list
    behaves like a plain text post with that text. Without the field,
    "caption" is the post text, as before. Media attaches to the first
    post of a thread - 2-20 items make that first post a carousel -
    and the following posts are text replies.
    """
    acc = get_account(alias)
    user_id = acc.get("threads_user_id")
    if not user_id:
        raise ConfigError(f"account {alias!r}: 'threads_user_id' is not set")
    token = account_token(acc, "threads_token", "graph_token")
    if str(job.get("format", "")).lower() == "story":
        raise JobError("threads: Threads has no Stories product - "
                       "a story job cannot target Threads")
    raw = job.get("thread_posts")
    if raw is not None:
        if not isinstance(raw, list) or not raw:
            raise JobError("threads: 'thread_posts' must be a non-empty "
                           "list of texts")
        texts = []
        for item in raw:
            text = item.get("text") if isinstance(item, dict) else item
            if not isinstance(text, str) or not text.strip():
                raise JobError("threads: every 'thread_posts' item needs "
                               "a non-empty text")
            texts.append(text)
        if len(texts) > 1:
            return _publish_threads_chain(job, alias, user_id, token, texts)
        return _threads_publish_one(user_id, token, texts[0],
                                    job.get("media", []))
    return _threads_publish_one(user_id, token, job.get("caption", ""),
                                job.get("media", []))


ADAPTERS = {
    "page": publish_page,
    "ig": publish_ig,
    "threads": publish_threads,
    "dryrun": publish_dryrun,
}


def dispatch(target, job):
    if ":" in target:
        kind, alias = target.split(":", 1)
    else:
        kind, alias = target, None
    fn = ADAPTERS.get(kind)
    if fn is None:
        raise JobError(f"unknown target platform: {target!r}")
    if kind == "dryrun":
        return fn(job, alias)
    if not alias:
        raise JobError(f"target {target!r} needs an account alias, "
                       f"e.g. '{kind}:main'")
    return fn(job, alias)


# ------------------------------------------------------------------ supabase table source

def supabase_rest(table_cfg, method, path, query=None, body=None):
    """One PostgREST call (Supabase table API), dependency-free urllib."""
    base = resolve_secret(table_cfg.get("supabase_url", ""))
    key = resolve_secret(table_cfg.get("supabase_key", ""))
    if not base or not key:
        raise ConfigError("supabase_table source needs 'supabase_url' and "
                          "'supabase_key' (literal or 'env:VAR_NAME')")
    url = base.rstrip("/") + "/rest/v1/" + path.lstrip("/")
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"apikey": key, "Authorization": f"Bearer {key}",
                 "Content-Type": "application/json",
                 "Prefer": "return=representation"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8"))
            msg = str(payload.get("message", payload))
        except Exception:
            msg = f"HTTP {e.code}"
        if e.code == 429 or e.code >= 500:
            raise TransientError(f"supabase {method} {path}: {msg}")
        raise JobError(f"supabase {method} {path}: {msg}")
    except urllib.error.URLError as e:
        raise TransientError(f"supabase network error: {e.reason}")


TABLE_CHANNELS = {"ig": "ig", "page": "page", "threads": "threads"}


def table_config(scenario):
    """A table source's settings, with the tni_content vocabulary as default."""
    cfg = dict(scenario.get("table") or {})
    cfg.setdefault("table", "tni_content")
    cfg.setdefault("assets_table", "tni_content_assets")
    cfg.setdefault("pending", "antri")
    cfg.setdefault("scheduled", "scheduled")
    cfg.setdefault("live", "live")
    cfg.setdefault("failed", "reschedule")
    cfg.setdefault("channel_map", dict(TABLE_CHANNELS))
    return cfg


def resolve_media_url(item, base_url):
    """A media item as a public URL: already a URL, or a storage path
    resolved against the scenario's media_base_url."""
    item = str(item)
    if is_url(item):
        return item
    if not base_url:
        raise JobError("table row media is a storage path, not a public URL, "
                       "and the scenario sets no 'media_base_url': " + item)
    return base_url.rstrip("/") + "/" + item.lstrip("/")


def fetch_table_rows(cfg):
    """Pending rows whose publish_at is due, oldest first."""
    now = datetime.now(timezone.utc).isoformat()
    rows = supabase_rest(cfg, "GET", cfg["table"], query={
        "select": "id,target,caption,media_path,publish_at,format,channels",
        "status": f"eq.{cfg['pending']}",
        "publish_at": f"lte.{now}",
        "order": "publish_at.asc",
        "limit": "50",
    })
    if not isinstance(rows, list):
        raise JobError(f"supabase table {cfg['table']!r} returned no list")
    return rows


def fetch_table_assets(cfg, content_id):
    rows = supabase_rest(cfg, "GET", cfg["assets_table"], query={
        "select": "media_path,media_type,channel,slide_no",
        "content_id": f"eq.{content_id}",
        "order": "slide_no.asc",
    })
    return rows if isinstance(rows, list) else []


def claim_table_row(cfg, row_id):
    """pending -> scheduled, only if the row is still pending (compare-and-swap).

    Returns True when this daemon won the claim. A second daemon - or Dino
    building the job by hand - flips the status first, and then this call
    updates zero rows, so the row is skipped instead of published twice.
    """
    out = supabase_rest(cfg, "PATCH", cfg["table"], query={
        "id": f"eq.{row_id}",
        "status": f"eq.{cfg['pending']}",
    }, body={"status": cfg["scheduled"],
             "updated_at": datetime.now(timezone.utc).isoformat()})
    return bool(out)


def set_table_row_status(cfg, row_id, status):
    supabase_rest(cfg, "PATCH", cfg["table"], query={"id": f"eq.{row_id}"},
                  body={"status": status,
                        "updated_at": datetime.now(timezone.utc).isoformat()})


class SkipRow(Exception):
    """A row this daemon will not publish. back_to_pending=True means
    another scenario may own it (leave it for that daemon); False means
    the row itself is wrong and a human has to look at it."""

    def __init__(self, reason, back_to_pending=True):
        super().__init__(reason)
        self.back_to_pending = back_to_pending


def row_to_job(row, assets, scenario, cfg):
    """A table row (+ its assets) as a MetaMux job.

    Raises SkipRow for rows this scenario must not publish. Media comes
    from the assets table (slide order; an asset tagged with a channel
    only goes out when that channel is in the row's channels) and falls
    back to the row's own media_path. Channels map to targets through
    the scenario's channel_map; a channel with no mapping (X goes via
    Buffer, not MetaMux) skips the row for a human to route.
    """
    alias = scenario.get("account_alias")
    if not alias:
        raise ConfigError(f"scenario {scenario['name']!r}: a "
                          f"'supabase_table' source needs 'account_alias'")
    target = row.get("target")
    if target and target != alias:
        raise SkipRow(f"row target {target!r} is not this scenario's "
                      f"account {alias!r}", back_to_pending=True)
    channels = row.get("channels") or []
    channel_map = cfg.get("channel_map") or dict(TABLE_CHANNELS)
    targets = []
    for ch in channels:
        kind = channel_map.get(ch)
        if kind is None:
            raise SkipRow(f"channel {ch!r} has no mapping in this scenario",
                          back_to_pending=False)
        targets.append(f"{kind}:{alias}")
    if not targets:
        raise SkipRow("row has no channels", back_to_pending=False)
    base_url = resolve_secret(cfg.get("media_base_url", ""))
    media = []
    for asset in assets:
        ch = asset.get("channel")
        if ch and ch not in channels:
            continue
        media.append(resolve_media_url(asset.get("media_path", ""), base_url))
    if not media and row.get("media_path"):
        media.append(resolve_media_url(row["media_path"], base_url))
    return {"id": f"table-{row['id']}",
            "caption": row.get("caption", ""),
            "media": media,
            "targets": targets,
            "publish_at": row.get("publish_at"),
            "format": row.get("format") or "feed",
            "status": "approved",
            "attempts": 0,
            "source_row": str(row.get("id"))}


_TABLE_BLOCKED = {}


def run_table_scenario(scenario, cfg):
    """Publish every due pending row of a table scenario.

    Status flow mirrors the TNI procedure: pending -> scheduled (claimed)
    -> live on success. A JobError marks the row failed ("reschedule") so
    a human looks at it - the row is never lost. A TransientError (rate
    limit, Supabase down) puts the row back to pending and backs it off
    in-memory for 15 minutes, so the next round retries it. Rows whose
    status is already "scheduled" are never touched: that is Dino's
    "job built, will publish by hand" state.
    """
    now = datetime.now(timezone.utc)
    for row in fetch_table_rows(cfg):
        row_id = str(row.get("id"))
        key = (scenario["name"], row_id)
        blocked_until = _TABLE_BLOCKED.get(key)
        if blocked_until and blocked_until > now:
            continue
        _TABLE_BLOCKED.pop(key, None)
        if not claim_table_row(cfg, row_id):
            log(f"TABLE SKIP row={row_id} already claimed")
            continue
        try:
            assets = fetch_table_assets(cfg, row_id)
            job = row_to_job(row, assets, scenario, cfg)
            for target in job["targets"]:
                check_target_allowed(scenario, target)
            results = publish_job(job)
        except SkipRow as e:
            set_table_row_status(
                cfg, row_id, cfg["pending"] if e.back_to_pending
                else cfg["failed"])
            log(f"TABLE SKIP row={row_id} {e}")
            print(f"[table] {row_id}: skipped ({e})")
            continue
        except TransientError as e:
            set_table_row_status(cfg, row_id, cfg["pending"])
            _TABLE_BLOCKED[key] = now + timedelta(
                minutes=TRANSIENT_BACKOFF_MIN)
            log(f"TABLE BLOCKED row={row_id} {e}")
            print(f"[table] {row_id}: {e} "
                  f"(retry in {TRANSIENT_BACKOFF_MIN} min)")
            continue
        except JobError as e:
            set_table_row_status(cfg, row_id, cfg["failed"])
            log(f"TABLE FAIL row={row_id} {e}")
            print(f"[table] {row_id}: FAILED -> {cfg['failed']}: {e}")
            continue
        set_table_row_status(cfg, row_id, cfg["live"])
        log(f"TABLE OK row={row_id} -> {results}")
        print(f"[table] {row_id}: OK {results}")


# ------------------------------------------------------------------ runner

def publish_job(job):
    """Publish one job to all its targets; return {target: post_id}."""
    results = {}
    for target in job.get("targets", []):
        results[target] = dispatch(target, job)
    return results


def process(path, job, done_dir=DONE, failed_dir=FAILED):
    jid = job.get("id", os.path.basename(path))
    try:
        results = publish_job(job)
    except TransientError as e:
        job["last_error"] = str(e)
        job["blocked_until"] = (
            datetime.now(timezone.utc)
            + timedelta(minutes=TRANSIENT_BACKOFF_MIN)).isoformat()
        save_job(path, job)
        log(f"BLOCKED job={jid} {e}")
        print(f"[run] {jid}: {e} (retry in {TRANSIENT_BACKOFF_MIN} min)")
        return
    except JobError as e:
        job["attempts"] = int(job.get("attempts", 0)) + 1
        job["last_error"] = str(e)
        log(f"FAIL job={jid} attempts={job['attempts']} {e}")
        if job["attempts"] >= MAX_ATTEMPTS:
            save_job(os.path.join(failed_dir, os.path.basename(path)), job)
            os.remove(path)
            print(f"[run] {jid}: FAILED {job['attempts']}x -> failed/")
        else:
            save_job(path, job)
            print(f"[run] {jid}: failed (attempt {job['attempts']}): {e}")
        return
    job["result"] = {"published_at": datetime.now(timezone.utc).isoformat(),
                     "post_ids": results}
    job.pop("blocked_until", None)
    job.pop("last_error", None)
    save_job(os.path.join(done_dir, os.path.basename(path)), job)
    os.remove(path)
    log(f"OK job={jid} -> {results}")
    print(f"[run] {jid}: OK {results}")


def _run_queue_round(scenario, queue_dir, done_dir, failed_dir):
    ensure_dirs(queue_dir, done_dir, failed_dir, LOGS)
    now = datetime.now(timezone.utc)
    for name in sorted(os.listdir(queue_dir)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(queue_dir, name)
        try:
            job = load_job(path)
        except Exception as e:  # a corrupt file must not kill the round
            print(f"[run] unreadable job {name}: {e}")
            continue
        if job.get("status") != "approved":
            continue
        blocked = job.get("blocked_until")
        if blocked:
            try:
                if parse_time(blocked) > now:
                    continue
            except Exception:
                pass
        try:
            due = parse_time(job["publish_at"])
        except Exception as e:
            job["attempts"] = int(job.get("attempts", 0)) + 1
            job["last_error"] = f"invalid publish_at: {e}"
            if job["attempts"] >= MAX_ATTEMPTS:
                save_job(os.path.join(failed_dir, name), job)
                os.remove(path)
            else:
                save_job(path, job)
            continue
        if due > now:
            continue
        try:
            for target in job.get("targets", []):
                check_target_allowed(scenario, target)
        except JobError as e:
            job["attempts"] = int(job.get("attempts", 0)) + 1
            job["last_error"] = str(e)
            log(f"FAIL job={job.get('id', name)} attempts={job['attempts']} {e}")
            if job["attempts"] >= MAX_ATTEMPTS:
                save_job(os.path.join(failed_dir, name), job)
                os.remove(path)
                print(f"[run] {job.get('id', name)}: FAILED "
                      f"{job['attempts']}x -> failed/")
            else:
                save_job(path, job)
                print(f"[run] {job.get('id', name)}: failed "
                      f"(attempt {job['attempts']}): {e}")
            continue
        process(path, job, done_dir, failed_dir)


def _run_round(scenario):
    if scenario.get("source") == "supabase_table":
        run_table_scenario(scenario, table_config(scenario))
        return
    queue_dir, done_dir, failed_dir = scenario_dirs(scenario)
    _run_queue_round(scenario, queue_dir, done_dir, failed_dir)


def run_once(scenario_name=None):
    scenario = resolve_scenario(scenario_name)
    lock = ScenarioLock(scenario["name"])
    if not lock.acquire():
        print(f"[run] scenario {scenario['name']!r} is already running "
              f"(lock held) - skipped")
        return
    try:
        _run_round(scenario)
    finally:
        lock.release()


# ------------------------------------------------------------------ commands

def cmd_init():
    ensure_dirs()
    for d in (QUEUE, DONE, FAILED):
        open(os.path.join(d, ".gitkeep"), "a").close()
    if os.path.exists(CONFIG):
        print("accounts.json already exists - left untouched.")
    elif os.path.exists(CONFIG_EXAMPLE):
        with open(CONFIG_EXAMPLE, encoding="utf-8") as f:
            content = f.read()
        with open(CONFIG, "w", encoding="utf-8") as f:
            f.write(content)
        try:
            os.chmod(CONFIG, 0o600)
        except OSError:
            pass
        print("created accounts.json from accounts.example.json "
              "(permissions 600). Fill in your IDs and tokens, "
              "then run: python3 metamux.py check")
    else:
        print("accounts.example.json is missing - cannot initialise.")
        return 1
    return 0


def cmd_add(src):
    job = load_job(src)
    if not job.get("id"):
        print("ERROR: a job needs an 'id' field")
        return 1
    if not job.get("publish_at"):
        print("ERROR: a job needs a 'publish_at' field (ISO 8601 with timezone)")
        return 1
    job.setdefault("caption", "")
    job.setdefault("format", "feed")
    job.setdefault("media", [])
    job.setdefault("targets", [])
    job.setdefault("status", "draft")
    job.setdefault("attempts", 0)
    ensure_dirs()
    dest = os.path.join(QUEUE, job["id"] + ".json")
    save_job(dest, job)
    print(f"queued: {dest} (status={job['status']}, targets={job['targets']})")
    return 0


def cmd_list(scenario_name=None):
    scenario = resolve_scenario(scenario_name)
    if scenario.get("source") == "supabase_table":
        cfg = table_config(scenario)
        rows = fetch_table_rows(cfg)
        print(f"scenario {scenario['name']!r} (table {cfg['table']}): "
              f"{len(rows)} due pending row(s)")
        for row in rows:
            print(f"{row.get('id')}\t{row.get('status') if 'status' in row else cfg['pending']}\t"
                  f"{row.get('publish_at')}\t{row.get('channels')}\t"
                  f"{row.get('format')}")
        return 0
    queue_dir, done_dir, failed_dir = scenario_dirs(scenario)
    ensure_dirs(queue_dir, done_dir, failed_dir, LOGS)
    rows = []
    for name in sorted(os.listdir(queue_dir)):
        if not name.endswith(".json"):
            continue
        try:
            j = load_job(os.path.join(queue_dir, name))
        except Exception as e:
            rows.append(f"{name}\t<unreadable: {e}>")
            continue
        rows.append(f"{j.get('id')}\t{j.get('status')}\t{j.get('publish_at')}\t"
                    f"{j.get('targets')}\tattempts={j.get('attempts', 0)}")
    print("id\tstatus\tpublish_at\ttargets\tattempts")
    print("\n".join(rows) if rows else "(queue is empty)")
    done_n = len([f for f in os.listdir(done_dir) if f.endswith(".json")])
    fail_n = len([f for f in os.listdir(failed_dir) if f.endswith(".json")])
    print(f"done={done_n} failed={fail_n}")
    return 0


def cmd_check():
    try:
        accounts = load_accounts()
    except ConfigError as e:
        print(f"CONFIG: {e}")
        return 1
    status = 0
    for alias, acc in sorted(accounts.items()):
        try:
            token = account_token(acc, "graph_token", "page_token", "ig_token")
            me = graph("me", token, {"fields": "id,name"}, method="GET")
            print(f"[{alias}] graph: OK ({me.get('name', me.get('id'))})")
        except Exception as e:
            print(f"[{alias}] graph: FAIL ({e})")
            status = 1
        threads_token = resolve_secret(acc.get("threads_token", ""))
        threads_id = acc.get("threads_user_id")
        if threads_token and threads_id:
            try:
                me = threads_api("me", threads_token,
                                 {"fields": "id,username"}, method="GET")
                print(f"[{alias}] threads: OK (@{me.get('username', me.get('id'))})")
            except Exception as e:
                print(f"[{alias}] threads: FAIL ({e})")
                status = 1
    return status


def cmd_loop(scenario_name=None):
    scenario = resolve_scenario(scenario_name)
    lock = ScenarioLock(scenario["name"])
    if not lock.acquire():
        print(f"[loop] scenario {scenario['name']!r} is already running "
              f"(lock held) - not starting a second daemon")
        return 1
    print(f"[loop] MetaMux running scenario {scenario['name']!r}, "
          f"one round every 60s. pid={os.getpid()}")
    try:
        while True:
            try:
                _run_round(scenario)
            except Exception as e:
                print(f"[loop] round error: {e}")
            time.sleep(60)
    finally:
        lock.release()


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 1
    cmd = argv[1]
    arg = argv[2] if len(argv) > 2 else None
    try:
        if cmd == "init":
            return cmd_init()
        if cmd == "add":
            if len(argv) < 3:
                print("usage: metamux.py add <job.json>")
                return 1
            return cmd_add(argv[2])
        if cmd == "list":
            return cmd_list(arg)
        if cmd == "run":
            run_once(arg)
            return 0
        if cmd == "loop":
            return cmd_loop(arg)
        if cmd == "check":
            return cmd_check()
    except ConfigError as e:
        print(f"CONFIG: {e}")
        return 1
    print(f"unknown command: {cmd}")
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
