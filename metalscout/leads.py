"""Read model: assemble one lead per profiled company from its latest observations + fit."""
from __future__ import annotations

import hashlib
import json
import time

from . import fit
from .db import DB, iso


def _pairs(obs, signal, limit=6):
    out = []
    for o in obs:
        if o["signal"] == signal and o["value"] not in [x["value"] for x in out]:
            out.append({"value": o["value"], "source": o["source_url"], "evidence": o.get("evidence") or ""})
    return out[:limit]


COMPANY_COLS = "id, domain, name, website, status, stage, notes, found_via, first_seen, last_profiled, error, last_profile_run"
SHOWN = ("profiled", "challenged", "failed")


def _load(db: DB) -> tuple[list[dict], dict[int, list[dict]]]:
    """Companies to show + their latest-profile observations, in two queries (no per-company query).
    The join uses ix_obs(company_id, run_id, ...), so no extra index is needed."""
    marks = ",".join("?" * len(SHOWN))
    companies = [dict(r) for r in db.c.execute(f"SELECT {COMPANY_COLS} FROM companies WHERE status IN ({marks})", SHOWN)]  # noqa: S608  # constant column list and '?' placeholders
    obs: dict[int, list[dict]] = {}
    for r in db.c.execute(
            "SELECT o.company_id, o.signal, o.value, o.num, o.source_url, o.evidence, o.observed_at FROM observations o "  # noqa: S608  # '?' placeholders only
            f"JOIN companies c ON c.id = o.company_id AND o.run_id = c.last_profile_run WHERE c.status IN ({marks}) "
            "ORDER BY o.id", SHOWN):
        d = dict(r)
        obs.setdefault(d.pop("company_id"), []).append(d)
    return companies, obs


def _scored(db: DB, cfg: dict):
    """(company, latest observations, fit, org type) for every company shown."""
    companies, by_company = _load(db)
    for c in companies:
        obs = by_company.get(c["id"], [])
        f = fit.score(c, obs, cfg)
        org = next((o["value"] for o in obs if o["signal"] == "ORG_TYPE"), "unknown")
        org = f.get("org") or org  # a confident agent verdict can override the regex classifier
        yield c, obs, f, org


def build(db: DB, cfg: dict, include_traders: bool = True) -> list[dict]:
    out = []
    day_ago = time.time() - 86400
    for c, obs, f, org in _scored(db, cfg):
        if not include_traders and org == "trader":
            continue
        out.append({
            "id": c["id"], "domain": c["domain"], "name": c["name"] or c["domain"], "website": c["website"], "status": c["status"],
            "stage": c["stage"], "notes": c["notes"], "org_type": org, "score": f["score"], "tier": f["tier"], "reasons": f["reasons"],
            "metals": list(dict.fromkeys(o["value"] for o in obs if o["signal"] == "METAL")),
            "quantity": _pairs(obs, "QUANTITY", 4), "emails": _pairs(obs, "EMAIL"), "phones": _pairs(obs, "PHONE", 4),
            "gstin": _pairs(obs, "GSTIN", 2), "cin": _pairs(obs, "CIN", 2), "udyam": _pairs(obs, "UDYAM", 2), "iec": _pairs(obs, "IEC", 2),
            "certifications": [o["value"] for o in obs if o["signal"] == "CERTIFICATION"],
            "contact_page": next((o["value"] for o in obs if o["signal"] == "CONTACT_PAGE"), ""),
            "vendor_page": next((o["value"] for o in obs if o["signal"] == "VENDOR_PAGE"), ""),
            "pages_read": next((o["num"] for o in obs if o["signal"] == "PAGES_READ"), 0),
            "found_via": c["found_via"], "first_seen": iso(c["first_seen"]), "last_profiled": iso(c["last_profiled"]),
            "is_new": (c["first_seen"] or 0) >= day_ago, "first_seen_ts": c["first_seen"] or 0, "error": c["error"],
            "ai": _ai(obs),
        })
    out.sort(key=lambda r: (-r["score"], r["domain"]))
    return out


