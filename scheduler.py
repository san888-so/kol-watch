"""Watch runner — scan all channels for new posts, match keywords, alert.

Fires at each time in the run_times setting (default 08:00,16:00). Each run:
per channel -> collect recent posts -> skip already-seen (incremental) ->
keyword scan -> on hit: record + immediate LINE push. End of run: digest.
"""
import json
import threading
import traceback
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
try:
    from zoneinfo import ZoneInfo
    TH_TZ = ZoneInfo("Asia/Bangkok")
except Exception:  # pragma: no cover  — fall back to a fixed +07:00 offset
    from datetime import timezone as _tz, timedelta as _td
    TH_TZ = _tz(_td(hours=7))

import db
import matcher
import notify_line
import alert_card
import collectors
import dca_report
import linkcheck

PROGRESS = {"running": False, "current": "", "done": 0, "total": 0,
            "last_run": None, "summary": ""}

# Set by the Stop button; run_once checks it between channels and bails out.
_STOP = threading.Event()


def request_stop():
    if PROGRESS["running"]:
        _STOP.set()
        return True
    return False


# Cheap health-check: probe every channel with limit=1, record pass/empty/error
# per channel without writing seen_post/hit. Used to find Sheet links that
# error or return no posts (dead URLs, private accounts, broken handles).
HEALTH = {"running": False, "done": 0, "total": 0, "results": []}


def run_health_check():
    if HEALTH["running"]:
        return
    HEALTH.update(running=True, done=0, total=0, results=[])
    channels = db.list_channels()
    HEALTH["total"] = len(channels)
    try:
        for ch in channels:
            try:
                posts = collectors.collect(ch, limit=1, windowed=False)
                n = len(posts)
                HEALTH["results"].append({
                    "kol": ch["kol_name"], "platform": ch["platform"],
                    "url": ch["profile_url"],
                    "status": "ok" if n > 0 else "empty",
                    "count": n, "error": ""})
            except Exception as e:
                HEALTH["results"].append({
                    "kol": ch["kol_name"], "platform": ch["platform"],
                    "url": ch["profile_url"],
                    "status": "error", "count": 0,
                    "error": str(e)[:200]})
            HEALTH["done"] += 1
    finally:
        HEALTH["running"] = False


# LINE text bubble cap = 5000 chars; leave headroom for the rejoin header.
_BUBBLE_CHAR_CAP = 4500


def _post_time_th(s):
    """Render a post's posted_at string as 'HH:MM น. DD/MM' in Bangkok time.
    Empty / date-only -> the date as-is."""
    if not s:
        return "—"
    if len(s) == 10 and s.count("-") == 2:  # YYYY-MM-DD only
        return s
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        d = d.astimezone(TH_TZ)
        if d.year != datetime.now(TH_TZ).year:   # say the year if not this one
            return d.strftime("%d/%m/") + str(d.year + 543)[-2:]
        return d.strftime("%H:%M น. %d/%m")
    except Exception:
        return s[:16]


def _build_brand_bubbles(hits):
    """Group brand-hits by KOL and pack into LINE bubbles (text bubbles cap
    ~5000 chars; we use 4500). Each bubble carries N KOLs (user-configured),
    auto-splitting earlier if a bubble would exceed the char cap."""
    try:
        kols_per_bubble = max(1, int(db.get_setting("brand_kols_per_bubble", "5")))
    except ValueError:
        kols_per_bubble = 5
    stamp = datetime.now(TH_TZ).strftime("%d/%m %H:%M")

    by_kol = OrderedDict()
    for h in hits:
        by_kol.setdefault(h["kol_name"], []).append(h)

    def head(n, total):
        return (f"📊 รายงานแบรนด์ลูกค้า — {stamp} (GMT+7)\n"
                f"เจอ {total} โพสต์ จาก {len(by_kol)} KOL"
                + (f"  (ส่วน {n})" if n > 1 else "")
                + "\n────────\n")

    bubbles, part = [], 1
    body, packed = "", 0
    total_hits = len(hits)
    idx = 0
    for kol, entries in by_kol.items():
        idx += 1
        block = f"\n{idx}. {kol}\n"
        for e in entries:
            block += (f"   • [{e['matched_keyword']}] {e['platform']} "
                      f"{_post_time_th(e.get('posted_at',''))}\n"
                      f"     {e['post_url']}\n")
        first = (packed == 0)
        prospective = (head(part, total_hits) if first else "") + body + block
        if (not first and (packed >= kols_per_bubble
                           or len(prospective) > _BUBBLE_CHAR_CAP)):
            bubbles.append(head(part, total_hits) + body)
            part += 1
            body, packed = block, 1
        else:
            body += block
            packed += 1
    if body:
        bubbles.append(head(part, total_hits) + body)
    return bubbles


_PLAT_TH = {"facebook": "FB", "instagram": "IG", "tiktok": "TikTok",
            "youtube": "YouTube", "x": "X", "lemon8": "Lemon8",
            "threads": "Threads"}
_DIGEST_MAX_POSTS = 15


