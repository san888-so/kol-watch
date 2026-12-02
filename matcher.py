"""Competitor-keyword matcher — Thai + English, evasion-aware.

Scans caption + hashtags for watchlist terms. Handles common evasion:
lowercase, NFKC, zero-width removal, whitespace collapse, look-alike
Cyrillic/Greek letters ("Мооmоо"), leetspeak (0->o 1->l 3->e 4->a 5->s 7->t
@->a $->s !->i |->l, checked alongside the plain text so "@dime" still
matches), letter-by-letter spellings with any separator ("m.o.o.m.o.o",
"d-i-m-e", "ไ ด ม์"), and a space-stripped pass for "moo moo".
"""
import json
import re
import unicodedata

import db

_ZW = dict.fromkeys(map(ord, "​‌‍⁠﻿­"), None)
_LEET = str.maketrans({"0": "o", "1": "l", "3": "e", "4": "a",
                       "5": "s", "7": "t", "@": "a", "$": "s",
                       "!": "i", "|": "l"})
_THAI = re.compile(r"[฀-๿]")

# Look-alike letters from other scripts (Cyrillic / Greek) that render like
# Latin — "Мооmоо" typed with Cyrillic М/о slips past a plain Latin match.
_HOMO = str.maketrans({
    "а": "a", "в": "b", "е": "e", "к": "k", "м": "m", "н": "h", "о": "o",
    "р": "p", "с": "c", "т": "t", "у": "y", "х": "x", "і": "i", "ј": "j",
    "ѕ": "s", "ԁ": "d", "ɡ": "g", "ӏ": "l",
    "α": "a", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p",
    "τ": "t", "υ": "u", "χ": "x",
})

# One letter, a separator, one letter, ... ("m.o.o.m.o.o", "d-i-m-e",
# "ไ ด ม์") — the separator may be space, punctuation or an emoji. Such runs
# are glued back together before matching. Thai tokens may be 2 chars (a
# consonant + its vowel/tone mark).
_SEP = r"(?:[^\w฀-๿]|_)+"
_SPACED_LATIN = re.compile(
    r"(?<![a-z0-9])[a-z0-9](?:" + _SEP + r"[a-z0-9]){2,}(?![a-z0-9])")
_SPACED_THAI = re.compile(
    r"(?<![฀-๿])[฀-๿]{1,2}(?:" + _SEP + r"[฀-๿]{1,2}){2,}(?![฀-๿])")
_NOT_LETTER = re.compile(r"[^0-9a-z฀-๿]+")

# Ordinary Thai words that contain a competitor variant as a substring
# (Thai has no spaces, so plain substring matching can't tell them apart).
# These are blanked out before matching. Extra words can be added without a
# deploy via the `watchlist_exclude` setting (JSON list of strings).
_DEFAULT_EXCLUDE = [
    "พาราไดม์", "พาราไดม",   # paradigm — contains ไดม์ (Dime)
    "มูมมาม",                # messy eating — contains มูม (Moomoo)
]


def _exclude_words():
    words = list(_DEFAULT_EXCLUDE)
    try:
        extra = json.loads(db.get_setting("watchlist_exclude", "[]") or "[]")
        words += [w for w in extra if isinstance(w, str) and w.strip()]
    except Exception:
        pass
    # longest first so "พาราไดม์" is removed before "พาราไดม"
    return sorted({_norm(w) for w in words if _norm(w)}, key=len, reverse=True)


def _base(s):
    """NFKC + zero-width removal + lowercase + look-alike letters — but no
    leetspeak, so "@dime" and "dime!" keep their real letters."""
    s = unicodedata.normalize("NFKC", s or "")
    s = s.translate(_ZW).lower().translate(_HOMO)
    return re.sub(r"\s+", " ", s).strip()


def _norm(s):
    return _base(s).translate(_LEET)


def _glue_spaced(text):
    """Join letter-by-letter spellings: "m.o.o.m.o.o" -> "moomoo"."""
    text = _SPACED_LATIN.sub(lambda m: _NOT_LETTER.sub("", m.group(0)), text)
    return _SPACED_THAI.sub(lambda m: _NOT_LETTER.sub("", m.group(0)), text)


def get_watchlist():
    try:
        return json.loads(db.get_setting("watchlist", "{}"))
    except Exception:
        return {}


def get_unbranded_watchlist():
    """Broad topic words (e.g. หุ้นนอก) that are only a competitor hit when
    the post does not mention our client's brand. Empty = feature off."""
    try:
        wl = json.loads(db.get_setting("watchlist_unbranded", "{}") or "{}")
        return wl if isinstance(wl, dict) else {}
    except Exception:
        return {}


