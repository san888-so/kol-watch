"""Work queue for the home page: every competitor post as one job with a step.

    new   waiting for a verdict (hit is new, nobody pressed คู่แข่ง / ผ่าน)
    tell  confirmed competitor, the KOL has not been told yet
    wait  the KOL was told, the post is still up
    gone  the post is gone (or the competitor name was edited out)

Nothing is stored twice: the step is worked out from `hit` (status, verdict)
and `takedown` (team sheet status + the real check). One job ("case") groups
  - every keyword found in the same post, and
  - the same content posted by the same KOL on several platforms,
so the team decides once. Buttons act on all links of the case that are at
that step. A verdict pressed here is saved like one pressed on a LINE card.
Every press is broadcast to LINE by main.py (stepnotify), after a short
hold so an undo sends nothing.
"""
import re
import secrets
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone

import db
import matcher
import takedown

STEPS = ("new", "tell", "wait", "gone")
# What the team decided in the sheet: nothing to ask the KOL for.
SHEET_SKIP = ("ไม่ต้องแจ้ง", "อนุโลม")
GONE_DAYS = 30
SAME_CHARS = 40      # same first characters of the caption = same content
SAME_MIN = 20        # shorter captions are too generic to compare
SAME_DAYS = 7
# action -> the step a link must be at
ACTIONS = {"competitor": "new", "pass": "new", "told": "tell", "removed": "wait"}

_HIT_COLS = ("handle_status", "verdict", "verdict_by", "verdict_at",
             "contacted_at", "contacted_by", "removed_at")
_TD_COLS = ("state", "brand_still", "note", "checked_at", "gone_at")
_AI_COLS = ("human_verdict", "human_by", "human_at")
_act_lock = threading.Lock()
_UNDO = {}           # token -> [(table, id column, id, before, after)]
_INFO = {}           # token -> (action, posts) for the LINE message
_UNDO_MAX = 200


def _now():
    return datetime.now(timezone.utc)


