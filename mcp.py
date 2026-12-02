"""KOL Watch MCP — let Claude (Code/Desktop) use KOL Watch directly (San, 2 Dec 2026).

Remote MCP, Streamable HTTP: JSON-RPC over POST /mcp, one JSON reply, no SSE.

Auth = the same per-person API key as the REST API (env KOLWATCH_API_KEYS,
"Authorization: Bearer <key>"). Every tool call is forwarded to this same
server on 127.0.0.1 with the caller's key, so an MCP user can do exactly what
that key can do on /api/* — nothing more. Remove the name from
KOLWATCH_API_KEYS and their MCP stops working.
"""
import json
import urllib.error
import urllib.parse
import urllib.request

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "kol-watch", "title": "KOL Watch (Sociology × Webull)", "version": "1.0.0"}
MAX_CHARS = 80_000          # cap one tool reply so a big table doesn't flood the chat

INSTRUCTIONS = (
    "KOL Watch = scans Webull KOLs' social posts for competitor brands (Exclusive KOLs must not mention "
    "Dime/InnovestX/Finansia/HeroM/Pi/...). Start with kw_overview, search posts with kw_search_posts, "
    "open one with kw_get_post. AI-flagged posts: kw_ai_flags. Channels/KOLs: kw_channels, kw_blocked. "
    "Anything else on the REST API: kw_api_docs then kw_api. "
    "kw_api POST /api/run, /api/groups/run, /api/eng_refresh/run cost Apify credit; "
    "/api/dca_report_test broadcasts to LINE — ask the user first. "
    "POST /api/settings replaces each key you send: never send extra_channels / exclusive_override / "
    "hr_users built from /api/state (it hides them) — rebuild extra_channels from /api/channels."
)


def _ro(props=None, required=None):
    s = {"type": "object", "properties": props or {}}
    if required:
        s["required"] = required
    return s


_RO = {"readOnlyHint": True, "openWorldHint": False}

TOOLS = [
    {"name": "kw_overview", "title": "ภาพรวม",
     "description": "Home page numbers: tiles, 14-day series, items needing attention.",
     "inputSchema": _ro(), "annotations": _RO},
    {"name": "kw_search_posts", "title": "ค้นโพสต์",
     "description": "Search the post database. All filters optional.",
     "inputSchema": _ro({
         "q": {"type": "string", "description": "text in caption/hashtags"},
         "kol": {"type": "string", "description": "KOL name"},
         "platform": {"type": "string", "description": "facebook|instagram|tiktok|youtube|x|threads|lemon8"},
         "excl": {"type": "string", "enum": ["excl", "non"], "description": "Exclusive KOLs only / non-Exclusive only"},
         "flag": {"type": "string", "enum": ["hit", "brand", "urgent", "watch"]},
         "from": {"type": "string", "description": "YYYY-MM-DD"},
         "to": {"type": "string", "description": "YYYY-MM-DD"},
         "sort": {"type": "string"},
         "page": {"type": "integer", "minimum": 1},
         "size": {"type": "integer", "minimum": 1, "maximum": 200},
     }), "annotations": _RO},
    {"name": "kw_get_post", "title": "เปิดโพสต์",
     "description": "One post with its keyword hits and AI verdict.",
     "inputSchema": _ro({"id": {"type": "integer"}}, ["id"]), "annotations": _RO},
    {"name": "kw_ai_flags", "title": "โพสต์ที่ AI ติดธง",
     "description": "Posts the AI flagged (competitor / foreign-stock trading).",
     "inputSchema": _ro({"days": {"type": "integer", "default": 7},
                         "levels": {"type": "string", "default": "urgent,watch"}}), "annotations": _RO},
    {"name": "kw_channels", "title": "ช่องที่เฝ้า",
     "description": "Every monitored channel grouped by KOL (Exclusive first).",
     "inputSchema": _ro(), "annotations": _RO},
    {"name": "kw_blocked", "title": "ช่องที่เช็กไม่ได้",
     "description": "Channels that could not be checked, with reason + fix.",
     "inputSchema": _ro(), "annotations": _RO},
    {"name": "kw_runs", "title": "รอบสแกน",
     "description": "Scan log; pass id for one round's posts / hits / failed channels.",
     "inputSchema": _ro({"id": {"type": "integer", "description": "round id (optional)"}}), "annotations": _RO},
    {"name": "kw_comment_hits", "title": "คอมเมนต์ที่พูดถึงคู่แข่ง",
     "description": "Comments that name a competitor (+ AI verdict).",
     "inputSchema": _ro({"status": {"type": "string", "enum": ["new", "follower", "ai_none"]}}), "annotations": _RO},
    {"name": "kw_api_docs", "title": "รายการ API ทั้งหมด",
     "description": "Every REST endpoint (GET and POST) with what it does.",
     "inputSchema": _ro(), "annotations": _RO},
    {"name": "kw_api", "title": "เรียก API ตรง",
     "description": "Call any /api/* endpoint (see kw_api_docs). GET takes params, POST takes a JSON body. "
                    "Same rights as the web. Costly/broadcast POSTs: /api/run, /api/groups/run, "
                    "/api/eng_refresh/run, /api/dca_report_test — confirm with the user first.",
     "inputSchema": _ro({
         "method": {"type": "string", "enum": ["GET", "POST"], "default": "GET"},
         "path": {"type": "string", "description": "e.g. /api/takedowns"},
         "params": {"type": "object", "description": "query string for GET"},
         "body": {"type": "object", "description": "JSON body for POST"},
     }, ["path"]),
     "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False}},
]
_NAMES = {t["name"] for t in TOOLS}
_BLOCKED = {"/api/export.db"}          # binary, ~200MB — fetch it over plain HTTP instead


class _ToolError(Exception):
    pass


def _call(port, key, method, path, params=None, body=None):
    if not path.startswith("/api/") or path.split("?")[0] in _BLOCKED:
        raise _ToolError(f"path not allowed via MCP: {path}")
    q = {k: v for k, v in (params or {}).items() if v not in (None, "")}
    url = f"http://127.0.0.1:{port}{path}" + (("?" + urllib.parse.urlencode(q)) if q else "")
    data = json.dumps(body or {}).encode() if method == "POST" else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=110) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise _ToolError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:2000]}")
    try:
        return json.loads(raw)
    except ValueError:
        return {"text": raw}