# A broad topic word (หุ้นนอก ...) only counts when the post also looks like
# it is selling something: sign-up / referral / promo wording, or a short or
# app-store link. Plain articles about US stocks carry none of these, so they
# no longer alert (the AI reviewer still reads every Exclusive post).
# Override without a deploy via the `watchlist_promo_signals` setting
# (JSON list of words; replaces this default list).
_DEFAULT_PROMO_SIGNALS = [
    # Call-to-action phrases, not bare words: articles say "เปิดบัญชี",
    # "สมัคร", "โค้ด" (เขียนโค้ด) or "ลิงก์" all the time. Thai phrases are
    # matched with spaces removed, so "เปิดพอร์ต กับ" also counts.
    "สมัครได้ที่", "สมัครผ่าน", "สมัครเลย", "สมัครตอนนี้", "สมัครใช้งาน",
    "สมัครฟรี", "ลิงก์สมัคร", "ลิ้งก์สมัคร", "ลิงค์สมัคร", "ลิ้งค์สมัคร",
    "เปิดบัญชีได้ที่", "เปิดบัญชีผ่าน", "เปิดบัญชีกับ", "เปิดบัญชีฟรี",
    "เปิดบัญชีเลย", "เปิดพอร์ตได้ที่", "เปิดพอร์ตผ่าน", "เปิดพอร์ตกับ",
    "เปิดพอร์ตเทรดกับ", "เปิดพอร์ตฟรี", "เปิดพอร์ตเลย",
    "ใส่โค้ด", "กรอกโค้ด", "โค้ดส่วนลด", "โค้ดแนะนำ", "รหัสแนะนำ",
    "ลิงก์ในไบโอ", "ลิ้งก์ในไบโอ", "ลิงค์ในไบโอ", "ลิ้งค์ในไบโอ",
    "ค่าคอม0", "ฟรีค่าคอม", "ค่าคอมฟรี", "รับหุ้นฟรี", "แจกหุ้น",
    "sign up", "signup", "referral", "promo code", "link in bio",
    "sponsored", "#ad", "open account", "open an account",
]
_PROMO_LINK = re.compile(
    r"(bit\.ly|s\.id/|linktr\.ee|onelink|app\.link|page\.link|tinyurl|cutt\.ly|"
    r"shorturl|lin\.ee|apps\.apple\.com|play\.google\.com|/ref=|"
    r"[?&](ref|referral|invite|inviter|code|promo)=)", re.I)


def _promo_signals():
    try:
        v = json.loads(db.get_setting("watchlist_promo_signals", "") or "null")
        if isinstance(v, list) and any(isinstance(w, str) and w.strip() for w in v):
            return [w for w in v if isinstance(w, str) and w.strip()]
    except Exception:
        pass
    return list(_DEFAULT_PROMO_SIGNALS)


def promo_signal(caption, hashtags):
    """Return the first sign-up/referral/promo signal found, or ''."""
    raw = "  ".join([caption or ""] + [("#" + h) for h in (hashtags or [])])
    m = _PROMO_LINK.search(raw)
    if m:
        return m.group(0)
    text = _norm(raw)
    text_ns = text.replace(" ", "")
    for w in _promo_signals():
        v = _norm(w)
        if not v:
            continue
        if _THAI.search(v):
            if v.replace(" ", "") in text_ns:
                return w
        elif re.search(r"(?<![a-z0-9])" + re.escape(v) + r"(?![a-z0-9])",
                       text):  # whole word: #ad must not match #adrs
            return w
    return ""


def get_client_brands():
    """Brands belonging to *our client* — surfaced in a separate report tab
    (not a competitor alert). Default Webull/วีบลู; editable in Settings."""
    try:
        return json.loads(db.get_setting("client_brands", "{}"))
    except Exception:
        return {}


def _variant_hits(views, variant):
    """Return True if a variant appears in any normalized view of the text.

    `views` is a list of (text, text_nospace) pairs — the plain text and the
    leetspeak-decoded text, each with letter-by-letter spellings glued.
    Thai variants: plain substring (Thai has no word boundaries).
    Latin variants: word-ish boundary so 'dime' doesn't fire inside
    'dimension'; also test the space-stripped text for 'm o o m o o'.
    """
    forms = {f for f in (_base(variant), _norm(variant)) if f}
    for v in forms:
        if _THAI.search(v):
            if any(v in text for text, _ in views):
                return True
            continue
        vns = v.replace(" ", "")
        pat = re.compile(r"(?<![a-z0-9])" + re.escape(vns) + r"(?![a-z0-9])")
        if any(pat.search(t) or pat.search(tns) for t, tns in views):
            return True
    return False


def _views(raw):
    """Normalized views of a post: without and with leetspeak decoding, so
    "@dime" (plain) and "d1me" / "D!me" (leet) are both caught."""
    excl = _exclude_words()
    out = []
    for text in {_base(raw), _norm(raw)}:
        for w in excl:
            text = text.replace(w, " ")
        text = _glue_spaced(text)
        out.append((text, text.replace(" ", "")))
    return out


def scan(caption, hashtags, watchlist=None):
    """Return list of {keyword, variant, snippet} for every watchlist hit.

    `watchlist` defaults to the competitor watchlist. Pass a different dict
    to scan against another list (e.g. get_client_brands())."""
    if watchlist is None:
        watchlist = get_watchlist()
    parts = [caption or ""]
    parts += [("#" + h) for h in (hashtags or [])]
    raw = "  ".join(parts)
    views = _views(raw)
    hits = []
    for keyword, variants in watchlist.items():
        for variant in ([keyword] + list(variants)):
            if _variant_hits(views, variant):
                hits.append({
                    "keyword": keyword,
                    "variant": variant,
                    "snippet": _snippet(raw, variant),
                })
                break  # one hit per keyword is enough
    return hits


def _snippet(raw, variant, pad=45):
    """Best-effort context window around the match in the original text."""
    nv = _norm(variant).replace(" ", "")
    norm_chars, idx_map = [], []
    for i, ch in enumerate(_norm(raw)):
        if ch != " ":
            norm_chars.append(ch)
            idx_map.append(i)
    hay = "".join(norm_chars)
    pos = hay.find(nv)
    if pos < 0:
        return raw[:120].strip()
    src = _norm(raw)
    a = max(0, idx_map[pos] - pad)
    b = min(len(src), idx_map[min(pos + len(nv) - 1, len(idx_map) - 1)] + pad)
    return ("…" if a > 0 else "") + src[a:b].strip() + ("…" if b < len(src) else "")