# ---------------------------------------------------------------- lead cache (scale)
# Scores are still *computed* only in fit.py; the cache just stores the result of build() after each run,
# tagged with a fingerprint of every setting that affects scoring. If you change weights, the fingerprint
# no longer matches, the cache is ignored (live build() is used) and the next run rebuilds it.
CACHE_FP_KEY = "lead_cache_fp"
MAX_PAGE = 500


def fingerprint(cfg: dict) -> str:
    keys = {"v": 1, "fit": cfg.get("fit"), "sells": cfg.get("business", {}).get("sells"),
            "min_conf": cfg.get("agents", {}).get("min_confidence"), "dnc": cfg.get("compliance", {}).get("do_not_contact")}
    return hashlib.sha256(json.dumps(keys, sort_keys=True, default=str).encode()).hexdigest()[:16]


def cache_fresh(db: DB, cfg: dict) -> bool:
    return db.get(CACHE_FP_KEY) == fingerprint(cfg)


def refresh_cache(db: DB, cfg: dict) -> int:
    rows = []
    for rank, lead in enumerate(build(db, cfg)):  # build() order (score, then domain) is the ranking
        search = " ".join([lead["name"], lead["domain"], " ".join(lead["metals"]), " ".join(lead["reasons"]),
                           lead.get("found_via") or ""]).lower()
        rows.append((lead["id"], rank, lead["score"], lead["tier"], lead["org_type"], "," + ",".join(lead["metals"]) + ",",
                     int(bool(lead["emails"] or lead["phones"])), int(bool(lead["ai"]["has_any"])), lead["first_seen_ts"],
                     search, json.dumps(lead, ensure_ascii=False, default=str)))
    db.replace_lead_cache(rows, fingerprint(cfg))
    return len(rows)


def page(db: DB, cfg: dict, *, limit: int = 100, offset: int = 0, tier: str = "", metal: str = "", q: str = "",
         only_new: bool = False, with_contact: bool = False, include_traders: bool = False) -> dict:
    """One page of leads, filtered and ranked in the database when the cache is fresh."""
    limit = max(1, min(int(limit), MAX_PAGE))
    offset = max(0, int(offset))
    day_ago = time.time() - 86400
    if cache_fresh(db, cfg):
        where: list[str] = []
        params: list[object] = []
        if not include_traders:
            where.append("org_type <> 'trader'")
        if tier:
            where.append("tier = ?")
            params.append(tier)
        if metal:
            where.append("metals LIKE ?")
            params.append(f"%,{metal},%")
        if q:
            where.append("search LIKE ?")
            params.append("%" + q.lower().replace("%", "").replace("_", "") + "%")
        if only_new:
            where.append("first_seen >= ?")
            params.append(day_ago)
        if with_contact:
            where.append("has_contact = 1")
        w = (" WHERE " + " AND ".join(where)) if where else ""
        total = db.c.execute(f"SELECT COUNT(*) FROM lead_cache{w}", params).fetchone()[0]  # noqa: S608  # fixed clauses, '?' params
        items = [json.loads(r[0]) for r in db.c.execute(
            f"SELECT payload FROM lead_cache{w} ORDER BY rank LIMIT ? OFFSET ?",  # noqa: S608  # fixed clauses, '?' params
            (*params, limit, offset))]
        metals = sorted({m for r in db.c.execute("SELECT metals FROM lead_cache") for m in (r[0] or "").split(",") if m})
        cached = True
    else:
        rows = [r for r in build(db, cfg)
                if (include_traders or r["org_type"] != "trader") and (not tier or r["tier"] == tier)
                and (not metal or metal in r["metals"]) and (not only_new or r["first_seen_ts"] >= day_ago)
                and (not with_contact or r["emails"] or r["phones"])
                and (not q or q.lower() in json.dumps([r["name"], r["domain"], r["metals"], r["reasons"], r["found_via"]]).lower())]
        total, items = len(rows), rows[offset: offset + limit]
        metals = sorted({m for r in rows for m in r["metals"]})
        cached = False
    for it in items:  # 'new' is relative to now, not to when the cache was built
        it["is_new"] = (it.get("first_seen_ts") or 0) >= day_ago
    return {"total": total, "items": items, "metals": metals, "limit": limit, "offset": offset, "cached": cached}