def call_tool(name, a, port, key):
    G = lambda p, q=None: _call(port, key, "GET", p, q)
    if name == "kw_overview":
        return G("/api/overview")
    if name == "kw_search_posts":
        return G("/api/posts_q", {k: a.get(k) for k in
                                  ("q", "kol", "platform", "excl", "flag", "from", "to", "sort", "page", "size")})
    if name == "kw_get_post":
        return G("/api/post", {"id": a.get("id")})
    if name == "kw_ai_flags":
        return G("/api/ai/reviews", {"days": a.get("days", 7), "levels": a.get("levels", "urgent,watch")})
    if name == "kw_channels":
        return G("/api/channels")
    if name == "kw_blocked":
        return G("/api/blocked")
    if name == "kw_runs":
        return G("/api/run_detail", {"id": a["id"]}) if a.get("id") else G("/api/runs")
    if name == "kw_comment_hits":
        return G("/api/comments/hits", {"status": a.get("status")})
    if name == "kw_api_docs":
        return G("/api/docs")
    if name == "kw_api":
        m = (a.get("method") or "GET").upper()
        if m not in ("GET", "POST"):
            raise _ToolError("method must be GET or POST")
        return _call(port, key, m, a.get("path") or "", a.get("params"), a.get("body"))
    raise _ToolError(f"Unknown tool: {name}")


def _ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code, msg):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": msg}}


def _text(res):
    t = json.dumps(res, ensure_ascii=False, indent=1)
    if len(t) > MAX_CHARS:
        t = t[:MAX_CHARS] + f"\n… (cut at {MAX_CHARS:,} chars — narrow the query: page/size/filters)"
    return t


def handle(msg, port, key, user, log=print):
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
    mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if "id" not in msg:                 # notification — no reply
        return None
    if method == "initialize":
        want = params.get("protocolVersion")
        return _ok(mid, {"protocolVersion": want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                         "capabilities": {"tools": {"listChanged": False}},
                         "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS})
    if method == "ping":
        return _ok(mid, {})
    if method == "tools/list":
        return _ok(mid, {"tools": TOOLS})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in _NAMES:
            return _err(mid, -32602, f"Unknown tool: {name}")
        try:
            res = call_tool(name, args, port, key)
            log(f"mcp {name} by {user}")
            return _ok(mid, {"content": [{"type": "text", "text": _text(res)}], "isError": False})
        except _ToolError as e:
            return _ok(mid, {"content": [{"type": "text", "text": str(e)}], "isError": True})
        except Exception as e:      # never kill the request thread
            return _ok(mid, {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True})
    if method in ("resources/list", "prompts/list"):
        return _ok(mid, {method.split("/")[0]: []})
    return _err(mid, -32601, f"Method not found: {method}")


def serve(handler, port, user, key):
    """POST /mcp. `user`/`key` come from the caller's API key (None = not authed)."""
    if not user:
        b = json.dumps(_err(None, -32001, "needs a KOL Watch API key (Authorization: Bearer <key>)")).encode()
        handler.send_response(401)
        handler.send_header("WWW-Authenticate", 'Bearer realm="kol-watch"')
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(b)))
        handler.end_headers()
        handler.wfile.write(b)
        return
    try:
        n = int(handler.headers.get("Content-Length", "0"))
        body = json.loads(handler.rfile.read(n).decode("utf-8") or "null") if n else None
    except ValueError:
        body = "parse-error"
    if body == "parse-error" or body is None:
        out = _err(None, -32700, "Parse error")
        code = 400
    else:
        msgs = body if isinstance(body, list) else [body]
        res = [r for r in (handle(m, port, key, user) for m in msgs) if r is not None]
        if not res:
            handler.send_response(202)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        out, code = (res if isinstance(body, list) else res[0]), 200
    b = json.dumps(out, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(b)))
    handler.end_headers()
    handler.wfile.write(b)