def _blocked_lines(blocked_list):
    """Short list under "❌ เช็กไม่ได้": one line per KOL with the failed
    socials, e.g. "   • ม้าเฉียว — FB, X" (San, 22 Nov 2026)."""
    by_kol = {}
    for b in blocked_list:
        plats = by_kol.setdefault(b["kol"], [])
        name = _PLAT_TH.get(b["platform"], b["platform"])
        if name not in plats:
            plats.append(name)
    out = [f"   • {k} — {', '.join(v)}"
           for k, v in list(by_kol.items())[:_DIGEST_MAX_POSTS]]
    rest = len(by_kol) - _DIGEST_MAX_POSTS
    if rest > 0:
        out.append(f"   …และอีก {rest} คน")
    return "\n".join(out)


def _competitor_post_lines(posts):
    """Digest block: one numbered entry per post (not per keyword), so the
    team can follow up each post. Capped to keep the LINE text under 5000."""
    out = ["────────", "โพสต์ที่เจอคำคู่แข่ง (แยกทีละโพสต์):"]
    for i, c in enumerate(posts[:_DIGEST_MAX_POSTS], 1):
        when = _post_time_th(c.get("posted_at", ""))
        out.append(f"{i}. {c['kol']} · {_PLAT_TH.get(c['platform'], c['platform'])}"
                   + (f" · {when}" if when and when != "—" else "")
                   + (" · โพสต์เก่า (เพิ่งเจอ)" if c.get("old") else ""))
        out.append(f"   คำที่เจอ: {', '.join(c['keywords'])}")
        if c.get("url"):
            out.append(f"   {c['url']}")
    rest = len(posts) - _DIGEST_MAX_POSTS
    if rest > 0:
        out.append(f"…และอีก {rest} โพสต์ ดูในหน้าเว็บ แท็บเจอคำคู่แข่ง")
    out.append("────────")
    return "\n".join(out)


def _push_keyword_card(ch, p, matches, unbranded_wl, hit_ids=()):
    """Send one alert card for a post's keyword matches (same layout as the
    AI card). Broad topic words alone (หุ้นนอก ...) get the orange
    'เฝ้าระวัง' card; a competitor name gets the red 'ด่วน' card."""
    named = [f for f in matches if f["keyword"] not in (unbranded_wl or {})]
    broad = not named
    words = []
    for f in matches:
        w = f.get("variant") or f["keyword"]
        if w not in words:
            words.append(w)
    if broad:
        sig = next((f.get("promo_signal") for f in matches
                    if f.get("promo_signal")), "")
        why = ("เจอคำกว้างในรายการเฝ้าระวัง + คำชวนสมัคร/ลิงก์"
               + (f" ({sig})" if sig else "")
               + " และโพสต์ไม่มีชื่อ Webull · ยังไม่รู้ว่าชวนใช้เจ้าไหน AI จะอ่านซ้ำ")
    else:
        why = "ชื่อคู่แข่งในรายการตรงกับแคปชัน/แฮชแท็กของโพสต์"
    post = {"kol": ch["kol_name"], "platform": ch["platform"],
            "post_url": p.get("url", ""), "posted_at": p.get("posted_at", ""),
            "scanned_at": datetime.now(timezone.utc).isoformat(),
            "exclusivity": ch.get("kol_exclusivity", "")}
    alt, bubble = alert_card.build(
        post, source="keyword",
        competitors=[f["keyword"] for f in named], words=words, why=why,
        evidence=matches[0].get("snippet", ""), broad=broad,
        hit_ids=hit_ids)
    ok, _ = notify_line.push_flex(alt, bubble)
    if not ok:  # Flex refused for any reason -> fall back to the old text
        f = matches[0]
        ok, _ = notify_line.push_hit({
            "kol_name": ch["kol_name"], "platform": ch["platform"],
            "matched_keyword": ", ".join(m["keyword"] for m in matches),
            "post_url": p.get("url", ""), "snippet": f.get("snippet", "")})
    return ok