def patch_cache(db: DB, cid: int, fields: dict) -> None:
    """Keep stage/notes edits visible without waiting for the next run."""
    r = db.c.execute("SELECT payload FROM lead_cache WHERE company_id=?", (cid,)).fetchone()
    if not r:
        return
    d = json.loads(r[0])
    d.update({k: v for k, v in fields.items() if k in ("stage", "notes")})
    db.c.execute("UPDATE lead_cache SET payload=? WHERE company_id=?", (json.dumps(d, ensure_ascii=False, default=str), cid))
    db.c.commit()


def summary(db: DB, cfg: dict) -> dict:
    """Dashboard counts. From the cache (one aggregate query) when fresh, else from a live build."""
    day_ago = time.time() - 86400
    if cache_fresh(db, cfg):
        r = db.c.execute(
            "SELECT SUM(CASE WHEN org_type<>'trader' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN org_type<>'trader' AND tier='A' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN org_type<>'trader' AND tier='B' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN org_type<>'trader' AND first_seen >= ? THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN org_type='trader' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN org_type<>'trader' AND has_ai=1 THEN 1 ELSE 0 END) FROM lead_cache", (day_ago,)).fetchone()
        return dict(zip(("leads", "A", "B", "new_today", "traders", "ai_leads"), (int(r[i] or 0) for i in range(6)), strict=True))
    n = {"leads": 0, "A": 0, "B": 0, "new_today": 0, "traders": 0, "ai_leads": 0}
    for c, obs, f, org in _scored(db, cfg):
        if org == "trader":
            n["traders"] += 1
            continue
        n["leads"] += 1
        if f["tier"] in ("A", "B"):
            n[f["tier"]] += 1
        n["new_today"] += (c["first_seen"] or 0) >= day_ago
        n["ai_leads"] += _ai(obs)["has_any"]
    return n


def _ai(obs: list[dict]) -> dict:
    """Agent findings for the UI: every item carries the exact quote and the page it was verified on."""
    out = {"org_type": None, "materials": _pairs(obs, "AGENT_MATERIAL", 8), "volume": _pairs(obs, "AGENT_VOLUME", 2),
           "people": _pairs(obs, "AGENT_PERSON", 6), "products": _pairs(obs, "AGENT_PRODUCT", 6),
           "buying_signals": _pairs(obs, "AGENT_BUYING_SIGNAL", 4), "outreach": None}
    for o in obs:
        if o["signal"] == "AGENT_ORG_TYPE":
            out["org_type"] = {"value": o["value"], "confidence": o["num"], "source": o["source_url"], "evidence": o["evidence"]}
        if o["signal"] == "AGENT_OUTREACH":
            try:
                out["outreach"] = json.loads(o["value"])
            except ValueError:
                continue
            ev = o.get("evidence") or ""
            i = ev.find("unverified numbers:")
            out["outreach"]["warning"] = ev[i:] if i >= 0 else ""
    out["has_any"] = bool(out["org_type"] or out["outreach"] or any(out[k] for k in ("materials", "volume", "people", "products", "buying_signals")))
    return out


def signals(db: DB, limit: int = 500) -> list[dict]:
    out = []
    for r in db.c.execute("SELECT * FROM buyer_signals ORDER BY intent DESC, first_seen DESC LIMIT ?", (limit,)):
        d = dict(r)
        for k in ("metals", "quantity", "emails", "phones"):
            try:
                d[k] = json.loads(d[k] or "[]")
            except ValueError:
                d[k] = []
        try:
            d["agent"] = json.loads(d.get("agent") or "{}")
        except ValueError:
            d["agent"] = {}
        d.pop("digest", None)
        d["first_seen"] = iso(d["first_seen"])
        out.append(d)
    return out
