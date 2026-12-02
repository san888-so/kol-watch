"""Per-KOL competitor rules — exceptions the team agreed with a KOL.

Setting `kol_rules` = JSON object, one entry per KOL (name as in the Sheet;
case, spaces and emoji/®️ are ignored when matching):

    {
      "อีป้าหามาเล่า":     {"off": true, "note": "จ่ายค่าปรับแล้ว"},
      "หุ้นพอร์ทระเบิด":   {"only": ["Finansia"], "note": "ห้ามแค่ Finansia"},
      "ม้าเฉียวดูหุ้น The Future": {"ignore": ["Pi"], "note": "Pi อนุโลม"},
      "INVESTOPIA":       {"from": "2026-03-16", "note": "เซ็นสัญญา 16 มี.ค."}
    }

Keys of a rule (all optional):
  off     true  -> no competitor hit for this KOL at all
  from    "YYYY-MM-DD" -> posts dated before it are not a breach (on top of
          the global `competitor_watch_from`)
  only    [brands] -> only these brands count for this KOL
  ignore  [brands] -> these brands never count for this KOL
  note    free text, shown nowhere but kept for the team

A brand in `only` / `ignore` matches the watchlist name case-insensitively,
and also covers longer names that start with it ("Finansia" covers
"Finansia HERO"). Applies to competitor hits on posts, KOL comments and FB
group posts; brand-report hits (our client's brand) are never filtered.
"""
import json
import re
import unicodedata

import db

_STRIP = re.compile(r"[\s\W_]+", re.UNICODE)


def _key(name):
    s = unicodedata.normalize("NFKC", name or "").lower()
    return _STRIP.sub("", s)


def rules():
    try:
        raw = json.loads(db.get_setting("kol_rules", "{}") or "{}")
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {_key(k): v for k, v in raw.items() if isinstance(v, dict) and _key(k)}


def rule_for(kol_name, _cache=None):
    table = _cache if _cache is not None else rules()
    return table.get(_key(kol_name))


def _brand_in(brand, names):
    b = (brand or "").strip().lower()
    for n in names or []:
        n = (n or "").strip().lower()
        if n and (b == n or b.startswith(n + " ")):
            return True
    return False


def blocks(kol_name, brand, posted_at=""):
    """Why a competitor hit must NOT be recorded for this KOL, or ''."""
    r = rule_for(kol_name)
    if not r:
        return ""
    if r.get("off"):
        return "off"
    start = str(r.get("from") or "")[:10]
    d = (posted_at or "")[:10]
    if len(start) == 10 and len(d) == 10 and d[4:5] == "-" and d < start:
        return "before " + start
    if (brand or "").strip().lower().startswith("ai:"):
        return ""   # AI verdict label, not a brand name: only off/from apply
    if r.get("only") and not _brand_in(brand, r["only"]):
        return "not in only"
    if r.get("ignore") and _brand_in(brand, r["ignore"]):
        return "ignored brand"
    return ""
