#!/usr/bin/env python3
"""Offline scenario tests for MetaMux 2.3 - no network, no tokens needed.

Covers the v2.3 adaptivity work (Bos seq 668):
  - scenario resolution: default queue scenario when accounts.json defines
    none; named scenarios; unknown name / bad source rejected; a bare
    run/loop refuses to guess once scenarios exist
  - per-scenario queue/done/failed folders, with the queue contract
    (approved+due publishes, draft untouched) intact
  - accounts allowlist: a scenario cannot publish through another brand's
    alias; a disallowed job fails out after MAX_ATTEMPTS like any JobError
  - daemon lock: a second live daemon is refused; a stale (dead pid) or
    corrupt lock is reclaimed
  - supabase_table source: pending due rows map to jobs (channels ->
    targets, assets in slide order, storage path resolved against
    media_base_url), claimed antri -> scheduled, then live on success,
    reschedule on JobError, back to antri + in-memory backoff on
    TransientError; a lost claim race is skipped, never double-published;
    rows for another brand and unmapped channels (X) are not published

Run: python3 tests/test_scenarios.py
"""
import importlib.util
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "metamux", os.path.join(ROOT, "metamux.py"))
mm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mm)

TMP = tempfile.mkdtemp(prefix="metamux-scenarios-")
mm.LOCKS = os.path.join(TMP, "locks")
mm.PUBLISH_LOG = os.path.join(TMP, "publish.log")


def check(name, cond):
    if not cond:
        raise AssertionError("FAILED: " + name)
    print("ok -", name)


# ------------------------------------------------------------------ fake supabase

class FakeSupabase:
    """In-memory tni_content + tni_content_assets behind supabase_rest."""

    def __init__(self, rows, assets):
        self.rows = {r["id"]: dict(r) for r in rows}
        self.assets = dict(assets)  # content_id -> [asset, ...]
        self.calls = []
        self.claim_loses = set()

    def __call__(self, table_cfg, method, path, query=None, body=None):
        query = dict(query or {})
        self.calls.append((method, path, query, dict(body or {})))
        if method == "GET" and path == "tni_content":
            return [dict(r) for r in self.rows.values()
                    if r.get("status") == "antri"]
        if method == "GET" and path == "tni_content_assets":
            cid = (query.get("content_id") or "").removeprefix("eq.")
            return [dict(a) for a in self.assets.get(cid, [])]
        if method == "PATCH" and path == "tni_content":
            rid = (query.get("id") or "").removeprefix("eq.")
            row = self.rows.get(rid)
            if row is None:
                return []
            want = (query.get("status") or "").removeprefix("eq.")
            if want and row.get("status") != want:
                return []
            if rid in self.claim_loses and (body or {}).get("status") \
                    == "scheduled":
                return []  # lost the claim race: someone else claimed first
            row.update(body or {})
            return [dict(row)]
        raise AssertionError(f"fake supabase: unexpected {method} {path}")


DISPATCH = []
DISPATCH_FAIL = {"error": None, "transient": False}


def fake_dispatch(target, job):
    DISPATCH.append((target, job["id"], list(job.get("media", []))))
    if DISPATCH_FAIL["error"] is not None:
        raise DISPATCH_FAIL["error"]
    return "post-" + target


mm.dispatch = fake_dispatch


def table_scenario(**kw):
    sc = {"name": "tni", "source": "supabase_table", "account_alias": "tni",
          "table": {"supabase_url": "https://proj.supabase.co",
                    "supabase_key": "fake-key",
                    "media_base_url": "https://proj.supabase.co/storage/"
                    "v1/object/public/metamux-media/"}}
    sc.update(kw)
    return sc


def run_table(sc, fake):
    mm.supabase_rest = fake
    mm._TABLE_BLOCKED.clear()
    DISPATCH.clear()
    DISPATCH_FAIL["error"] = None
    mm._run_round(sc)


# ------------------------------------------------------------------ resolve_scenario

orig_load_config = mm.load_config


def fake_config(data):
    mm.load_config = lambda: data


try:
    fake_config({"accounts": {"main": {}}})
    sc = mm.resolve_scenario()
    check("no scenarios -> default queue scenario",
          sc["name"] == "default" and sc["source"] == "queue")
    check("default scenario dirs are the classic queue/done/failed",
          mm.scenario_dirs(sc) == (mm.QUEUE, mm.DONE, mm.FAILED))

    fake_config({"accounts": {"tni": {}},
                 "scenarios": {"tni": {"source": "supabase_table",
                                       "account_alias": "tni",
                                       "table": {}}}})
    try:
        mm.resolve_scenario()
        raise SystemExit("bare resolve with scenarios defined did NOT raise")
    except mm.ConfigError:
        check("bare resolve refuses to guess once scenarios exist", True)
    sc = mm.resolve_scenario("tni")
    check("named scenario resolves with table block",
          sc["name"] == "tni" and sc["source"] == "supabase_table")
    try:
        mm.resolve_scenario("nope")
        raise SystemExit("unknown scenario did NOT raise")
    except mm.ConfigError:
        check("unknown scenario rejected", True)
    fake_config({"accounts": {"tni": {}},
                 "scenarios": {"bad": {"source": "webhook"}}})
    try:
        mm.resolve_scenario("bad")
        raise SystemExit("bad source did NOT raise")
    except mm.ConfigError:
        check("unknown source rejected", True)
    fake_config({"accounts": {"tni": {}},
                 "scenarios": {"bad": {"source": "supabase_table"}}})
    try:
        mm.resolve_scenario("bad")
        raise SystemExit("table source without table block did NOT raise")
    except mm.ConfigError:
        check("table source without table block rejected", True)
