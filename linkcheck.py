"""Follow short links and bio-link pages in a post to their real target.

A KOL can promote a competitor without writing its name: "สมัครที่ลิงก์นี้
bit.ly/xxxx", or a linktr.ee page whose buttons go to the broker's sign-up
page. This module opens those links (redirects only, no page rendering) and
reports a competitor hit when the final address is one of the competitor's
own domains.

- Short links (bit.ly, lin.ee, onelink, ...) are followed through their
  redirects; the final host is matched against the domain list.
- Bio-link pages (linktr.ee, beacons.ai, ...) are fetched and every link on
  the page is matched.
- A plain competitor URL written in the caption (moomoo.com/...) is matched
  without any network call.

Domain list: setting `watchlist_domains` = JSON {brand: [domains]}. When it
is empty the built-in defaults below are used, but only for brands that are
in the competitor watchlist — so a brand nobody is watching never alerts.
Off switch: setting `link_check_enabled` = "0".
"""
import ipaddress
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import db

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130 Safari/537.36")

# Competitor sign-up / app domains. Matched on the host and every parent
# domain, so "th.moomoo.com" counts for moomoo.com. Edit via the
# `watchlist_domains` setting — keys must equal the watchlist brand names.
DEFAULT_DOMAINS = {
    "moomoo": ["moomoo.com", "futunn.com", "futuhk.com"],
    "dime": ["dime.co.th"],
    "liberator": ["liberator.co.th"],
    "innovestx": ["innovestx.co.th"],
    "kasikorn securities": ["kasikornsecurities.com"],
    "bualuang securities": ["bualuang.co.th"],
    "yuanta": ["yuanta.co.th"],
    "kgi": ["kgieworld.co.th"],
    "asia plus": ["asiaplus.co.th"],
    "finansia": ["fnsyrus.com", "finansia.com"],
    "binance th": ["binance.th"],
    "bitkub": ["bitkub.com"],
    "jitta": ["jitta.com"],
}

SHORT_HOSTS = {
    "bit.ly", "t.ly", "tinyurl.com", "cutt.ly", "s.id", "shorturl.at",
    "rebrand.ly", "is.gd", "ow.ly", "buff.ly", "t.co", "lin.ee", "line.me",
    "onelink.me", "app.link", "page.link", "sl.onelink.me", "go.link",
    "shope.ee", "lnkd.in", "fb.me", "l.facebook.com", "vt.tiktok.com",
    "url.in.th", "rb.gy", "goo.gl", "tiny.cc",
}
BIO_HOSTS = {
    "linktr.ee", "beacons.ai", "bio.link", "lnk.bio", "taplink.cc",
    "linkin.bio", "solo.to", "msha.ke", "campsite.bio", "bio.site",
}

_URL = re.compile(r"(?i)\b(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/[^\s<>\"'()]*)?")
# Every absolute URL on a bio page — buttons are often in page JSON, not href.
_HREF = re.compile(r"""https?:(?:\\?/){2}[^\s"'<>\\]+""", re.I)
_MAX_LINKS = 4          # links followed per post
_TIMEOUT = 8
_CACHE = {}             # url -> (time, [final urls])
_CACHE_TTL = 6 * 3600
_lock = threading.Lock()


def enabled():
    return (db.get_setting("link_check_enabled", "1") or "1") != "0"


def domain_map(watchlist):
    """{brand: [domains]} for the brands being watched."""
    try:
        custom = json.loads(db.get_setting("watchlist_domains", "") or "null")
    except Exception:
        custom = None
    if isinstance(custom, dict) and custom:
        return {b: [d.lower().strip() for d in ds if isinstance(d, str) and d.strip()]
                for b, ds in custom.items() if isinstance(ds, list)}
    out = {}
    for brand in (watchlist or {}):
        b = brand.strip().lower()
        for key, ds in DEFAULT_DOMAINS.items():
            # "finansia" also covers the watchlist name "Finansia HERO"
            if b == key or b.startswith(key + " "):
                out[brand] = list(ds)
                break
    return out


def _host(url):
    if not re.match(r"(?i)https?://", url):
        url = "https://" + url
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower().strip(".")
    except ValueError:
        return ""


def _brand_for_host(host, dmap):
    if not host:
        return None, None
    for brand, domains in dmap.items():
        for d in domains:
            if host == d or host.endswith("." + d):
                return brand, d
    return None, None


def _public_host(host):
    """Refuse to open links that point inside our own network."""
    try:
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_multicast):
                return False
        return True
    except (socket.gaierror, ValueError, UnicodeError):
        return False


class _Guard(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _public_host(_host(newurl)):
            raise urllib.error.URLError("redirect to a private address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_Guard)


def _open(url, read_body=False):
    """Follow redirects; return (final_url, body or '')."""
    if not re.match(r"(?i)https?://", url):
        url = "https://" + url
    if not _public_host(_host(url)):
        return url, ""
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept-Language": "th,en"})
    try:
        with _OPENER.open(req, timeout=_TIMEOUT) as r:
            body = r.read(400_000).decode("utf-8", "ignore") if read_body else ""
            return r.geturl(), body
    except urllib.error.HTTPError as e:
        return e.geturl() or url, ""
    except Exception:
        return url, ""


def _targets(url):
    """Where a short / bio link leads: [final url, ...] (cached)."""
    now = time.time()
    with _lock:
        hit = _CACHE.get(url)
        if hit and now - hit[0] < _CACHE_TTL:
            return hit[1]
    host = _host(url)
    if host in BIO_HOSTS:
        final, body = _open(url, read_body=True)
        out = [final] + [u.replace('\\/', '/') for u in _HREF.findall(body)][:400]
    else:
        final, body = _open(url)
        out = [final]
        # A redirect that lands on another bio page: read its buttons too.
        if _host(final) in BIO_HOSTS:
            _, body = _open(final, read_body=True)
            out += [u.replace('\\/', '/') for u in _HREF.findall(body)][:400]
    with _lock:
        _CACHE[url] = (now, out)
    return out


def scan(caption, watchlist, skip_brands=()):
    """Competitor hits found through links in the caption.

    Returns [{keyword, variant, snippet, via_link}] in the matcher's format.
    `skip_brands` = brands already matched by name (no second alert)."""
    if not caption or not enabled():
        return []
    dmap = domain_map(watchlist)
    if not dmap:
        return []
    skip = {b.lower() for b in skip_brands}
    found = {}
    followed = 0
    for m in _URL.finditer(caption):
        link = m.group(0).rstrip(".,;:!?)")
        host = _host(link)
        brand, dom = _brand_for_host(host, dmap)
        if brand:
            found.setdefault(brand, (dom, link, link))
            continue
        if host not in SHORT_HOSTS and host not in BIO_HOSTS:
            continue
        if followed >= _MAX_LINKS:
            continue
        followed += 1
        for target in _targets(link):
            brand, dom = _brand_for_host(_host(target), dmap)
            if brand:
                found.setdefault(brand, (dom, link, target))
                break
    hits = []
    for brand, (dom, link, target) in found.items():
        if brand.lower() in skip:
            continue
        shown = link if link == target else f"{link} → {target}"
        hits.append({"keyword": brand, "variant": dom,
                     "snippet": f"ลิงก์ในโพสต์พาไป {dom}: {shown}"[:300],
                     "via_link": True})
    return hits
