#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dot_bridge_gateway.py — dot 消息桥接网关（零依赖，标准库实现）

作用：不使用 ChatGPT/Codex 桌面端，让任意第三方 agent 通过本地 HTTP 端口
与云端 dot 通信；第三方 agent 充当"本机执行端"，dot 充当"云端规划脑"。

凭据自续链（全部实测）：
  session cookie -> /api/auth/session 换 Bearer JWT
  POST aeon/prepare(空体) -> 响应头拿新 thread-route(300s, 房间绑定)
  POST sentinel/req(录制指纹体) -> Fernet token(当日重放有效)

第三方接口：
  POST /task    {"text": "...", "wait": 90}  -> 发给 dot 并等待回复, 返回 {"reply":...}
  POST /send    {"text": "..."}              -> 只发送不等待
  GET  /messages?limit=32                    -> 原始消息列表
  GET  /health                               -> 凭据状态
"""
import json, os, re, sys, time, uuid, base64, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, build_opener, HTTPCookieProcessor
from urllib.parse import urlparse, parse_qs
from http.cookiejar import MozillaCookieJar

BASE = os.path.dirname(os.path.abspath(__file__))
# 示例占位：运行前请改成你自己的 cookie 路径与账号信息，切勿提交真实凭证
COOKIES_PATH = os.path.join(BASE, "login-state", "cookies.txt")
ROOM = ""
ACCT = ""
DID = ""
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
API = "https://chatgpt.com"

jar = MozillaCookieJar(COOKIES_PATH)
jar.load(ignore_discard=True, ignore_expires=True)
cookie_opener = build_opener(HTTPCookieProcessor(jar))
api_opener = build_opener()
TOKEN_PATH = os.path.join(BASE, "jwt_current.txt")

_lock = threading.Lock()
_state = {"jwt": None, "jwt_ts": 0, "route": None, "route_ts": 0, "sentinel": None, "sentinel_ts": 0}

def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)

def http(method, url, body=None, headers=None, timeout=30, cookies=False):
    h = {"User-Agent": UA, "Accept": "*/*", "Accept-Language": "zh-CN,zh;q=0.9"}
    if headers: h.update(headers)
    data = body.encode("utf-8") if isinstance(body, str) else body
    req = Request(url, data=data, method=method, headers=h)
    op = cookie_opener if cookies else api_opener
    try:
        r = op.open(req, timeout=timeout)
        return r.status, dict(r.headers), r.read().decode("utf-8", "replace")
    except Exception as e:
        code = getattr(e, "code", None) or 0
        hdrs = dict(getattr(e, "headers", {}) or {})
        return code, hdrs, getattr(e, "read", lambda: b"")().decode("utf-8", "replace")

def get_jwt(force=False):
    if not force:
        try:
            tok = open(TOKEN_PATH, encoding="utf-8").read().strip()
            if tok:
                _state.update(jwt=tok, jwt_ts=time.time()); return tok
        except Exception:
            pass
    if _state["jwt"] and not force and time.time() - _state["jwt_ts"] < 3000:
        return _state["jwt"]
    st, _, body = http("GET", API + "/api/auth/session",
                       headers={"Accept": "application/json", "Referer": API + "/"}, cookies=True)
    tok = json.loads(body).get("accessToken", "") if st == 200 else ""
    if not tok: raise RuntimeError("session 换 JWT 失败 HTTP %s: %s" % (st, body[:120]))
    _state.update(jwt=tok, jwt_ts=time.time())
    try: open(TOKEN_PATH, "w", encoding="utf-8").write(tok)
    except Exception: pass
    log("JWT 已续期")
    return tok

def get_route():
    st, hdrs, body = http("POST", API + f"/backend-api/messaging/rooms/{ROOM}/aeon/prepare",
        body="", headers={"Authorization": "Bearer " + get_jwt(), "ChatGPT-Account-Id": ACCT,
        "OAI-Device-Id": DID, "oai-did": DID, "OAI-Language": "zh-CN",
        "OAI-Client-Session": json.dumps({"client_session_id": DID, "client_session_start_ts": 1796792345000}),
        "originator": "Codex Browser", "Content-Type": "application/json",
        "Origin": API, "Referer": API + "/"})
    tr = hdrs.get("x-openai-thread-route") or hdrs.get("X-OpenAI-Thread-Route")
    if st != 202 or not tr:
        raise RuntimeError("prepare 失败 HTTP %s: %s" % (st, body[:120]))
    _state.update(route=tr, route_ts=time.time()); log("thread-route 已取(300s 窗口)")
    return tr

def get_sentinel():
    if _state["sentinel"] and time.time() - _state["sentinel_ts"] < 600:
        return _state["sentinel"]
    pbody = open(os.path.join(BASE, "sentinel_body.txt"), encoding="utf-8").read()
    st, _, body = http("POST", API + "/backend-api/sentinel/req", body=pbody,
        headers={"Content-Type": "text/plain;charset=UTF-8", "Origin": API,
        "Referer": API + "/backend-api/sentinel/frame.html?sv=20260810913b"})
    tok = json.loads(body).get("token", "") if st == 200 else ""
    if not tok: raise RuntimeError("sentinel 签发失败 HTTP %s" % st)
    _state.update(sentinel=tok, sentinel_ts=time.time()); log("sentinel token 已签发")
    return tok

def send_message(text):
    with _lock:
        rid = str(uuid.uuid4())
        payload = json.dumps({"content": {"text": text}, "request_id": rid,
                              "idempotency_token": rid, "timezone_offset_min": -480})
        common = {"Authorization": "Bearer " + get_jwt(), "ChatGPT-Account-Id": ACCT,
            "OAI-Device-Id": DID, "oai-did": DID, "OAI-Language": "zh-CN",
            "OAI-Telemetry": "[1,null]",
            "OAI-Client-Session": json.dumps({"client_session_id": DID, "client_session_start_ts": int(time.time()*1000)}),
            "OpenAI-Sentinel-Token": json.dumps({"e": "k9d4s6v3b2", "c": get_sentinel()}),
            "originator": "Codex Browser", "oai-client-version": "bc29e52c95262ed9bf97df88f95db34220fede17",
            "x-openai-web-frontend": "codex_webview", "x-openai-codex-window-type": "browser",
            "Content-Type": "application/json", "Origin": API, "Referer": API + "/"}
        for attempt in (1, 2):
            headers = dict(common); headers["x-openai-thread-route"] = get_route()
            st, _, body = http("POST", API + f"/backend-api/messaging/rooms/{ROOM}/messages",
                               body=payload, headers=headers)
            if st == 200:
                return json.loads(body)
            log("发送失败 HTTP", st, "(第%d次)" % attempt, body[:120])
            get_jwt(force=True)  # 401/403 时强制刷新凭据重来
        raise RuntimeError("消息发送失败: HTTP %s" % st)

def poll_new(since_ts, exclude_text, wait_s=90, quiet_s=4):
    """轮询 dot 回复：出现新消息后再等 quiet_s 无新增才视为回复完成"""
    deadline = time.time() + wait_s
    replies, last_new = [], 0.0
    while time.time() < deadline:
        st, _, body = http("GET", API + f"/backend-api/messaging/rooms/{ROOM}/messages?limit=32",
            headers={"Authorization": "Bearer " + get_jwt(), "ChatGPT-Account-Id": ACCT,
            "OAI-Language": "zh-CN", "originator": "Codex Browser", "Referer": API + "/"})
        if st == 200:
            items = json.loads(body).get("items", [])
            fresh = [m for m in items if m.get("created_at", "") > since_ts
                     and (m.get("content") or {}).get("text", "").strip() != exclude_text.strip()]
            if fresh:
                replies = [(m.get("created_at", ""), (m.get("content") or {}).get("text", "")) for m in fresh]
                last_new = time.time()
        if replies and time.time() - last_new >= quiet_s:
            break
        time.sleep(3)
    return replies

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            try: get_jwt(); return self._json(200, {"ok": True, "room": ROOM, "cookies": len(jar)})
            except Exception as e: return self._json(503, {"ok": False, "error": str(e)})
        if u.path == "/messages":
            st, _, body = http("GET", API + f"/backend-api/messaging/rooms/{ROOM}/messages?limit=32",
                headers={"Authorization": "Bearer " + get_jwt(), "ChatGPT-Account-Id": ACCT,
                "OAI-Language": "zh-CN", "originator": "Codex Browser"})
            return self._json(st, json.loads(body) if st == 200 else {"raw": body[:300]})
        self._json(404, {"error": "not found"})
    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        try: req = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception: return self._json(400, {"error": "bad json"})
        if u.path in ("/task", "/send"):
            text = (req.get("text") or "").strip()
            if not text: return self._json(400, {"error": "text required"})
            try:
                sent = send_message(text)
                since = sent.get("created_at", time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()))
            except Exception as e:
                return self._json(502, {"error": str(e)})
            if u.path == "/send":
                return self._json(200, {"sent": True, "at": since})
            wait = int(req.get("wait") or 90)
            replies = poll_new(since, text, wait_s=wait)
            return self._json(200, {"sent_at": since, "replies": [{"at": a, "text": t} for a, t in replies],
                                   "reply_count": len(replies)})
        self._json(404, {"error": "not found"})

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    get_jwt(); get_route(); get_sentinel()
    print(f"dot 桥接网关就绪: http://127.0.0.1:{port}  (room={ROOM[:12]}...)", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
