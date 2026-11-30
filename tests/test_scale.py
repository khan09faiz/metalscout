"""Scale and hardening: lead cache + paging, config-change invalidation, security headers, stage time budget."""
import json
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

from metalscout import engine, leads, server
from metalscout.db import DB


def _seed(db: DB, n: int, run="r1"):
    """n profiled companies with simple observations; every 3rd is a trader, every 2nd has an email."""
    now = time.time()
    for i in range(n):
        db.add_company(f"co{i}.in", f"https://co{i}.in/", "seed", "test")
        cid = db.c.execute("SELECT id FROM companies WHERE domain=?", (f"co{i}.in",)).fetchone()[0]
        obs = [{"signal": "ORG_TYPE", "value": "trader" if i % 3 == 0 else "manufacturer", "source_url": "u"},
               {"signal": "METAL", "value": "copper" if i % 2 else "steel", "source_url": "u"}]
        if i % 2 == 0:
            obs.append({"signal": "EMAIL", "value": f"info@co{i}.in", "source_url": "u", "evidence": "own domain"})
        db.save_profile(cid, run, f"Company {i}", "profiled", obs)
    db.c.execute("UPDATE companies SET first_seen=?", (now - 3 * 86400,))
    db.c.commit()


def test_cache_pages_and_filters_match_live_build(cfg, tmp_path):
    db = DB(str(tmp_path / "t.db"))
    _seed(db, 30)
    live = leads.page(db, cfg, limit=500)
    assert live["cached"] is False
    assert leads.refresh_cache(db, cfg) == 30
    cached = leads.page(db, cfg, limit=500)
    assert cached["cached"] is True
    assert cached["total"] == live["total"] == 20  # traders excluded by default
    assert [x["id"] for x in cached["items"]] == [x["id"] for x in live["items"]]
    assert leads.page(db, cfg, limit=500, include_traders=True)["total"] == 30
    assert leads.page(db, cfg, metal="copper", limit=500)["total"] == len([x for x in live["items"] if "copper" in x["metals"]])
    assert leads.page(db, cfg, with_contact=True, limit=500)["total"] == len([x for x in live["items"] if x["emails"]])
    assert leads.page(db, cfg, q="company 1", limit=500)["total"] >= 1
    p1, p2 = leads.page(db, cfg, limit=7, offset=0), leads.page(db, cfg, limit=7, offset=7)
    assert len(p1["items"]) == 7 and not {x["id"] for x in p1["items"]} & {x["id"] for x in p2["items"]}
    assert leads.page(db, cfg, limit=10**6)["limit"] == leads.MAX_PAGE
    assert leads.summary(db, cfg)["leads"] == 20 and leads.summary(db, cfg)["traders"] == 10


def test_config_change_invalidates_cache(cfg, tmp_path):
    db = DB(str(tmp_path / "t.db"))
    _seed(db, 6)
    leads.refresh_cache(db, cfg)
    assert leads.cache_fresh(db, cfg)
    cfg["fit"]["manufacturer"] = 1  # weights changed -> cached scores are stale -> live build is used
    assert not leads.cache_fresh(db, cfg)
    assert leads.page(db, cfg)["cached"] is False


def test_stage_edits_reach_the_cache(cfg, tmp_path):
    db = DB(str(tmp_path / "t.db"))
    _seed(db, 3)
    leads.refresh_cache(db, cfg)
    cid = leads.page(db, cfg)["items"][0]["id"]
    db.update_company(cid, stage="contacted")
    leads.patch_cache(db, cid, {"stage": "contacted", "evil": "x"})
    item = next(x for x in leads.page(db, cfg)["items"] if x["id"] == cid)
    assert item["stage"] == "contacted" and "evil" not in item


def test_engine_rebuilds_cache_after_run(cfg):
    db = engine.open_db(cfg)
    _seed(db, 4)
    res = engine.run(cfg, "test", stages=("export",))
    assert res["stats"]["leads_cached"] == 4 and leads.cache_fresh(db, cfg)


def test_profile_stage_time_budget_defers_instead_of_running_long(cfg):
    db = engine.open_db(cfg)
    db.add_company("x.invalid", "https://x.invalid/", "t", "t")
    cfg["crawl"]["stage_max_minutes"] = 0
    res = engine.run(cfg, "test", stages=("profile",))
    assert res["stats"]["profile_deferred"] == 1 and res["stats"]["profiled"] == 0
    assert db.c.execute("SELECT status FROM companies").fetchone()[0] == "new"  # picked up by the next run


def test_paged_api_and_security_headers(cfg):
    db = engine.open_db(cfg)
    _seed(db, 12)
    leads.refresh_cache(db, cfg)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cfg))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        r = urllib.request.urlopen(base + "/api/leads?limit=5&offset=0&tier=&q=")
        body = json.load(r)
        assert len(body["items"]) == 5 and body["total"] == 8 and body["cached"] is True
        h = r.headers
        assert "frame-ancestors 'none'" in h["Content-Security-Policy"] and "script-src 'self'" in h["Content-Security-Policy"]
        assert h["X-Frame-Options"] == "DENY" and h["Referrer-Policy"] == "no-referrer"
        try:
            urllib.request.urlopen(base + "/api/leads?limit=abc")
            raise AssertionError("bad limit accepted")
        except urllib.error.HTTPError as e:
            assert e.code == 400
        assert isinstance(json.load(urllib.request.urlopen(base + "/api/leads")), list)  # legacy un-paged shape kept
    finally:
        srv.shutdown()
