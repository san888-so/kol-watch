"""Final engagement for Facebook / Instagram posts (San, 29 Nov 2026).

The scan reads FB/IG by time window ("posts since the last check"), so a
post is seen only in its first few hours and its likes/views freeze young.
This job re-reads each FB/IG post once, when it is `eng_refresh_age_h`
(default 72) hours old, and stores the counts on seen_post.

  facebook  apify~facebook-posts-scraper  post URL in startUrls  ~$0.002/post
  instagram apify~instagram-scraper       post URL in directUrls ~$0.0015/post

≈ 420 posts a day ≈ $1/day. Money guards: a daily cap
(`eng_refresh_daily_usd`, default 5), a per-run cap passed to Apify, and the
same Apify credit reserve the comment job keeps for the post scans.
Each post is tried once; a post that came back empty (deleted, private,
a shape we can't read) is marked so it isn't paid for again.
"""
import json
import re
import threading
import time
import traceback
from datetime import datetime, timezone, timedelta

import db
import comments   # _apify, apify_headroom, reserve_usd, QuotaError, _norm_url

ACTORS = {"facebook": "apify~facebook-posts-scraper",
          "instagram": "apify~instagram-scraper"}
BATCH = 50
RUN_CAP_USD = 1.0
DEFAULTS = {"eng_refresh_enabled": "1",
            "eng_refresh_platforms": "facebook,instagram",
            "eng_refresh_age_h": "72",
            "eng_refresh_daily_usd": "5",
            # Posts older than this many days when they become due are left
            # alone (nothing before the job existed gets back-filled).
            "eng_refresh_max_age_d": "10",
            "eng_refresh_from": "2026-11-26"}
STATE = {"running": False, "last_run": None, "last_error": "", "current": ""}
_lock = threading.Lock()


def _s(key):
    return db.get_setting(key, DEFAULTS.get(key, "")) or DEFAULTS.get(key, "")


def _f(key):
    try:
        return float(_s(key))
    except ValueError:
        return float(DEFAULTS[key])


def init():
    with db._lock, db._conn() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(seen_post)")}
        if "eng_refreshed" not in cols:   # when the 3-day re-read ran
            c.execute("ALTER TABLE seen_post ADD COLUMN eng_refreshed TEXT")
        if "eng_refresh_ok" not in cols:  # 1 = counts came back, 0 = empty
            c.execute("ALTER TABLE seen_post ADD COLUMN eng_refresh_ok INTEGER")
        for k, v in DEFAULTS.items():
            c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))


# ───────────────────────────── spend ─────────────────────────────

def _today():
    return datetime.now(comments.TH_TZ).strftime("%Y-%m-%d")


def _spend():
    try:
        d = json.loads(db.get_setting("eng_refresh_spent", "") or "{}")
    except ValueError:
        d = {}
    return d if d.get("day") == _today() else {"day": _today(), "usd": 0.0,
                                               "posts": 0, "ok": 0, "runs": 0}


def _add_spend(usd, posts, ok):
    d = _spend()
    d["usd"] = round(d["usd"] + usd, 4)
    d["posts"] += posts
    d["ok"] += ok
    d["runs"] += 1
    db.set_setting("eng_refresh_spent", json.dumps(d))


# ───────────────────────────── due posts ─────────────────────────────