def _parse(s):
    try:
        d = datetime.fromisoformat((s or "").strip().replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _days(a, b):
    a, b = _parse(a), _parse(b)
    return max(0, (b - a).days) if a and b else None


def _norm(caption):
    s = re.sub(r"https?:\S+", "", (caption or "").lower())
    return re.sub(r"[\W_]+", "", s)[:SAME_CHARS]


def _post_key(url, platform):
    """takedown.post_key, or None when the link carries no post id (then it
    may be a profile link, which would merge unrelated posts)."""
    k = takedown.post_key(url, platform)
    return None if k == f"{platform}:{url or ''}" else k


def _brands(keywords):
    out = []
    for k in keywords:
        k = (k or "").strip()
        parts = k[3:].split(",") if k.startswith("AI:") else [k]
        for p in (x.strip() for x in parts):
            if p and p.lower() not in (o.lower() for o in out):
                out.append(p)
    return out


# ───────────────────────────── links ─────────────────────────────
def _step(hits, td):
    """Step of one link, or None when there is nothing to do with it."""
    td = td or {}
    sheet = td.get("sheet_status")
    v = takedown.verdict(td) if td else "unknown"
    told = sheet in takedown.NOTIFIED or any(
        h["handle_status"] == "contacted" for h in hits)
    removed = [h for h in hits if h["handle_status"] == "removed"]

    if v in ("gone", "edited") and (hits or told):
        if hits and all(h["handle_status"] == "ignored" for h in hits):
            return None
        return "gone"
    if sheet in SHEET_SKIP:
        return None
    if removed:
        # Marked removed by hand, but a later check opened the post.
        at = max((h["removed_at"] or "" for h in removed), default="")
        if v == "live" and (td.get("checked_at") or "") > at:
            return "wait"
        return "gone"
    open_ = [h for h in hits if h["handle_status"] == "new"]
    if hits and all(h["handle_status"] in ("ignored", "backfill") for h in hits):
        return None
    if told:
        return "wait"
    if any(not h["verdict"] for h in open_):
        return "new"
    if any(h["verdict"] == "competitor" for h in open_):
        return "tell"
    return None


def _links():
    takedown.init()
    with db._conn() as c:
        hits = [dict(r) for r in c.execute("""
            SELECT h.*, s.id AS seen_id, s.caption FROM hit h
            LEFT JOIN seen_post s ON s.channel_id=h.channel_id
                                 AND s.post_id=h.post_id
            WHERE h.kind='competitor' ORDER BY h.id""")]
        tds = [dict(r) for r in c.execute("SELECT * FROM takedown ORDER BY id")]
    by_td = {}
    for t in tds:
        by_td.setdefault(_post_key(t["url"], t["platform"]) or t["url"], t)

    posts = {}
    for h in hits:
        key = (_post_key(h["post_url"], h["platform"])
               or f"{h['channel_id']}|{h['post_id']}")
        posts.setdefault((h["kol_name"], key), []).append(h)

    out, used = [], set()
    for (kol, key), hs in posts.items():
        td = by_td.get(key) or by_td.get(hs[0]["post_url"])
        if td:
            used.add(td["id"])
        step = _step(hs, td)
        if step:
            out.append(_link(step, kol, hs, td))
    for td in tds:
        if td["id"] in used:
            continue
        step = _step([], td)
        if step:
            out.append(_link(step, td["kol"], [], td))
    return out


def _first(values, pick=min):
    vs = [v for v in values if v]
    return pick(vs) if vs else None


def _link(step, kol, hits, td):
    td = td or {}
    h0 = hits[0] if hits else {}
    # Show the hits that are still open first: they are what is being decided.
    show = [h for h in hits if h["handle_status"] != "ignored"] or hits
    told_at = _first([h["contacted_at"] for h in hits] + [td.get("notified_at")])
    removed_at = _first([h["removed_at"] for h in hits] + [td.get("gone_at")])
    ai = next((h["matched_keyword"] for h in show
               if (h["matched_keyword"] or "").startswith("AI:")), None)
    snippet = (show[0]["snippet"] if show else td.get("snippet")) or ""
    return {
        "id": f"h{h0['id']}" if hits else f"t{td['id']}",
        "step": step, "kol": kol or "", "platform": h0.get("platform") or td.get("platform"),
        "url": h0.get("post_url") or td.get("url") or "",
        "post": next((h["seen_id"] for h in hits if h["seen_id"]), None),
        "brands": _brands([h["matched_keyword"] for h in show] or [td.get("brand")]),
        "keywords": [h["matched_keyword"] for h in show],
        "text": snippet,
        "why": "link" if snippet.startswith("ลิงก์ในโพสต์พาไป") else
               "ai" if ai else "sheet" if not hits else "word",
        "detected_at": _first([h["detected_at"] for h in hits]),
        "posted_at": h0.get("posted_at") or (td.get("posted_date") or "")[:10],
        "told_at": told_at, "removed_at": removed_at if step == "gone" else None,
        "edited": step == "gone" and takedown.verdict(td) == "edited" if td else False,
        "verdict_by": next((h["verdict_by"] for h in show if h["verdict"]), None),
        "check": {"state": takedown.verdict(td), "at": td.get("checked_at")}
                 if td.get("checked_at") else None,
        "_norm": _norm(h0.get("caption")),
        "_hits": [h["id"] for h in hits], "_td": td.get("id"),
    }


# ───────────────────────────── cases ─────────────────────────────
def _group(links):
    """Same KOL + same start of caption + posted within a week = one case."""
    cases, by_text = [], {}
    for ln in sorted(links, key=lambda x: x["posted_at"] or ""):
        home = None
        if len(ln["_norm"]) >= SAME_MIN:
            k = (ln["kol"], ln["_norm"])
            for case in by_text.get(k, []):
                gap = _days(case[0]["posted_at"], ln["posted_at"])
                if gap is not None and gap <= SAME_DAYS:
                    home = case
                    break
            if home is None:
                home = []
                cases.append(home)
                by_text.setdefault(k, []).append(home)
        else:
            home = []
            cases.append(home)
        home.append(ln)
    return cases


def _case(links, now):
    step = next(s for s in STEPS if any(x["step"] == s for x in links))
    at = [x for x in links if x["step"] == step]
    iso = now.isoformat()
    told = _first([x["told_at"] for x in at])
    removed = _first([x["removed_at"] for x in at], max)
    return {
        "id": at[0]["id"], "step": step, "kol": at[0]["kol"],
        "brands": _brands([b for x in at for b in x["brands"]]),
        "text": at[0]["text"], "why": at[0]["why"],
        "detected_at": _first([x["detected_at"] for x in at]),
        "posted_at": _first([x["posted_at"] for x in at]),
        "verdict_by": at[0]["verdict_by"], "told_at": told, "removed_at": removed,
        "waited_days": _days(told, iso) if step == "wait" else None,
        "took_days": _days(told, removed) if step == "gone" else None,
        "links": [{k: v for k, v in x.items()
                   if k in ("id", "step", "platform", "url", "post", "edited", "check")}
                  for x in sorted(links, key=lambda x: STEPS.index(x["step"]))],
    }


def build():
    now = _now()
    since = (now - timedelta(days=GONE_DAYS)).isoformat()
    links = _links()
    cases = []
    for group in _group(links):
        case = _case(group, now)
        if case["step"] == "gone" and (case["removed_at"] or "") < since:
            continue                 # old, or removed before dates were kept
        cases.append(case)
    cases.sort(key=lambda x: x["detected_at"] or x["posted_at"] or "", reverse=True)
    by = {s: [x for x in cases if x["step"] == s] for s in STEPS}
    # Longest wait first; jobs whose notice date is unknown go last.
    by["wait"].sort(key=lambda x: x["told_at"] or "9")
    by["gone"].sort(key=lambda x: x["removed_at"] or "", reverse=True)

    took = sorted(x["took_days"] for x in by["gone"] if x["took_days"] is not None)
    chase = {}
    for x in cases:
        for ln in x["links"]:
            if ln["step"] in ("wait", "gone"):
                r = chase.setdefault(x["kol"], {"kol": x["kol"], "up": 0, "gone": 0})
                r["up" if ln["step"] == "wait" else "gone"] += 1
    return {
        "steps": {s: {"cases": len(by[s]),
                      "links": sum(ln["step"] == s for x in by[s] for ln in x["links"])}
                  for s in STEPS},
        "median_days": took[(len(took) - 1) // 2] if took else None,
        "items": [x for s in STEPS for x in by[s]],
        "chase": sorted((r for r in chase.values() if r["up"]),
                        key=lambda r: (-r["up"], r["kol"])),
        "brands": _top_brands(since),
        "terms": matcher.get_watchlist(),
        "gone_days": GONE_DAYS,
    }


def _top_brands(since):
    """Competitors in confirmed posts found in the last 30 days."""
    with db._conn() as c:
        rows = c.execute("""SELECT DISTINCT channel_id, post_id, matched_keyword
            FROM hit WHERE kind='competitor' AND detected_at>=?
              AND handle_status!='ignored'
              AND (verdict='competitor' OR handle_status IN ('contacted','removed'))""",
                         (since,)).fetchall()
    n = Counter(b for r in rows for b in _brands([r["matched_keyword"]]))
    return [{"brand": b, "posts": v} for b, v in n.most_common(6)]


# ───────────────────────────── buttons ─────────────────────────────
def _snap(c, hit_ids, td_ids):
    """Current values of every row an action can touch."""
    out = {}
    for i in hit_ids:
        r = c.execute(f"SELECT {','.join(_HIT_COLS)}, channel_id, post_id "
                      "FROM hit WHERE id=?", (i,)).fetchone()
        out[("hit", "id", i)] = {k: r[k] for k in _HIT_COLS}
        a = c.execute(f"""SELECT seen_post_id, {','.join(_AI_COLS)} FROM ai_review
            WHERE seen_post_id IN (SELECT id FROM seen_post
                                   WHERE channel_id=? AND post_id=?)""",
                      (r["channel_id"], r["post_id"])).fetchone()
        if a:
            out[("ai_review", "seen_post_id", a["seen_post_id"])] = {
                k: a[k] for k in _AI_COLS}
    for i in td_ids:
        r = c.execute(f"SELECT {','.join(_TD_COLS)} FROM takedown WHERE id=?",
                      (i,)).fetchone()
        out[("takedown", "id", i)] = dict(r)
    return out


def act(action, ids, who):
    """Press a button on links `ids` (from build()). Links that moved to
    another step since the page was loaded are left alone and reported."""
    need = ACTIONS.get(action)
    ids = set(ids or [])
    if not need or not ids:
        return {"error": "action (%s) + links required" % "|".join(ACTIONS)}, 400
    with _act_lock:
        links = [x for x in _links() if x["id"] in ids and x["step"] == need]
        if not links:
            return {"error": "stale"}, 409
        hit_ids = [i for x in links for i in x["_hits"]]
        td_ids = [x["_td"] for x in links if x["_td"]]
        with db._conn() as c:
            before = _snap(c, hit_ids, td_ids)
        now = _now().isoformat()
        if action in ("competitor", "pass"):
            for x in links:
                todo = [i for i in x["_hits"]
                        if before[("hit", "id", i)]["handle_status"] == "new"
                        and not before[("hit", "id", i)]["verdict"]]
                # One call per post: set_verdict copies the verdict to the
                # AI review of the first hit's post only.
                db.set_verdict(todo, action, who)
        else:
            status = "contacted" if action == "told" else "removed"
            for i in hit_ids:
                if before[("hit", "id", i)]["handle_status"] != "ignored":
                    db.set_hit_status(i, status, who)
            if action == "removed":
                takedown.mark_gone(td_ids, who, now)
        with db._conn() as c:
            after = _snap(c, hit_ids, td_ids)
        token = secrets.token_urlsafe(9)
        _UNDO[token] = [(k, before[k], after[k]) for k in before
                        if before[k] != after[k]]
        posts = [{"kol": x["kol"], "platform": x["platform"], "brands": x["brands"]}
                 for x in links]
        _INFO[token] = (action, posts)
        while len(_UNDO) > _UNDO_MAX:
            old = next(iter(_UNDO))
            _UNDO.pop(old)
            _INFO.pop(old, None)
    return {"ok": True, "links": len(links), "skipped": len(ids) - len(links),
            "undo": token, "posts": posts}, 200


def undo(token):
    """Put back exactly what one button press changed. Rows someone changed
    again after that press keep the newer value."""
    with _act_lock:
        changes = _UNDO.pop(token or "", None)
        info = _INFO.pop(token or "", None)
        if changes is None:
            return {"error": "expired"}, 409
        kept = 0
        with db._lock, db._conn() as c:
            for (table, col, rid), old, new in changes:
                cols = list(old)
                cur = c.execute(
                    f"UPDATE {table} SET {','.join(k + '=?' for k in cols)} "
                    f"WHERE {col}=? AND {' AND '.join(k + ' IS ?' for k in cols)}",
                    [old[k] for k in cols] + [rid] + [new[k] for k in cols])
                kept += cur.rowcount == 0
    action, posts = info or (None, [])
    return {"ok": True, "kept": kept, "action": action, "posts": posts}, 200