finally:
    mm.load_config = orig_load_config

# scenario_dirs honours overrides (relative under BASE, absolute as-is)
q = os.path.join(TMP, "q-tni")
sc = {"name": "tni", "source": "queue", "queue_dir": q,
      "done_dir": os.path.join(TMP, "d-tni"),
      "failed_dir": os.path.join(TMP, "f-tni")}
check("scenario_dirs honours absolute overrides",
      mm.scenario_dirs(sc) == (q, os.path.join(TMP, "d-tni"),
                               os.path.join(TMP, "f-tni")))

# ------------------------------------------------------------------ allowlist

check("allowlist passes the scenario's own alias",
      mm.check_target_allowed({"name": "tni", "accounts": ["tni"]},
                              "page:tni") is None)
check("allowlist passes dryrun regardless",
      mm.check_target_allowed({"name": "tni", "accounts": ["tni"]},
                              "dryrun") is None)
try:
    mm.check_target_allowed({"name": "tni", "accounts": ["tni"]}, "page:main")
    raise SystemExit("disallowed alias did NOT raise")
except mm.JobError:
    check("allowlist rejects another brand's alias", True)

# ------------------------------------------------------------------ daemon lock

lock = mm.ScenarioLock("tni")
check("first daemon acquires the lock", lock.acquire())
check("second live daemon is refused",
      mm.ScenarioLock("tni").acquire() is False)
lock.release()
check("lock is free after release", mm.ScenarioLock("tni").acquire())
mm.ScenarioLock("tni").release()

stale_path = os.path.join(mm.LOCKS, ".metamux-stale.lock")
os.makedirs(mm.LOCKS, exist_ok=True)
with open(stale_path, "w", encoding="utf-8") as f:
    f.write("999999")  # a pid that is (essentially certainly) dead
check("stale lock (dead pid) is reclaimed",
      mm.ScenarioLock("stale").acquire())
mm.ScenarioLock("stale").release()
with open(stale_path, "w", encoding="utf-8") as f:
    f.write("not-a-pid")
check("corrupt lock file is reclaimed",
      mm.ScenarioLock("stale").acquire())
mm.ScenarioLock("stale").release()

# ------------------------------------------------------------------ queue scenario, contract intact

qdir = os.path.join(TMP, "queue")
ddir = os.path.join(TMP, "done")
fdir = os.path.join(TMP, "failed")
os.makedirs(qdir, exist_ok=True)
past = datetime.now(timezone.utc).isoformat()
for job in ({"id": "q-due", "caption": "due", "media": [],
             "targets": ["dryrun"], "publish_at": past,
             "status": "approved", "attempts": 0},
            {"id": "q-draft", "caption": "draft", "media": [],
             "targets": ["dryrun"], "publish_at": past,
             "status": "draft", "attempts": 0}):
    with open(os.path.join(qdir, job["id"] + ".json"), "w",
              encoding="utf-8") as f:
        json.dump(job, f)
mm._run_round({"name": "tq", "source": "queue", "queue_dir": qdir,
               "done_dir": ddir, "failed_dir": fdir})
check("queue scenario publishes approved+due job to its own done/",
      os.path.exists(os.path.join(ddir, "q-due.json")))
check("queue scenario leaves the draft job untouched",
      os.path.exists(os.path.join(qdir, "q-draft.json")))

# disallowed job fails out after MAX_ATTEMPTS, like any JobError
for job in ({"id": "q-bad", "caption": "wrong brand", "media": [],
             "targets": ["page:main"], "publish_at": past,
             "status": "approved", "attempts": 0},):
    with open(os.path.join(qdir, job["id"] + ".json"), "w",
              encoding="utf-8") as f:
        json.dump(job, f)
sc_q = {"name": "tq", "source": "queue", "queue_dir": qdir,
        "done_dir": ddir, "failed_dir": fdir, "accounts": ["tni"]}
mm._run_round(sc_q)
with open(os.path.join(qdir, "q-bad.json"), encoding="utf-8") as f:
    j = json.load(f)
check("disallowed job stays queued after first failure",
      j["attempts"] == 1 and "may only use" in j["last_error"])
mm._run_round(sc_q)
check("disallowed job moves to failed/ after MAX_ATTEMPTS",
      os.path.exists(os.path.join(fdir, "q-bad.json")))