def _is_old_post(posted_at):
    """True when the post is older than `competitor_alert_max_age_days`
    (default 30). A post with no date counts as new (alert, to be safe)."""
    if not posted_at:
        return False
    try:
        days = int(db.get_setting("competitor_alert_max_age_days", "30") or "30")
    except ValueError:
        days = 30
    try:
        d = datetime.fromisoformat(posted_at.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
    except Exception:
        return False
    return datetime.now(timezone.utc) - d > timedelta(days=days)


# Errors a retry cannot fix (FB profile shown to friends only, quota out).
_NO_RETRY = ("not_available", "only shared it", "hard limit",
             "platform-feature-disabled", "monthly usage",
             "restricted profile", "ไม่พบบัญชี", "relay:")


def _collect_with_retry(ch, limit):
    """Exclusive KOLs must be fully covered: a failed or empty fetch is
    tried again (San, 21 Nov 2026 — "ถ้าใครโหลดได้ไม่ครบ ให้โหลดซ้ำ").
    Scrapers fail transiently (X search outage, TikTok/Lemon8 empty pages
    that load fine an hour later), so wait a bit between tries."""
    is_excl = "non" not in (ch.get("kol_exclusivity") or "").lower()
    try:
        retries = int(db.get_setting("exclusive_retries", "2") or "2")
    except ValueError:
        retries = 2
    delays = [10, 45, 90][:retries] if is_excl else []
    for attempt in range(len(delays) + 1):
        try:
            return collectors.collect(ch, limit=limit)
        except Exception as e:
            msg = str(e).lower()
            if (attempt >= len(delays) or _STOP.is_set()
                    or any(k in msg for k in _NO_RETRY)):
                raise
            print(f"[retry] {ch['kol_name']} / {ch['platform']} try "
                  f"{attempt + 2}: {str(e)[:120]}", flush=True)
            _STOP.wait(delays[attempt])


def run_once(triggered_by="manual", only_before=None, exclusive_only=False):
    if PROGRESS["running"]:
        return {"error": "already running"}
    PROGRESS.update(running=True, done=0, current="", summary="")
    _STOP.clear()
    stopped = False
    # Only scan platforms the operator enabled (cost control — e.g. drop
    # Facebook, which is ~80% of the Apify bill, when budget is tight).
    enabled = {p.strip() for p in
               (db.get_setting("scan_platforms",
                               "youtube,lemon8,tiktok,instagram,facebook,x,threads")
                or "").split(",") if p.strip()}
    channels = [c for c in db.list_channels() if c["platform"] in enabled]
    if exclusive_only:  # "เฝ้าเข้ม" hourly round: Exclusive KOLs only
        channels = [c for c in channels
                    if "non" not in (c.get("kol_exclusivity") or "").lower()]
    if only_before:  # resuming a scan a restart cut off: skip channels done
        channels = [c for c in channels
                    if not c.get("last_checked") or c["last_checked"] < only_before]
    PROGRESS["total"] = len(channels)
    # Marker so a restart (deploy, crash) mid-scan can resume on boot.
    run_started = only_before or datetime.now(timezone.utc).isoformat()
    db.set_setting("scan_running_since", run_started)
    db.set_setting("scan_running_excl", "1" if exclusive_only else "")
    run_id = None
    try:
        run_id = db.start_run(triggered_by,
                              "resume" if only_before else
                              ("exclusive" if exclusive_only else "all"),
                              len(channels))
    except Exception:
        traceback.print_exc()
    try:
        limit = int(db.get_setting("posts_per_check", "3") or "3")
    except ValueError:
        limit = 3

    new_posts = hits = blocked = fetched = brand_new = 0
    blocked_list = []  # for the scan log: which channels failed this round
    run_status = "error"
    comp_posts = []   # one entry per post with a new competitor hit (digest list)
    brand_wl = matcher.get_client_brands()
    unbranded_wl = matcher.get_unbranded_watchlist()
    comp_wl = matcher.get_watchlist()
    def _fetch(ch):
        posts = _collect_with_retry(ch, limit)
        # A busy X account can tweet more than one page between two
        # scans (ม้าเฉียว / SundayBoyInvest: 50-80 a day). If not one of
        # the fetched tweets was seen before, older ones may be missing:
        # read a bigger page once (San, 22 Nov 2026 — full coverage).
        # Same for TikTok / Lemon8 / Threads, which read only the last few
        # posts: if every one is new the KOL may have posted more since the
        # last round, so read a bigger page once (San, 24 Nov 2026 — every
        # post of every KOL). Facebook / Instagram already read everything
        # since the last check (time window), so they are left out.
        big = {"x": (10, 60), "tiktok": (limit, 30), "lemon8": (limit, 20),
               "threads": (20, 40)}.get(ch["platform"])
        if (big and len(posts or []) >= big[0]
                and not any(db.post_seen(ch["id"], p.get("post_id") or "")
                            for p in posts)):
            try:
                posts = collectors.collect(ch, limit=big[1]) or posts
            except Exception:
                pass
        return posts

    # Fetch several channels at once (San, 22 Nov 2026): one at a time, a
    # slow X scraper (~40-90s per account) stretched a full round to 1.5h,
    # so the hourly Exclusive rounds in between were skipped. Posts are
    # still processed in channel order below; Lemon8 (Playwright browser)
    # stays on this thread.
    try:
        workers = max(1, int(db.get_setting("scan_workers", "6") or "6"))
    except ValueError:
        workers = 6
    pool = ThreadPoolExecutor(max_workers=workers)
    futs = {i: pool.submit(_fetch, ch) for i, ch in enumerate(channels)
            if ch["platform"] != "lemon8"}
    try:
        for i, ch in enumerate(channels):
            if _STOP.is_set():
                stopped = True
                break
            PROGRESS["current"] = f"{ch['kol_name']} / {ch['platform']}"
            try:
                posts = futs[i].result() if i in futs else _fetch(ch)
            except Exception as e:
                blocked += 1
                blocked_list.append({"kol": ch["kol_name"],
                                     "platform": ch["platform"],
                                     "url": ch["profile_url"],
                                     "error": str(e)[:300]})
                db.update_channel(ch["id"], status="blocked",
                                  last_error=str(e)[:400],
                                  last_checked=datetime.now(timezone.utc).isoformat())
                PROGRESS["done"] += 1
                continue

            fetched += len(posts or [])
            cid = ch.get("_resolved_channel_id")
            if cid and not ch.get("channel_id_cache"):
                db.update_channel(ch["id"], channel_id_cache=cid)

            # Scan every fetched post; skip ones already seen. We deliberately
            # do NOT break at the first seen post: a pinned/old post can sit
            # on top of the feed (esp. FB/IG/X, and apidojo TikTok which
            # doesn't flag pinned), and breaking there would miss the newer
            # posts below it. posts_per_check is small so scanning all is cheap.
            # Competitor scan only applies to Exclusive KOLs (per contract).
            # Brand (client) scan applies to everyone.
            is_excl = "non" not in (ch.get("kol_exclusivity") or "").lower()
            for p in posts:
                pid = p.get("post_id") or ""
                base = (p.get("caption") or "").strip()
                extra = (p.get("extra") or "").strip()
                text = (base + "\n" + extra).strip() if extra else base
                # Dedupe key: the caption, or (empty caption, e.g. a plain
                # FB share) the start of the extra text.
                key = base if len(base) >= 20 else text[:300]
                if not pid:
                    continue
                if db.post_seen(ch["id"], pid, key):
                    # Seen before: just refresh its likes/views/... so the
                    # numbers grow with the post (San, 29 Nov 2026).
                    if p.get("metrics"):
                        try:
                            db.update_metrics(ch["id"], pid, p["metrics"], key)
                        except Exception:
                            traceback.print_exc()
                    continue
                p = dict(p, caption=text)
                new_posts += 1
                found = matcher.scan(p.get("caption", ""),
                                     p.get("hashtags", [])) if is_excl else []
                # Client-brand matches, computed once: used for the brand
                # report below and to decide whether broad topic words count.
                bf = matcher.scan(p.get("caption", ""), p.get("hashtags", []),
                                  watchlist=brand_wl) if brand_wl else []
                # Broad topic words (หุ้นนอก ...) are a hit only on posts
                # that do NOT mention the client — a Webull-sponsored post
                # about US stocks is exactly what we paid for. Skipped when a
                # named competitor already matched (one alert per post is enough).
                # They also need a sign-up/referral/promo signal: a plain
                # article about US stocks is not an alert (the AI reviewer
                # still reads it, so a disguised ad is not lost).
                # Short links / bio-link pages that lead to a competitor's
                # own site ("สมัครที่ลิงก์นี้ bit.ly/..."), even when the
                # caption never names the brand.
                if is_excl:
                    try:
                        found += linkcheck.scan(
                            p.get("caption", ""), comp_wl,
                            skip_brands=[f["keyword"] for f in found])
                    except Exception:
                        traceback.print_exc()
                if is_excl and unbranded_wl and not bf and not found:
                    broad = matcher.scan(p.get("caption", ""),
                                         p.get("hashtags", []),
                                         watchlist=unbranded_wl)
                    sig = matcher.promo_signal(p.get("caption", ""),
                                               p.get("hashtags", [])) if broad else ""
                    if sig:
                        for f in broad:
                            f["promo_signal"] = sig
                        found += broad
                db.mark_seen(ch["id"], pid, p.get("url", ""),
                             p.get("posted_at", ""),
                             caption=p.get("caption", ""),
                             hashtags=p.get("hashtags", []),
                             matched=bool(found),
                             subtitle_url=p.get("subtitle_url", ""),
                             metrics=p.get("metrics"))
                new_hits = []   # (hit id, match) — one LINE card per post
                for f in found:
                    # Skip if this post+keyword was already flagged (any
                    # status) — no duplicate alerts, incl. ones marked
                    # contacted/removed and Lemon8 re-detections.
                    if db.hit_exists_for(ch["id"], f["keyword"],
                                         p.get("url", ""), pid):
                        continue
                    hid = db.add_hit(
                        ch["id"], ch["kol_name"], ch["platform"],
                        p.get("url", ""), pid, p.get("posted_at", ""),
                        f["keyword"], f["snippet"], kind="competitor")
                    if hid:
                        hits += 1
                        new_hits.append((hid, f))
                if new_hits:
                    comp_posts.append({
                        "kol": ch["kol_name"], "platform": ch["platform"],
                        "url": p.get("url", ""),
                        "posted_at": p.get("posted_at", ""),
                        "keywords": list(dict.fromkeys(
                            f["keyword"] for _, f in new_hits)),
                    })
                    # An old post found only now (a channel just added, or a
                    # scraper reaching further back) is not "urgent": it is
                    # kept on the web page and in the round summary, but no
                    # red card (San, 22 Nov 2026 — 2025 videos alerted at 1am).
                    if _is_old_post(p.get("posted_at", "")):
                        comp_posts[-1]["old"] = True
                    elif _push_keyword_card(ch, p, [f for _, f in new_hits],
                                            unbranded_wl,
                                            [h for h, _ in new_hits]):
                        for hid, _ in new_hits:
                            db.mark_notified(hid)

                # ---- Client-brand report (no immediate push; batched at end) ----
                if brand_wl:
                    for f in bf:
                        if db.hit_exists_for(ch["id"], f["keyword"],
                                             p.get("url", ""), pid):
                            continue
                        if db.add_hit(ch["id"], ch["kol_name"], ch["platform"],
                                      p.get("url", ""), pid,
                                      p.get("posted_at", ""),
                                      f["keyword"], f["snippet"],
                                      kind="brand"):
                            brand_new += 1

            _now_iso = datetime.now(timezone.utc).isoformat()
            db.update_channel(ch["id"], status="ok", last_error="",
                              last_checked=_now_iso, last_ok=_now_iso)
            PROGRESS["done"] += 1

        # ---- Brand report digest (batched, grouped by KOL) ----
        # Only LINE-alert posts dated within the recency window — Apify
        # occasionally returns the same old post with a different URL form,
        # which we register as a new hit because we can't dedupe it without
        # the canonical post_id. Silently archive those older "rediscoveries".
        brand_pending = db.unnotified_brand_hits()
        try:
            max_age_days = int(db.get_setting("brand_digest_max_age_days", "3"))
        except ValueError:
            max_age_days = 3
        cutoff_date = (datetime.now(TH_TZ) - timedelta(days=max_age_days)).date()
        fresh, stale = [], []
        for h in brand_pending:
            pa = (h.get("posted_at") or "")[:10]
            try:
                d = datetime.strptime(pa, "%Y-%m-%d").date()
            except ValueError:
                d = None
            (fresh if (d is None or d >= cutoff_date) else stale).append(h)
        for h in stale:           # archive without LINE
            db.mark_notified(h["id"])
        brand_sent = 0
        if fresh and not stopped:
            bubbles = _build_brand_bubbles(fresh)
            ok, _ = notify_line.send_texts(bubbles)
            if ok:
                for h in fresh:
                    db.mark_notified(h["id"])
                brand_sent = len(fresh)

        stamp = datetime.now(TH_TZ).strftime("%Y-%m-%d %H:%M")
        head = "🛑 หยุดโดยผู้ใช้" if stopped else "📋 KOL Watch"
        scanned = f"{PROGRESS['done']}/{len(channels)}" if stopped else str(len(channels))
        total_kols = len({c["kol_name"] for c in channels})
        brand_label = " / ".join(brand_wl.keys()) or "แบรนด์ลูกค้า"
        summary = (
            f"{head} — รอบ {stamp} ({triggered_by})\n"
            f"ช่องที่สแกน: {scanned}\n"
            f"จากทั้งหมด KOL: {total_kols}\n"
            f"โพสต์ใหม่: {new_posts}\n"
            f"⚠️ เจอคำคู่แข่ง: {len(comp_posts)} โพสต์\n"
            f"📊 เจอโพส {brand_label}: {brand_sent}  (เฉพาะโพสต์ลงภายใน {max_age_days} วัน)\n"
        )
        try:
            summary += "\n" + _fetch_status_lines(len(channels), blocked) + "\n"
        except Exception:
            traceback.print_exc()
        summary += f"❌ เช็กไม่ได้: {blocked}"
        if blocked_list:
            summary += "\n" + _blocked_lines(blocked_list)
        if comp_posts:
            summary += "\n" + _competitor_post_lines(comp_posts)
        budget = _apify_budget_line()
        if budget:
            summary += "\n" + budget
        try:
            import ai_review
            ai_line = ai_review.digest_line()
            if ai_line:
                summary += "\n" + ai_line
        except Exception:
            traceback.print_exc()
        PROGRESS["summary"] = summary
        # Hourly Exclusive rounds: no digest unless something was found —
        # alerts already went out one card per post; 24 digests/day is spam.
        if exclusive_only and not comp_posts:
            stopped = True  # (reuse: suppresses the digest below)
        # Same for the tail of a round cut off by a deploy: a digest saying
        # "1 channel scanned, nothing found" only confuses the team.
        if only_before and not comp_posts:
            stopped = True
        if not stopped:  # don't LINE-spam a digest on a manual stop
            notify_line.digest([summary])
        db.set_setting("scan_running_since", "")  # finished (or stopped)
        run_status = ("stopped" if (_STOP.is_set()
                                    or PROGRESS["done"] < len(channels))
                      else "done")
    finally:
        # Stopped/failed mid-round: drop fetches not started yet.
        pool.shutdown(wait=False, cancel_futures=True)
        try:
            db.finish_run(run_id, done=PROGRESS["done"], fetched=fetched,
                          new_posts=new_posts, hit_posts=len(comp_posts),
                          hits=hits, brand_hits=brand_new, blocked=blocked,
                          blocked_json=blocked_list, status=run_status)
        except Exception:
            traceback.print_exc()
        PROGRESS.update(running=False, current="",
                        last_run=datetime.now(timezone.utc).isoformat())
        _STOP.clear()
    return {"ok": True, "new_posts": new_posts, "hits": hits,
            "hit_posts": len(comp_posts), "blocked": blocked}


def _ago_th(iso):
    """(hours since iso, 'HH:MM' Thai time) — (None, '') when unknown."""
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
    except Exception:
        return None, ""
    h = (datetime.now(timezone.utc) - d).total_seconds() / 3600
    return h, d.astimezone(TH_TZ).strftime("%H:%M")


def _fetch_status_lines(n_channels, n_blocked):
    """'Is every feed still coming in?' block for the digest (San, 28 Nov
    2026): KOL posts, Facebook groups and comments, one line each."""
    lines = ["🩺 สถานะการดึงข้อมูล"]
    ok_ch = n_channels - n_blocked
    mark = "✅" if n_blocked <= max(5, n_channels * 0.03) else "⚠️"
    lines.append(f"{mark} โพสต์ปกติ: ดึงได้ {ok_ch}/{n_channels} ช่อง")

    try:
        import groups
        if not groups.enabled():
            lines.append("⏸️ Facebook Group: ปิดอยู่")
        else:
            last = json.loads(db.get_setting("groups_last_round", "") or "null") or {}
            h, hhmm = _ago_th(db.get_setting("groups_last_round_ok", "") or "")
            limit_h = (2 * groups.interval_min() + 30) / 60
            err = groups.STATE.get("last_error") or ""
            if h is None or h > limit_h:
                lines.append("⚠️ Facebook Group: ไม่ได้ดึงมา "
                             + ("นานแล้ว" if h is None else f"{h:.0f} ชม.")
                             + (f" — {err[:60]}" if err else ""))
            else:
                bad = last.get("errors") or 0
                lines.append(f"{'⚠️' if bad or err else '✅'} Facebook Group: "
                             f"{last.get('groups', '?')} กลุ่ม · ล่าสุด {hhmm} · "
                             f"โพสต์ใหม่ {last.get('new', 0)}"
                             + (f" · error {bad} กลุ่ม" if bad else ""))
    except Exception as e:
        lines.append(f"⚠️ Facebook Group: อ่านสถานะไม่ได้ ({str(e)[:50]})")

    try:
        import comments
        if not comments.enabled():
            lines.append("⏸️ คอมเมนต์: ปิดอยู่")
        else:
            paused = (comments.STATE.get("paused_reason")
                      or db.get_setting("comments_paused_reason", "") or "")
            err = comments.STATE.get("last_error") or ""
            day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            with db._conn() as c:
                last_f = c.execute("SELECT MAX(last_fetched) FROM comment_fetch "
                                   "WHERE status='ok'").fetchone()[0]
                n24 = c.execute("SELECT COUNT(*) FROM comment WHERE scraped_at>=?",
                                (day_ago,)).fetchone()[0]
            h, hhmm = _ago_th(last_f or "")
            if paused:
                lines.append(f"⚠️ คอมเมนต์: หยุดพัก — {paused[:70]}")
            elif h is None or h > 6:
                lines.append("⚠️ คอมเมนต์: ไม่ได้ดึงมา "
                             + ("นานแล้ว" if h is None else f"{h:.0f} ชม.")
                             + (f" — {err[:60]}" if err else ""))
            else:
                lines.append(f"✅ คอมเมนต์: ล่าสุด {hhmm} · 24 ชม. ได้ {n24:,} คอมเมนต์")
    except Exception as e:
        lines.append(f"⚠️ คอมเมนต์: อ่านสถานะไม่ได้ ({str(e)[:50]})")
    return "\n".join(lines)


def _apify_budget_line():
    """Warn in the digest when this month's Apify spend nears the cap —
    at the cap every TikTok/IG/FB/X channel stops being scanned."""
    try:
        import os
        from urllib.request import urlopen
        tok = (os.environ.get("APIFY_TOKEN") or os.environ.get("APIFY_API_TOKEN")
               or "").strip()
        if not tok:
            return ""
        with urlopen("https://api.apify.com/v2/users/me/limits?token=" + tok,
                     timeout=15) as r:
            d = json.loads(r.read().decode("utf-8"))["data"]
        used = float(d["current"]["monthlyUsageUsd"])
        cap = float(d["limits"]["maxMonthlyUsageUsd"])
        end = d["monthlyUsageCycle"]["endAt"][:10]
        start = datetime.fromisoformat(
            d["monthlyUsageCycle"]["startAt"].replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        days = max((now - start).total_seconds() / 86400, 0.5)
        per_day = used / days
        # The cycle average is skewed by one-off backfills (Nov 2026: $186/
        # day shown while the hourly scan cost ~$20/day), so use the spend
        # over the last ~24h when we have it: keep a small usage log.
        try:
            log = json.loads(db.get_setting("apify_usage_log", "[]") or "[]")
        except Exception:
            log = []
        log = [e for e in log if e[0] >= (now - timedelta(hours=48)).isoformat()
               and e[1] <= used]
        log.append([now.isoformat(), used])
        db.set_setting("apify_usage_log", json.dumps(log[-80:]))
        old = [e for e in log
               if (now - timedelta(hours=26)).isoformat() <= e[0]
               <= (now - timedelta(hours=6)).isoformat()]
        if old:
            t0, u0 = old[0]          # the widest window, up to ~24h back
            hrs = (now - datetime.fromisoformat(t0)).total_seconds() / 3600
            if hrs > 0:
                per_day = (used - u0) / hrs * 24
        left = (cap - used) / per_day if per_day > 0 else 999
        if used >= cap * 0.98:
            return (f"⛔ Apify ใช้ครบเพดาน ${used:.0f}/${cap:.0f} แล้ว — "
                    f"TikTok/IG/FB/X หยุดสแกนจนถึง {end} (ต้องเพิ่มเพดาน)")
        if used >= cap * 0.6 or left < 10:
            return _apify_outlook(tok, used, cap, per_day, end, now)
    except Exception:
        traceback.print_exc()
    return ""


_PAUSABLE_IDS = {}


def _spend_24h(tok):
    """(all, pausable) Apify $ over the last 24 h, from the run list itself.
    Pausable = the actors of the jobs that stop by themselves once the credit
    left falls under the reserve: comments and FB groups."""
    import comments
    import groups
    from urllib.request import urlopen
    names = list(comments.ACTORS.values()) + [groups.ACTOR]
    for n in names:
        if n not in _PAUSABLE_IDS:
            with urlopen(f"https://api.apify.com/v2/acts/{n}?token={tok}",
                         timeout=15) as r:
                _PAUSABLE_IDS[n] = json.loads(r.read().decode("utf-8"))["data"]["id"]
    ids = set(_PAUSABLE_IDS.values())
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S")
    total = pausable = 0.0
    for page in range(10):
        with urlopen("https://api.apify.com/v2/actor-runs?desc=1&limit=1000"
                     f"&offset={page * 1000}&token={tok}", timeout=30) as r:
            items = json.loads(r.read().decode("utf-8"))["data"]["items"]
        for it in items:
            if (it.get("startedAt") or "") < since:
                return total, pausable
            usd = float(it.get("usageTotalUsd") or 0)
            total += usd
            if it.get("actId") in ids:
                pausable += usd
        if len(items) < 1000:
            break
    return total, pausable


def _apify_outlook(tok, used, cap, per_day, end, now):
    """One honest line: comments and FB groups pause by themselves at the
    reserve, so the question is whether the post scans alone last until the
    billing cycle ends — not when the account hits the cap."""
    try:
        import comments
        reserve = comments.reserve_usd()
    except Exception:
        reserve = 300.0
    room = cap - used
    try:
        total24, pausable24 = _spend_24h(tok)
        if total24 > 0:
            per_day = total24
        scan_per_day = max(total24 - pausable24, 0.5)
    except Exception:
        traceback.print_exc()
        scan_per_day = per_day          # can't split: assume nothing pauses
    cycle_end = datetime.fromisoformat(end + "T23:59:59+00:00")
    days_to_end = max((cycle_end - now).total_seconds() / 86400, 0)
    if room > reserve:
        to_pause = (room - reserve) / per_day if per_day > 0 else 999
        lasts = to_pause + reserve / scan_per_day
        pause_txt = (f"คอมเมนต์/กลุ่ม FB จะพักเองเมื่อเหลือ ${reserve:.0f} "
                     f"(~อีก {to_pause:.0f} วัน)")
    else:
        lasts = room / scan_per_day
        pause_txt = f"คอมเมนต์/กลุ่ม FB พักรอเครดิตอยู่ (กันไว้ ${reserve:.0f})"
    ok = lasts >= days_to_end
    until = (now + timedelta(days=min(lasts, 999))).astimezone(
        timezone(timedelta(hours=7))).strftime("%d/%m")
    verdict = (f"✅ สแกนโพสต์ (~${scan_per_day:.0f}/วัน) พอถึงรอบบิลจบ {end}"
               if ok else
               f"⚠️ สแกนโพสต์ (~${scan_per_day:.0f}/วัน) พอถึงแค่ ~{until} "
               f"แต่รอบบิลจบ {end} — ต้องเพิ่มเพดาน")
    return (f"💸 Apify ใช้ไป ${used:.0f}/${cap:.0f} (~${per_day:.0f}/วัน) · "
            f"{pause_txt}\n   {verdict}")


def _load_fired(key):
    """Read a persisted {HH:MM -> date} fired-map from settings."""
    try:
        return json.loads(db.get_setting(key, "") or "{}")
    except Exception:
        return {}


def _save_fired(key, fired):
    try:
        db.set_setting(key, json.dumps(fired))
    except Exception:
        pass


def scheduler_thread(stop_event):
    """Fire run_once when Bangkok wall-clock crosses any configured time.

    Times in `run_times` (e.g. 08:00,16:00) are always interpreted in
    Asia/Bangkok — the comparison is timezone-aware, so it works whether
    the container's OS TZ is UTC, Bangkok, or anything else.

    Fired-state is persisted to the DB (on the Railway volume) so a restart
    inside a catch-up window doesn't re-fire — without this, redeploying
    between 10:00–11:00 would send the daily report twice.
    """
    last_fired = _load_fired("sched_watch_fired")     # "HH:MM" -> date (TH)
    report_fired = _load_fired("sched_report_fired")  # "HH:MM" -> date (TH)

    # Boot self-test: build the report once in THIS environment so any
    # env-specific breakage (missing tzdata, moved sheet columns, network)
    # screams in the deploy logs immediately instead of silently no-showing
    # at 10:00 tomorrow.
    try:
        msgs = dca_report.build_messages()
        print(f"[dca_report] boot self-test OK — builds {len(msgs)} bubble(s)",
              flush=True)
        db.set_setting("dca_selftest", json.dumps(
            {"at": datetime.now(TH_TZ).strftime("%Y-%m-%d %H:%M"),
             "ok": True, "bubbles": len(msgs)}))
    except Exception as e:
        print("[dca_report] boot self-test FAILED:", flush=True)
        traceback.print_exc()
        db.set_setting("dca_selftest", json.dumps(
            {"at": datetime.now(TH_TZ).strftime("%Y-%m-%d %H:%M"),
             "ok": False, "err": str(e)[:200]}))

    # A round that was running when the process died never got its
    # finish_run, so the scan log showed it "running" forever.
    try:
        db.close_dead_runs()
    except Exception:
        traceback.print_exc()

    # Resume a scan that a restart (deploy / crash) cut off — only the
    # channels it hadn't reached yet. Ignored if it's stale (> 3 h).
    try:
        since = db.get_setting("scan_running_since", "") or ""
        if since:
            age = (datetime.now(timezone.utc)
                   - datetime.fromisoformat(since)).total_seconds()
            if age < 3 * 3600:
                print(f"[scan] resuming scan cut off by restart (since {since})",
                      flush=True)
                run_once(triggered_by="ต่อรอบที่ค้างหลังรีสตาร์ท",
                         only_before=since,
                         exclusive_only=(db.get_setting("scan_running_excl", "")
                                         or "") == "1")
            else:
                db.set_setting("scan_running_since", "")
    except Exception:
        traceback.print_exc()

    while not stop_event.is_set():
        try:
            now = datetime.now(TH_TZ)
            today = now.strftime("%Y-%m-%d")

            def _due(hhmm, fired, window=600):
                try:
                    target = datetime.strptime(
                        f"{today} {hhmm}", "%Y-%m-%d %H:%M"
                    ).replace(tzinfo=TH_TZ)
                except ValueError:
                    return False
                return (fired.get(hhmm) != today and now >= target
                        and (now - target).total_seconds() < window)

            if (db.get_setting("auto_enabled", "1") or "1") == "1":
                times = [t.strip() for t in
                         (db.get_setting("run_times", "08:00,16:00") or "").split(",")
                         if t.strip()]
                if db.hourly_until():   # every channel every hour (until set date)
                    times = db.HOURLY_TIMES
                for hhmm in times:
                    if _due(hhmm, last_fired):
                        last_fired[hhmm] = today
                        _save_fired("sched_watch_fired", last_fired)
                        run_once(triggered_by=f"auto {hhmm} TH")

                # "เฝ้าเข้ม" mode: Exclusive KOLs also every hour in between
                # the full scans, until excl_hourly_until (then auto-off).
                until = db.get_setting("excl_hourly_until", "") or ""
                if until and now.isoformat() < until:
                    excl_fired = _load_fired("sched_excl_fired")
                    for h in range(24):
                        hhmm = f"{h:02d}:00"
                        if hhmm in times:
                            continue  # full scan already covers this hour
                        if _due(hhmm, excl_fired):
                            excl_fired[hhmm] = today
                            _save_fired("sched_excl_fired", excl_fired)
                            run_once(triggered_by=f"เฝ้าเข้ม Exclusive {hhmm}",
                                     exclusive_only=True)

            # Daily DCA content-status report (independent of the keyword watch).
            # Uses a 1-hour catch-up window so a brief restart near the target
            # time doesn't skip the day — last_fired guards against duplicates.
            if (db.get_setting("dca_report_enabled", "1") or "1") == "1":
                report_times = [t.strip() for t in
                                (db.get_setting("dca_report_time", "10:00,16:00")
                                 or "10:00,16:00").split(",") if t.strip()]
                for rt in report_times:
                    if _due(rt, report_fired, window=3600):
                        # Persist BEFORE sending: if the send raises, we still
                        # don't retry-loop or double-fire on restart this day.
                        report_fired[rt] = today
                        _save_fired("sched_report_fired", report_fired)
                        print(f"[dca_report] firing for {rt} TH", flush=True)
                        ok, msg = False, ""
                        try:
                            ok, msg = dca_report.send_report()
                            print(f"[dca_report] {rt} result ok={ok} msg={msg}",
                                  flush=True)
                        except Exception as e:
                            msg = str(e)[:200]
                            print(f"[dca_report] {rt} EXCEPTION:", flush=True)
                            traceback.print_exc()
                        db.set_setting("dca_last_run", json.dumps(
                            {"at": now.strftime("%Y-%m-%d %H:%M"), "slot": rt,
                             "ok": ok, "msg": msg}))
        except Exception:
            traceback.print_exc()
        stop_event.wait(30)
