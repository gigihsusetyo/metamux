# Changelog

## v2.4 - 2026-12-28

- **Threads carousel** - a Threads job with 2-20 media now publishes a
  real carousel (child containers with `is_carousel_item=true`, each
  waited to FINISHED, then a `CAROUSEL` parent carrying the caption),
  instead of posting only the first media and silently dropping the
  rest. In a `thread_posts` chain the carousel is the first post and
  the following posts stay text replies. Single-media and text jobs
  are unchanged; over-20 and non-URL media are rejected before any
  API call, so no orphan children are created.

## v2.3 - 2026-12-02

- **Scenarios** - one install can serve several publishing setups, via a
  `"scenarios"` block in accounts.json (no block = the single implicit
  `default` scenario on the classic JSON-file queue, behaviour unchanged).
  `run`, `loop` and `list` take an optional scenario name; once scenarios
  exist, a bare `run`/`loop` refuses to guess and asks for one by name.
- **Supabase table source** - a scenario with `"source":
  "supabase_table"` reads its queue from a Supabase table (the TNI
  Tangguh shape: `tni_content` + `tni_content_assets`). Each round: fetch
  rows with the pending status whose `publish_at` is due, claim each one
  (pending -> scheduled, only if still pending - a lost claim race is
  skipped, never double-published), build a job (caption, format,
  channels -> targets, assets in slide order, storage paths resolved
  against `media_base_url`), publish through the same adapters, then mark
  the row live. A publishing failure marks it `reschedule` for a human;
  a rate limit / Supabase outage puts it back to pending with a 15-minute
  in-memory backoff. Rows already `scheduled` are never touched (that is
  the "job built, will publish by hand" state). Status words and the
  channel map are configurable; a channel with no mapping (X goes via
  Buffer) sends the row to `reschedule`. Example:
  `examples/scenario-supabase-table.json`.
- **Per-scenario queue folders** - a `queue` scenario may override
  `queue_dir` / `done_dir` / `failed_dir`, so two brands keep separate
  queues in one install.
- **Accounts allowlist** - a scenario may list `"accounts"` it is allowed
  to use; a job naming another brand's alias fails out after MAX_ATTEMPTS
  like any other bad job.
- **Daemon lock** - every scenario takes a pid lock (`locks/`) per round,
  or for the lifetime of `loop`. A second live daemon for the same
  scenario is refused; a lock left by a dead process is reclaimed. This
  is the code-level guard behind "never run two daemons for one brand".
- Config errors (unknown scenario, bad source, missing table block) now
  print a clean `CONFIG:` line and exit 1 instead of a traceback.

## v2.2 - 2026-11-27

- **Threads thread chains** - a job with `"thread_posts": [text, text, ...]`
  (2 or more items) publishes a chained thread on Threads targets: the
  first post, then each following post as a reply to the previous one
  (`reply_to_id`). Items may be plain strings or `{"text": ...}` objects.
  The job's `media` attaches to the first post only; the rest are text
  replies. A single-item list behaves like a plain text post.
- **Per-post live verification** - every post in a chain is read back
  (GET) right after it publishes, and the chain aborts if a post cannot
  be verified. If any post fails, the whole job fails and retries as one
  unit - a thread is never left half-published by design.
- **Duplicate-safe retries** - published post ids are recorded on the job
  (`thread_progress`) and saved with it on failure, so a retry verifies
  and reuses the posts already live instead of republishing them. If the
  daemon died mid-chain before that save, a retry with no recorded
  progress adopts the already-live first post when its text matches
  exactly. The chain result in `done/` is the list of post ids.
- Single-post Threads jobs are unchanged. New example:
  `examples/job-thread.json`; adapter tests cover the chain, the
  mid-chain failure, the resume, and the head-post adoption.

## v2.1 - 2026-11-07

- **Facebook Page Reels** - the roadmap item originally slated as v1.2,
  shipped on top of v2.0. Three-phase `/video_reels` upload (start ->
  binary upload to the rupload host -> finish with
  `video_state=PUBLISHED`, after polling the video's processing status).
  Trigger it with `"format": "reel"`, or simply give a Page job a single
  video: like Instagram, a lone video on a Page is a Reel. The caption
  becomes the Reel description; media may be a public URL or a local file.

## v2.0 - 2026-11-07

- **Stories, via `"format": "story"`** (exactly one media item per job):
  - **Instagram Stories** (`media_type: STORIES`, image or video). The API
    attaches no caption and no interactive stickers (link, poll, location) -
    the story is the media itself.
  - **Facebook Page Stories**: photos go through an unpublished upload and
    then `/photo_stories`; videos use the three-phase `/video_stories`
    flow (start -> binary upload to the rupload host -> finish). Page story
    media may be a public URL or a local file.
  - A story job targeting Threads is rejected with a clear error: Threads
    has no Stories product.
- Why a major version: the job schema's `format` field now selects between
  feed post, Reel, and Story - and Meta offers no native scheduling for
  Reels or Stories, which is exactly the gap MetaMux's daemon fills.

## v1.1 - 2026-11-07

- **Instagram Reels**: a single-video job now publishes as a Reel
  (`media_type: REELS`). Videos are auto-detected from the media URL
  (`.mp4` / `.mov` / `.m4v`), or forced with `"format": "reel"` for
  extension-less CDN URLs. Reels are shared to the feed by default
  (`share_to_feed`).
- **Threads video posts** (`media_type: VIDEO`).
- Instagram carousels may mix image and video children.
- Video containers get a longer processing poll (up to ~5 minutes).
- New offline adapter tests (`tests/test_adapters.py`) with a stubbed API,
  and a Reel example job (`examples/job-reel.json`).

## v1.0 - 2026-11-07

- Initial public release.
- File-based JSON queue with an approval gate (`draft` vs `approved`),
  a 60-second daemon loop, and done/failed filing.
- Facebook Page posts (text, photo by URL or local file, multi-photo),
  Instagram single images and carousels, Threads text and image posts -
  all through the official Meta Graph API and Threads API.
- Multi-account targets (`<platform>:<alias>`) from `accounts.json`,
  tokens as literals or `env:` references.
- `init` / `add` / `list` / `run` / `loop` / `check` commands, systemd unit,
  setup guide for the Meta developer app, and an end-to-end smoke test.