# ------------------------------------------------------------------ table source

ROW = {"id": "row-1", "target": "tni", "caption": "hello TNI",
       "media_path": "https://x.test/cover.jpg",
       "publish_at": "2026-01-01T00:00:00+00:00", "format": "feed",
       "channels": ["ig", "page"], "status": "antri"}
ASSETS = {"row-1": [
    {"media_path": "https://x.test/slide1.jpg", "media_type": "image",
     "channel": None, "slide_no": 1},
    {"media_path": "https://x.test/slide2.jpg", "media_type": "image",
     "channel": None, "slide_no": 2}]}

fake = FakeSupabase([ROW], ASSETS)
run_table(table_scenario(), fake)
check("table row published to both mapped targets",
      sorted(t for t, _, _ in DISPATCH) == ["ig:tni", "page:tni"])
check("table row media comes from assets in slide order",
      DISPATCH[0][2] == ["https://x.test/slide1.jpg",
                         "https://x.test/slide2.jpg"])
check("table row ends live", fake.rows["row-1"]["status"] == "live")
check("table row was claimed scheduled before publishing",
      any(c[0] == "PATCH" and c[3].get("status") == "scheduled"
          for c in fake.calls))

# claim race: the row is already gone when we try to claim it
fake = FakeSupabase([dict(ROW, id="row-2")], {})
fake.claim_loses.add("row-2")
run_table(table_scenario(), fake)
check("lost claim race publishes nothing",
      DISPATCH == [] and fake.rows["row-2"]["status"] == "antri")

# JobError -> reschedule, so a human looks at it
fake = FakeSupabase([dict(ROW, id="row-3")], {})
DISPATCH_FAIL["error"] = mm.JobError("boom")
mm.supabase_rest = fake
mm._TABLE_BLOCKED.clear()
DISPATCH.clear()
with redirect_stdout(io.StringIO()):
    mm._run_round(table_scenario())
DISPATCH_FAIL["error"] = None
check("table JobError marks the row reschedule",
      fake.rows["row-3"]["status"] == "reschedule")

# TransientError -> back to antri, backed off in-memory for the round
fake = FakeSupabase([dict(ROW, id="row-4")], {})
DISPATCH_FAIL["error"] = mm.TransientError("rate limited")
mm.supabase_rest = fake
mm._TABLE_BLOCKED.clear()
DISPATCH.clear()
with redirect_stdout(io.StringIO()):
    mm._run_round(table_scenario())
    first_calls = len(DISPATCH)
    mm._run_round(table_scenario())  # second round: still backed off
DISPATCH_FAIL["error"] = None
check("table TransientError puts the row back to antri",
      fake.rows["row-4"]["status"] == "antri")
check("table TransientError is not retried in the backoff window",
      first_calls == 1 and len(DISPATCH) == 1)

# unmapped channel (X) -> reschedule, never published
fake = FakeSupabase([dict(ROW, id="row-5", channels=["ig", "x"])], {})
run_table(table_scenario(), fake)
check("row with an unmapped channel is not published",
      DISPATCH == [] and fake.rows["row-5"]["status"] == "reschedule")

# row for another brand -> left antri for that scenario's daemon
fake = FakeSupabase([dict(ROW, id="row-6", target="other")], {})
run_table(table_scenario(), fake)
check("row for another brand is left antri, unpublished",
      DISPATCH == [] and fake.rows["row-6"]["status"] == "antri")

# relative storage path resolves against media_base_url; without a base
# the row fails out with a clear error instead of publishing a bad URL
fake = FakeSupabase(
    [dict(ROW, id="row-7", media_path="tni/cover.jpg", channels=["page"])],
    {})
run_table(table_scenario(), fake)
check("relative media_path resolves against media_base_url",
      DISPATCH == [("page:tni", "table-row-7",
                    ["https://proj.supabase.co/storage/v1/object/public/"
                     "metamux-media/tni/cover.jpg"])]
      and fake.rows["row-7"]["status"] == "live")
fake = FakeSupabase(
    [dict(ROW, id="row-8", media_path="tni/cover.jpg", channels=["page"])],
    {})
sc = table_scenario()
sc["table"] = dict(sc["table"])
sc["table"].pop("media_base_url")
run_table(sc, fake)
check("relative media_path without a base fails the row out",
      DISPATCH == [] and fake.rows["row-8"]["status"] == "reschedule")

# cmd list on a table scenario is read-only and prints the pending rows
fake = FakeSupabase([dict(ROW, id="row-9")], {})
mm.supabase_rest = fake
mm.load_config = lambda: {"accounts": {"tni": {}},
                          "scenarios": {"tni": table_scenario()}}
buf = io.StringIO()
with redirect_stdout(buf):
    rc = mm.cmd_list("tni")
mm.load_config = orig_load_config
check("cmd list on a table scenario lists pending rows",
      rc == 0 and "row-9" in buf.getvalue())

print("ALL SCENARIO TESTS PASSED")
