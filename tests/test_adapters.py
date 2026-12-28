#!/usr/bin/env python3
"""Offline adapter tests for MetaMux - no network, no tokens needed.

The Graph / Threads API functions are replaced with recording stubs, and the
tests assert that each job shape produces the right API calls:
  - IG image          -> image container, no media_type
  - IG video URL      -> REELS container with video_url (auto-detected)
  - IG format="reel"  -> REELS container even for extension-less URLs
  - IG carousel       -> child containers + CAROUSEL parent (video child ok)
  - IG local file     -> rejected with JobError before any API call
  - Threads text      -> TEXT container
  - Threads video     -> VIDEO container with video_url
  - Threads carousel  -> child containers + CAROUSEL parent (video child ok);
                         in a thread chain the carousel is the first post
  - IG story image    -> STORIES container, no caption attached
  - IG story video    -> STORIES container with video_url
  - Page story photo  -> unpublished photo upload, then photo_stories
  - Page story video  -> video_stories start -> rupload -> finish
  - Story misuse      -> multi-media IG story, text-only Page story and any
                         Threads story are rejected with JobError
  - Page reel         -> video_reels start -> rupload -> finish PUBLISHED,
                         via format="reel" or auto-detected single video;
                         an image or two videos with format="reel" rejected
  - Threads thread    -> thread_posts chain via reply_to_id, each post
                         verified live; a mid-chain failure fails the job
                         and the retry resumes without duplicating posts;
                         a retry with no saved progress adopts the live
                         first post by exact text; bad thread_posts and a
                         single-item list are handled before/with one post

Run: python3 tests/test_adapters.py
"""
import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "metamux", os.path.join(ROOT, "metamux.py"))
mm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mm)

ACCOUNT = {"page_id": "111", "ig_business_id": "222", "threads_user_id": "333",
           "graph_token": "stub-graph-token", "threads_token": "stub-threads"}
mm.get_account = lambda alias: ACCOUNT

CALLS = []


def fake_graph(path, token, params=None, method="POST"):
    CALLS.append(("graph", method, path, dict(params or {})))
    if method == "GET":
        return {"status_code": "FINISHED"}
    if path.endswith("/media_publish"):
        return {"id": "ig-published"}
    if path.endswith("/photo_stories"):
        return {"post_id": "story-photo-1"}
    if path.endswith("/video_stories"):
        if (params or {}).get("upload_phase") == "start":
            return {"video_id": "vid-1",
                    "upload_url": "https://rupload.test/vid-1"}
        return {"post_id": "story-video-1"}
    if path.endswith("/video_reels"):
        if (params or {}).get("upload_phase") == "start":
            return {"video_id": "vid-9",
                    "upload_url": "https://rupload.test/vid-9"}
        return {"post_id": "reel-1"}
    if path.endswith("/photos"):
        return {"id": "photo-1"}
    return {"id": "ig-container"}


RUPLOADS = []


def fake_rupload(upload_url, token, data):
    RUPLOADS.append((upload_url, data))
    return {}


mm.fetch_media_bytes = lambda item: b"fake-video-bytes"
mm.rupload_binary = fake_rupload


def fake_threads(path, token, params=None, method="POST"):
    CALLS.append(("threads", method, path, dict(params or {})))
    if method == "GET":
        return {"status": "FINISHED"}
    if path.endswith("/threads_publish"):
        return {"id": "threads-published"}
    return {"id": "threads-container"}


mm.graph = fake_graph
mm.threads_api = fake_threads


def job(**kw):
    base = {"id": "t", "caption": "hello", "media": [], "targets": [],
            "publish_at": "2026-01-01T00:00:00+00:00", "status": "approved",
            "attempts": 0}
    base.update(kw)
    return base


def creates(api):
    return [c for c in CALLS if c[0] == api and c[1] == "POST"
            and (c[2].endswith("/media") or c[2].endswith("/threads"))]


def check(name, cond):
    if not cond:
        raise AssertionError("FAILED: " + name)
    print("ok -", name)