def _parse(ts):
    try:
        d = datetime.fromisoformat((ts or "").replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def due_posts(limit=None, now=None):
    """FB/IG posts at least age_h old, not re-read yet, not too old."""
    now = now or datetime.now(timezone.utc)
    plats = [p.strip() for p in _s("eng_refresh_platforms").split(",")
             if p.strip() in ACTORS]
    if not plats:
        return []
    age = timedelta(hours=_f("eng_refresh_age_h"))
    oldest = now - timedelta(days=_f("eng_refresh_max_age_d"))
    lo = max(oldest.strftime("%Y-%m-%d"), _s("eng_refresh_from"))
    hi = (now - age + timedelta(days=1)).strftime("%Y-%m-%d")
    with db._conn() as c:
        rows = c.execute(f"""
            SELECT sp.id, ch.platform, sp.post_id, sp.post_url,
                   COALESCE(NULLIF(sp.posted_at,''), sp.scanned_at) AS at
            FROM seen_post sp JOIN channel ch ON ch.id = sp.channel_id
            WHERE ch.platform IN ({",".join("?" * len(plats))})
              AND sp.eng_refreshed IS NULL AND sp.post_url LIKE 'http%'
              AND substr(COALESCE(NULLIF(sp.posted_at,''), sp.scanned_at),1,10)
                  BETWEEN ? AND ?
            ORDER BY at""", (*plats, lo, hi)).fetchall()
    out = []
    for r in rows:
        d = _parse(r["at"])
        if d and oldest <= d <= now - age:
            out.append(dict(r))
            if limit and len(out) >= limit:
                break
    return out


# ───────────────────────────── shaping ─────────────────────────────

def _num(v):
    """123 / "123" / "1.2K" / "3M" / {"count": 5} -> int, else None."""
    if isinstance(v, dict):
        v = v.get("count")
    if v is None or isinstance(v, bool) or v == "":
        return None
    if isinstance(v, (int, float)):
        return int(v)
    m = re.fullmatch(r"\s*([\d.,]+)\s*([KkMm]?)\s*", str(v))
    if not m:
        return None
    try:
        n = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return int(n * {"k": 1e3, "m": 1e6}.get(m.group(2).lower(), 1))


def _first(*vals):
    for v in vals:
        n = _num(v)
        if n is not None:
            return n
    return None


def fb_metrics(it):
    """A FB post comes back in one of three shapes: a normal post (likes /
    comments / shares), a reel (unified_reactors / total_comment_count /
    share_count_reduced) or a video (reaction_count / view renderer)."""
    vv = ((it.get("video_view_count_renderer") or {}).get("feedback") or {})
    m = {"views": _first(it.get("viewsCount"), it.get("videoPostViewCount"),
                         vv.get("video_post_view_count"), vv.get("video_view_count")),
         "likes": _first(it.get("likes"), it.get("unified_reactors"),
                         it.get("likers"), it.get("reaction_count"),
                         it.get("i18n_reaction_count")),
         "comments": _first(it.get("comments") if not isinstance(it.get("comments"), list) else None,
                            it.get("total_comment_count")),
         "shares": _first(it.get("shares"), it.get("share_count_reduced")),
         "saves": None}
    if not m["views"]:   # FB answers 0 views for photo/text posts — not a count
        m["views"] = None
    return m


def ig_metrics(it):
    likes = _num(it.get("likesCount"))
    return {"views": _first(it.get("videoPlayCount"), it.get("videoViewCount")),
            "likes": likes if likes is None or likes >= 0 else None,
            "comments": _num(it.get("commentsCount")),
            "shares": None, "saves": None}


def _ig_code(u):
    m = re.search(r"instagram\.com/(?:[^/]+/)?(?:p|reel|reels|tv)/([^/?#]+)", u or "")
    return m.group(1) if m else ""


# ───────────────────────────── one batch ─────────────────────────────

def run_batch(platform, posts):
    """Re-read one batch of posts of one platform. Returns (usd, ok)."""
    if platform == "facebook":
        key = lambda u: comments._norm_url("facebook", u)
        by = {}
        for p in posts:
            by.setdefault(key(p["post_url"]), []).append(p)
        payload = {"startUrls": [{"url": u} for u in
                                 dict.fromkeys(p["post_url"] for p in posts)],
                   "resultsLimit": len(posts) + 5}
    else:
        key = _ig_code
        by = {}
        for p in posts:
            by.setdefault(_ig_code(p["post_url"]) or p["post_url"], []).append(p)
        payload = {"directUrls": list(dict.fromkeys(p["post_url"] for p in posts)),
                   "resultsType": "posts", "resultsLimit": 1,
                   "addParentData": False}
    items, usd = comments._apify(ACTORS[platform], payload, RUN_CAP_USD,
                                 timeout=1800)
    got = {}
    for it in items:
        if it.get("error"):
            continue
        if platform == "facebook":
            src = it.get("facebookUrl") or it.get("inputUrl") or it.get("url") or ""
            m = fb_metrics(it)
        else:
            src = it.get("inputUrl") or it.get("url") or ""
            m = ig_metrics(it)
            if not by.get(key(src)) and it.get("shortCode") in by:
                src = f"https://www.instagram.com/p/{it['shortCode']}/"
        if any(v is not None for v in m.values()):
            for p in by.get(key(src)) or []:
                got[p["id"]] = m
    now = datetime.now(timezone.utc).isoformat()
    cols = db.METRIC_COLS
    sets = ", ".join(f"{k}=COALESCE(?,{k})" for k in cols)
    with db._lock, db._conn() as c:
        for p in posts:
            m = got.get(p["id"])
            if m:
                c.execute(f"UPDATE seen_post SET {sets}, eng_at=?, "
                          "eng_refreshed=?, eng_refresh_ok=1 WHERE id=?",
                          (*[m.get(k) for k in cols], now, now, p["id"]))
            else:
                c.execute("UPDATE seen_post SET eng_refreshed=?, "
                          "eng_refresh_ok=0 WHERE id=?", (now, p["id"]))
    _add_spend(usd, len(posts), len(got))
    return usd, len(got)


# ───────────────────────────── worker ─────────────────────────────

def run_due(stop=None):
    """Work through every due post, batch by batch, within the money guards."""
    if not _lock.acquire(blocking=False):
        return {"error": "already running"}
    STATE["running"] = True
    done = ok = 0
    usd = 0.0
    try:
        while not (stop and stop.is_set()):
            if _s("eng_refresh_enabled") != "1":
                STATE["current"] = "ปิดอยู่"
                break
            if _spend()["usd"] >= _f("eng_refresh_daily_usd"):
                STATE["current"] = "ถึงเพดานเงินวันนี้แล้ว"
                break
            room = comments.apify_headroom()
            if room is not None and room < comments.reserve_usd():
                STATE["current"] = f"รอเครดิต Apify (เหลือ ${room:.0f})"
                break
            posts = due_posts(BATCH)
            if not posts:
                STATE["current"] = "ครบแล้ว"
                break
            plat = posts[0]["platform"]
            batch = [p for p in posts if p["platform"] == plat]
            STATE["current"] = f"กำลังอ่าน {plat} {len(batch)} โพสต์"
            try:
                u, n = run_batch(plat, batch)
            except comments.QuotaError as e:
                STATE["last_error"] = f"quota: {e}"[:300]
                break
            except Exception as e:
                STATE["last_error"] = f"{plat}: {e}"[:300]
                traceback.print_exc()
                break
            done += len(batch)
            ok += n
            usd += u
            print(f"[eng_refresh] {plat}: {n}/{len(batch)} posts ${u:.3f}",
                  flush=True)
    finally:
        STATE["running"] = False
        STATE["last_run"] = {"at": datetime.now(timezone.utc).isoformat(),
                             "posts": done, "ok": ok, "usd": round(usd, 4)}
        _lock.release()
    return STATE["last_run"]


def status():
    return {"enabled": _s("eng_refresh_enabled") == "1",
            "platforms": _s("eng_refresh_platforms"),
            "age_h": _f("eng_refresh_age_h"),
            "daily_usd": _f("eng_refresh_daily_usd"),
            "due": len(due_posts()),
            "today": _spend(), **STATE}


def worker_thread(stop):
    init()
    stop.wait(120)
    while not stop.is_set():
        try:
            run_due(stop)
        except Exception:
            traceback.print_exc()
        stop.wait(1800)   # posts turn 3 days old all day long — look every 30 min
