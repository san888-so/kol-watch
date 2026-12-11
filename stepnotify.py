"""LINE message for every step of a competitor post, so the whole team sees it.

    web queue button   decided / told the KOL / removed   (held HOLD_S first:
                       an undo within that time sends nothing)
    hits page status   any change of status
    takedown re-check  found deleted / name edited out / back up again

Same short shape as the LINE card verdict message:
    KOL (platform)
    คำที่เจอ: ...
    โดย X dd/mm HH:MM น. = <step>
"""
import threading
from datetime import datetime, timedelta, timezone

import notify_line

TH = timezone(timedelta(hours=7))
HOLD_S = 15            # the undo toast stays 8 s
MAX_LINES = 15         # per section of the re-check message

LABEL = {"competitor": "🚨 คู่แข่ง", "pass": "✓ ผ่าน",
         "told": "📣 แจ้ง KOL แล้ว", "removed": "🗑 ลบแล้ว"}
STATUS_LABEL = {"contacted": "📣 แจ้ง KOL แล้ว", "removed": "🗑 ลบแล้ว",
                "ignored": "ข้าม ไม่ต้องทำ", "new": "↩ กลับไปรอจัดการ"}

_pending = {}          # undo token -> Timer
_lock = threading.Lock()


def _when(iso=None):
    try:
        d = datetime.fromisoformat(iso) if iso else datetime.now(TH)
        return d.astimezone(TH).strftime("%d/%m %H:%M")
    except Exception:
        return ""


def _send(texts):
    if not texts:
        return
    try:
        ok, msg = notify_line.send_texts(texts)
        if not ok:
            print("[stepnotify] LINE send failed:", msg, flush=True)
    except Exception as e:
        print("[stepnotify] LINE send failed:", e, flush=True)


def _by_kol(posts):
    """[{kol, platform, brands}] -> [(kol, platforms, brands)] in first-seen order."""
    out = {}
    for p in posts:
        k = out.setdefault(p.get("kol") or "-", ([], []))
        if p.get("platform") and p["platform"] not in k[0]:
            k[0].append(p["platform"])
        for b in p.get("brands") or []:
            if b not in k[1]:
                k[1].append(b)
    return [(kol, pl, br) for kol, (pl, br) in out.items()]


def _post(kol, platforms):
    return f"{kol} ({' + '.join(platforms) or '-'})"


def press_texts(posts, label, who):
    when = _when()
    out = []
    for kol, pl, br in _by_kol(posts):
        lines = [_post(kol, pl)]
        if br:
            lines.append("คำที่เจอ: " + ", ".join(br))
        lines.append(f"โดย {who} {when} น. = {label}")
        out.append("\n".join(lines))
    return out


# ───────────────────────── web queue buttons ─────────────────────────
def queue_press(token, action, posts, who):
    """Send after HOLD_S unless the press is undone first."""
    texts = press_texts(posts, LABEL.get(action, action), who)
    if not texts:
        return

    def fire():
        with _lock:
            if _pending.pop(token, None) is None:
                return               # undone meanwhile
        _send(texts)

    t = threading.Timer(HOLD_S, fire)
    t.daemon = True
    with _lock:
        _pending[token] = t
    t.start()


def queue_undo(token, action, posts, who):
    """Cancel a message not sent yet, or tell the team the press was undone."""
    with _lock:
        t = _pending.pop(token, None)
    if t is not None:
        t.cancel()
        return
    when = _when()
    _send([f"↩ {who} {when} น. ยกเลิก {LABEL.get(action, action)}: {_post(kol, pl)}"
           for kol, pl, _ in _by_kol(posts)])


# ───────────────────────── hits page ─────────────────────────
def hit_status(hit, status, who):
    label = STATUS_LABEL.get(status, status)
    _send(press_texts([{"kol": hit.get("kol_name"), "platform": hit.get("platform"),
                        "brands": [hit.get("matched_keyword")] if hit.get("matched_keyword") else []}],
                      label, who or "web"))


# ───────────────────────── takedown re-check ─────────────────────────
def recheck_found(changes):
    """changes: [{kind: gone|edited|back, kol, platform, brand}] from one re-check."""
    if not changes:
        return
    heads = {"gone": "🗑 ลบแล้ว", "edited": "✏️ เอาชื่อคู่แข่งออกแล้ว",
             "back": "⚠️ กลับมาอยู่ (เคยนับว่าลบแล้ว)"}
    lines = [f"ระบบตรวจซ้ำลิงก์ที่แจ้ง KOL แล้ว {_when()} น."]
    for kind, head in heads.items():
        xs = [c for c in changes if c["kind"] == kind]
        if not xs:
            continue
        lines.append(f"\n{head} {len(xs)} ลิงก์")
        for c in xs[:MAX_LINES]:
            b = f" · {c['brand']}" if c.get("brand") else ""
            lines.append(f"- {_post(c.get('kol') or '-', [c.get('platform') or '-'])}{b}")
        if len(xs) > MAX_LINES:
            lines.append(f"- และอีก {len(xs) - MAX_LINES} ลิงก์ (ดูที่หน้าแรก)")
    _send(["\n".join(lines)])