def main():
    # IG single image
    CALLS.clear()
    out = mm.publish_ig(job(media=["https://x.test/a.jpg"]), "main")
    c = creates("graph")
    check("ig image publishes", out == "ig-published")
    check("ig image uses image_url, no media_type",
          c[0][3].get("image_url") == "https://x.test/a.jpg"
          and "media_type" not in c[0][3])

    # IG video auto-detected as Reel
    CALLS.clear()
    mm.publish_ig(job(media=["https://x.test/clip.mp4"]), "main")
    c = creates("graph")
    check("ig .mp4 auto-detected as REELS",
          c[0][3].get("media_type") == "REELS"
          and c[0][3].get("video_url") == "https://x.test/clip.mp4")

    # IG Reel forced by format, extension-less URL
    CALLS.clear()
    mm.publish_ig(job(media=["https://cdn.test/media/abc"],
                      format="reel"), "main")
    c = creates("graph")
    check("ig format=reel forces REELS",
          c[0][3].get("media_type") == "REELS"
          and c[0][3].get("video_url") == "https://cdn.test/media/abc")

    # IG carousel with a video child
    CALLS.clear()
    mm.publish_ig(job(media=["https://x.test/a.jpg",
                             "https://x.test/b.mov"]), "main")
    c = creates("graph")
    check("ig carousel parent is CAROUSEL",
          any(p.get("media_type") == "CAROUSEL" for _, _, _, p in c))
    check("ig carousel video child uses video_url",
          any(p.get("video_url") == "https://x.test/b.mov"
              and p.get("is_carousel_item") == "true" for _, _, _, p in c))

    # IG local file rejected before any call
    CALLS.clear()
    try:
        mm.publish_ig(job(media=["/tmp/local.jpg"]), "main")
        raise SystemExit("ig local file was NOT rejected")
    except mm.JobError:
        check("ig local file rejected with JobError", True)
    check("ig local file made no API calls", len(CALLS) == 0)

    # Threads text
    CALLS.clear()
    out = mm.publish_threads(job(media=[]), "main")
    c = creates("threads")
    check("threads text publishes", out == "threads-published")
    check("threads text uses media_type TEXT",
          c[0][3].get("media_type") == "TEXT")

    # Threads video
    CALLS.clear()
    mm.publish_threads(job(media=["https://x.test/v.mp4"]), "main")
    c = creates("threads")
    check("threads video uses media_type VIDEO + video_url",
          c[0][3].get("media_type") == "VIDEO"
          and c[0][3].get("video_url") == "https://x.test/v.mp4")

    # Threads image stays IMAGE
    CALLS.clear()
    mm.publish_threads(job(media=["https://x.test/p.png"]), "main")
    c = creates("threads")
    check("threads image stays IMAGE",
          c[0][3].get("media_type") == "IMAGE")

    # Threads carousel: child per item (no text), then CAROUSEL parent
    # carrying the caption, children in job order
    CALLS.clear()
    out = mm.publish_threads(
        job(media=["https://x.test/first.jpg",
                   "https://x.test/second.jpg"]), "main")
    c = creates("threads")
    check("threads carousel publishes", out == "threads-published")
    check("threads carousel makes 2 children + 1 parent", len(c) == 3)
    check("threads carousel children are carousel items without text",
          all(x[3].get("is_carousel_item") == "true"
              and "text" not in x[3] for x in c[:2]))
    check("threads carousel children keep job order",
          [x[3].get("image_url") for x in c[:2]] ==
          ["https://x.test/first.jpg", "https://x.test/second.jpg"])
    check("threads carousel parent carries the caption",
          c[2][3].get("media_type") == "CAROUSEL"
          and c[2][3].get("text") == "hello"
          and c[2][3].get("children") ==
          "threads-container,threads-container")

    # Threads carousel with a video child uses VIDEO + video_url
    CALLS.clear()
    mm.publish_threads(job(media=["https://x.test/a.jpg",
                                  "https://x.test/b.mp4"]), "main")
    c = creates("threads")
    check("threads carousel video child uses VIDEO + video_url",
          c[1][3].get("media_type") == "VIDEO"
          and c[1][3].get("video_url") == "https://x.test/b.mp4"
          and c[1][3].get("is_carousel_item") == "true")

    # Threads carousel over 20 media rejected before any call
    CALLS.clear()
    try:
        mm.publish_threads(
            job(media=[f"https://x.test/{i}.jpg" for i in range(21)]),
            "main")
        raise SystemExit("threads 21-media carousel was NOT rejected")
    except mm.JobError:
        check("threads 21-media carousel rejected with JobError", True)
    check("threads 21-media carousel made no API calls", len(CALLS) == 0)

    # Threads carousel with a local file rejected before any call
    CALLS.clear()
    try:
        mm.publish_threads(job(media=["https://x.test/a.jpg",
                                      "/tmp/second.jpg"]), "main")
        raise SystemExit("threads carousel local file was NOT rejected")
    except mm.JobError:
        check("threads carousel local file rejected with JobError", True)
    check("threads carousel local file made no API calls",
          len(CALLS) == 0)

    # IG story, image: STORIES container, and NO caption attached
    CALLS.clear()
    out = mm.publish_ig(job(media=["https://x.test/s.jpg"],
                            format="story"), "main")
    c = creates("graph")
    check("ig story image publishes", out == "ig-published")
    check("ig story uses media_type STORIES + image_url, no caption",
          c[0][3].get("media_type") == "STORIES"
          and c[0][3].get("image_url") == "https://x.test/s.jpg"
          and "caption" not in c[0][3])

    # IG story, video
    CALLS.clear()
    mm.publish_ig(job(media=["https://x.test/s.mp4"], format="story"), "main")
    c = creates("graph")
    check("ig story video uses STORIES + video_url",
          c[0][3].get("media_type") == "STORIES"
          and c[0][3].get("video_url") == "https://x.test/s.mp4")

    # IG story with two media items is rejected
    CALLS.clear()
    try:
        mm.publish_ig(job(media=["https://x.test/a.jpg",
                                 "https://x.test/b.jpg"],
                          format="story"), "main")
        raise SystemExit("ig multi-media story was NOT rejected")
    except mm.JobError:
        check("ig multi-media story rejected with JobError", True)

    # Page story, photo: unpublished upload then photo_stories
    CALLS.clear()
    out = mm.publish_page(job(media=["https://x.test/s.jpg"],
                              format="story"), "main")
    posts = [c for c in CALLS if c[0] == "graph" and c[1] == "POST"]
    check("page story photo returns story id", out == "story-photo-1")
    check("page story photo uploads unpublished first",
          posts[0][2].endswith("/photos")
          and posts[0][3].get("published") == "false"
          and "caption" not in posts[0][3])
    check("page story photo then calls photo_stories with photo_id",
          posts[1][2].endswith("/photo_stories")
          and posts[1][3].get("photo_id") == "photo-1")

    # Page story, video: start -> rupload -> finish
    CALLS.clear()
    RUPLOADS.clear()
    out = mm.publish_page(job(media=["https://x.test/s.mp4"],
                              format="story"), "main")
    posts = [c for c in CALLS if c[0] == "graph" and c[1] == "POST"]
    check("page story video returns story id", out == "story-video-1")
    check("page story video starts upload phase",
          posts[0][2].endswith("/video_stories")
          and posts[0][3].get("upload_phase") == "start")
    check("page story video uploads bytes to the rupload URL",
          RUPLOADS == [("https://rupload.test/vid-1", b"fake-video-bytes")])
    check("page story video finishes with the video_id",
          posts[1][2].endswith("/video_stories")
          and posts[1][3].get("upload_phase") == "finish"
          and posts[1][3].get("video_id") == "vid-1")

    # Page story without media is rejected
    try:
        mm.publish_page(job(media=[], format="story"), "main")
        raise SystemExit("text-only page story was NOT rejected")
    except mm.JobError:
        check("text-only page story rejected with JobError", True)

    # Threads has no Stories: rejected before any call
    CALLS.clear()
    try:
        mm.publish_threads(job(media=["https://x.test/s.jpg"],
                               format="story"), "main")
        raise SystemExit("threads story was NOT rejected")
    except mm.JobError:
        check("threads story rejected with JobError", True)
    check("threads story made no API calls", len(CALLS) == 0)

    # Page reel via format="reel": start -> rupload -> finish PUBLISHED
    CALLS.clear()
    RUPLOADS.clear()
    out = mm.publish_page(job(media=["https://x.test/r.mp4"],
                              format="reel"), "main")
    posts = [c for c in CALLS if c[0] == "graph" and c[1] == "POST"]
    check("page reel returns reel id", out == "reel-1")
    check("page reel starts the video_reels upload",
          posts[0][2].endswith("/video_reels")
          and posts[0][3].get("upload_phase") == "start")
    check("page reel uploads bytes to the rupload URL",
          RUPLOADS == [("https://rupload.test/vid-9", b"fake-video-bytes")])
    check("page reel finishes PUBLISHED with caption as description",
          posts[-1][2].endswith("/video_reels")
          and posts[-1][3].get("upload_phase") == "finish"
          and posts[-1][3].get("video_id") == "vid-9"
          and posts[-1][3].get("video_state") == "PUBLISHED"
          and posts[-1][3].get("description") == "hello")

    # Page reel auto-detected: single video, no format field
    CALLS.clear()
    out = mm.publish_page(job(media=["https://x.test/r.mov"]), "main")
    check("page single video auto-routes to Reel", out == "reel-1")

    # Page reel misuse is rejected
    for bad in (job(media=["https://x.test/p.jpg"], format="reel"),
                job(media=["https://x.test/a.mp4",
                           "https://x.test/b.mp4"], format="reel")):
        try:
            mm.publish_page(bad, "main")
            raise SystemExit("bad page reel job was NOT rejected")
        except mm.JobError:
            pass
    check("page reel with image / two videos rejected with JobError", True)

    # ---- Threads thread chains (stateful fake) ----
    class FakeThreads:
        def __init__(self):
            self.posts = {}       # post_id -> text
            self.reply_of = {}    # post_id -> reply_to_id it was made with
            self.containers = {}  # container_id -> (text, reply_to_id)
            self.seq = 0
            self.creates = 0
            self.fail_on_create = None

        def __call__(self, path, token, params=None, method="POST"):
            params = dict(params or {})
            CALLS.append(("threads", method, path, params))
            if method == "GET":
                if path in self.containers:
                    return {"status": "FINISHED"}
                if path in self.posts:
                    return {"id": path, "text": self.posts[path]}
                if path.endswith("/threads"):
                    data = [{"id": pid, "text": t} for pid, t in
                            list(self.posts.items())[::-1]]
                    return {"data": data}
                raise mm.JobError("fake: unknown GET " + path)
            if path.endswith("/threads_publish"):
                text, reply = self.containers[params["creation_id"]]
                self.seq += 1
                pid = f"post-{self.seq}"
                self.posts[pid] = text
                self.reply_of[pid] = reply
                return {"id": pid}
            if path.endswith("/threads"):
                self.creates += 1
                if self.fail_on_create == self.creates:
                    raise mm.JobError("fake: simulated create failure")
                self.seq += 1
                cid = f"container-{self.seq}"
                self.containers[cid] = (params.get("text", ""),
                                        params.get("reply_to_id"))
                return {"id": cid}
            raise mm.JobError("fake: unknown POST " + path)

    orig_threads = mm.threads_api

    # Chain of 3: reply_to_id links, per-post verification, ids returned
    fake = FakeThreads()
    mm.threads_api = fake
    CALLS.clear()
    out = mm.publish_threads(
        job(thread_posts=["Part one", "Part two", "Part three"]), "main")
    check("threads chain returns 3 post ids",
          isinstance(out, list) and len(out) == 3)
    check("threads chain links replies in order",
          fake.reply_of[out[0]] is None
          and fake.reply_of[out[1]] == out[0]
          and fake.reply_of[out[2]] == out[1])
    gets = [c[2] for c in CALLS if c[0] == "threads" and c[1] == "GET"]
    check("threads chain verifies every post live",
          all(pid in gets for pid in out))

    # Media attaches to the first post only
    fake = FakeThreads()
    mm.threads_api = fake
    CALLS.clear()
    mm.publish_threads(job(thread_posts=["One", "Two"],
                           media=["https://x.test/p.png"]), "main")
    c = creates("threads")
    check("threads chain media only on first post",
          c[0][3].get("image_url") == "https://x.test/p.png"
          and "image_url" not in c[1][3]
          and c[1][3].get("media_type") == "TEXT")

    # Chain with 2+ media: first post is a carousel, replies stay text
    fake = FakeThreads()
    mm.threads_api = fake
    CALLS.clear()
    out = mm.publish_threads(
        job(thread_posts=["One", "Two"],
            media=["https://x.test/a.jpg", "https://x.test/b.jpg"]),
        "main")
    c = creates("threads")
    check("threads chain carousel returns 2 post ids", len(out) == 2)
    check("threads chain carousel first post is CAROUSEL parent",
          c[2][3].get("media_type") == "CAROUSEL"
          and c[2][3].get("text") == "One"
          and len(c[2][3].get("children", "").split(",")) == 2)
    check("threads chain carousel reply is text chained to carousel",
          c[3][3].get("media_type") == "TEXT"
          and c[3][3].get("reply_to_id") == out[0]
          and fake.reply_of[out[1]] == out[0])

    # Mid-chain failure: job fails, progress saved; retry resumes, no dupes
    fake = FakeThreads()
    fake.fail_on_create = 2
    mm.threads_api = fake
    j = job(thread_posts=["A", "B", "C"])
    try:
        mm.publish_threads(j, "main")
        raise SystemExit("mid-chain failure did NOT raise")
    except mm.JobError:
        check("threads chain mid-failure raises JobError", True)
    saved = j.get("thread_progress", {}).get("threads:main", [])
    check("threads chain failure saved 1 post of progress", len(saved) == 1)
    fake.fail_on_create = None
    out = mm.publish_threads(j, "main")
    check("threads chain retry completes all 3 posts",
          len(out) == 3 and len(fake.posts) == 3)
    check("threads chain retry did not republish post 1",
          out[0] == saved[0] and fake.creates == 4)

    # Retry with no saved progress adopts the live first post by exact text
    fake = FakeThreads()
    fake.posts["post-pre"] = "Head text"
    mm.threads_api = fake
    out = mm.publish_threads(
        job(thread_posts=["Head text", "Second"], attempts=1), "main")
    check("threads chain retry adopts live head post",
          out[0] == "post-pre" and fake.reply_of[out[1]] == "post-pre"
          and fake.creates == 1)

    # Invalid thread_posts rejected before any API call
    fake = FakeThreads()
    mm.threads_api = fake
    for bad in (job(thread_posts=[]), job(thread_posts=["ok", "  "]),
                job(thread_posts="not-a-list")):
        try:
            mm.publish_threads(bad, "main")
            raise SystemExit("bad thread_posts was NOT rejected")
        except mm.JobError:
            pass
    check("threads bad thread_posts rejected with JobError", True)
    check("threads bad thread_posts made no API calls", fake.creates == 0)

    # Single-item thread_posts behaves like a single post
    fake = FakeThreads()
    mm.threads_api = fake
    out = mm.publish_threads(job(thread_posts=["Just one"]), "main")
    check("threads single-item thread_posts returns one post id",
          isinstance(out, str) and fake.creates == 1)

    mm.threads_api = orig_threads

    # Page single photo still goes to /photos (regression)
    CALLS.clear()
    out = mm.publish_page(job(media=["https://x.test/p.jpg"]), "main")
    check("page single photo still publishes via /photos", out == "photo-1")

    # Page feed post still works (regression)
    CALLS.clear()
    out = mm.publish_page(job(media=[]), "main")
    check("page text feed post still publishes", out == "ig-container")

    print("ALL ADAPTER TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
