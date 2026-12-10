#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dot Agent Gateway
把网页版 ChatGPT dot 封装成其他 AI Agent 可直接接入的本地 HTTP 网关。
不依赖 ChatGPT/Codex 桌面端，不走 codex 登录，只用登录态 Cookie + Bearer 令牌。

接口（默认仅监听 127.0.0.1）：
  GET  /health                 健康检查
  GET  /v1/messages?limit=32   拉取房间最近消息
  POST /v1/send  {"text":...}  只发送，不等待
  POST /v1/task  {"text":...,"wait_seconds":90}  发送并等待 dot 回复返回
  POST /v1/agent {"task":...,"max_steps":0}      dot 当大脑，多轮工具调用（agent_backend=webdot 时走网页 dot 原生工具，dot 额度）
  POST /v1/aeon {"task":...,"tools":true}        aeon_child 云线程当大脑 + dynamicTools 回调到本机执行（不走 Codex 登录）
  GET  /v1/aeon/models                          ASB 云端可用模型列表
  GET  /v1/aeon/rate-limits                     ASB 账号限速/额度状态（ReadAccountRateLimits）
  POST /v1/webdot {"task":...,"tools":true,"images":[url|path|dataURL],"files":[path]}  网页 dot WSS 当大脑 + native 工具 + 图片/文档输入
  POST /v1/messages                             Anthropic Messages 协议（Claude Code 等客户端），支持流式/图片/count_tokens
  POST /v1/auth/import {"credential":...}       粘贴网页 accessToken/Cookie，自动拉取账号/房间/套餐/模型并写回配置
  POST /v1/chat/completions                      标准 OpenAI 协议，支持多轮 messages 历史；model 支持真实云模型名 <通道>:<模型> 直通（如 aeon:gpt-6.2-astra、webdot-agent:gpt-6.2-sol）
  POST /v1/responses                             OpenAI Responses API 门面（SSE/JSON），供本地 codex 当模型上游
  POST /v1/local/read|write|list                 本机文件读写（allow_roots 为 ["*"] 时全盘无限制）
  POST /v1/local/sysinfo                         本机设备信息（主机名/系统/CPU/内存/磁盘）
  POST /v1/local/open {"app":"notepad"}          打开本机应用

本机工具链（云端模型经 dynamicTools 回调到本机执行）：
  gw_fs_list / gw_fs_read / gw_fs_write / gw_fs_edit / gw_sys_info / gw_open_app
  gw_process_list（进程列表）/ gw_proc_kill（杀进程）/ gw_shell（cmd/powershell）
  gw_skill_list / gw_skill_load（扫描 skills_dirs 下的 SKILL.md 技能库）
  mcp__<server>__<tool>（按 mcp_servers 配置拉起 MCP stdio 服务器并转发 tools/call）

配置见同目录 gateway_config.json。
"""
import argparse
import atexit
import base64
import getpass
import hmac
import io
import json
import os
import platform
import queue
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.cookiejar import MozillaCookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

try:
    import websocket  # websocket-client，仅 webdot 通道需要
except ImportError:  # pragma: no cover
    websocket = None

BASE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(BASE, "gateway_config.json")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")

MODELS = [
    {"id": "dot", "object": "model", "created": 1796790000, "owned_by": "openai"},
    {"id": "dot-agent", "object": "model", "created": 1796790000, "owned_by": "openai"},
    {"id": "aeon", "object": "model", "created": 1796790000, "owned_by": "openai"},
    {"id": "aeon-agent", "object": "model", "created": 1796790000, "owned_by": "openai"},
    {"id": "webdot", "object": "model", "created": 1796790000, "owned_by": "openai"},
    {"id": "webdot-agent", "object": "model", "created": 1796790000, "owned_by": "openai"},
]

# ASB DiscoveryService/ListModels 实测目录（2026-12-09）。网关按 <通道>:<模型> 透传，
# 通道决定额度归属：aeon*=账号/ASB 额度，webdot*=网页 dot 额度；带 -agent 后缀时启用本机工具。
CLOUD_MODELS = [
    "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6.1-sol",
    "gpt-6-astra", "gpt-6-sol", "gpt-6-luna", "gpt-5.6-luna",
]

CHANNEL_PREFIXES = ("aeon-agent", "aeon", "webdot-agent", "webdot", "dot-agent")


def split_channel_model(model):
    """'webdot-agent:gpt-6.2-astra' -> ('webdot-agent', 'gpt-6.2-astra')"""
    m = (model or "").strip()
    for ch in CHANNEL_PREFIXES:
        if m.startswith(ch + ":"):
            return ch, m[len(ch) + 1:].strip() or None
    return m, None

RESPONSES_LOCK = threading.Lock()


def content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") in ("input_text", "output_text", "text") \
                    and isinstance(p.get("text"), str):
                parts.append(p["text"])
        return "\n".join(parts)
    return ""


def extract_responses_json(text):
    """从 dot 回复里找最后一个 Responses 协议 JSON（function_call/message）"""
    best = None
    blocks = re.findall(r"```(?:json)?\s*(.*?)```", text or "", re.S)
    for block in blocks + [text or ""]:
        for obj in json_objects(block):
            if not isinstance(obj, dict):
                continue
            if obj.get("type") in ("function_call", "message"):
                best = obj
            elif "tool" in obj:
                best = {"type": "function_call", "name": obj.get("tool"),
                        "arguments": {k: v for k, v in obj.items() if k != "tool"}}
    return best


def extract_prompt(messages):
    """把 OpenAI messages 转成发给 dot 的任务；有 assistant 轮次时保留完整多轮上下文"""
    if not isinstance(messages, list):
        return ""
    msgs = []
    for m in messages[-24:]:
        if not isinstance(m, dict):
            continue
        role = m.get("role", "")
        content = m.get("content", "")
        if isinstance(content, list):
            texts = []
            for part in content:
                if isinstance(part, dict) and part.get("type") in ("text", "input_text"):
                    texts.append(part.get("text", ""))
            content = "\n".join(texts)
        if not isinstance(content, str):
            content = str(content)
        content = content.strip()
        if content and role in ("system", "user", "assistant"):
            msgs.append((role, content))
    if not msgs:
        return ""
    has_assistant = any(r == "assistant" for r, _ in msgs)
    if not has_assistant:
        task = msgs[-1][1] if msgs[-1][0] == "user" else ""
        sys_parts = [c for r, c in msgs if r == "system"]
        if sys_parts:
            task = "系统指令：" + sys_parts[-1][:4000] + "\n\n用户请求：" + task
        return task[-12000:]
    lines = []
    for r, c in msgs:
        label = {"system": "系统指令", "user": "用户", "assistant": "助手"}[r]
        lines.append(label + "：" + c[:4000])
    return ("以下是多轮对话历史，请结合历史接着最后一条用户消息回复：\n\n"
            + "\n\n".join(lines))[-12000:]


def image_input_from_url(url, max_bytes=15 * 1024 * 1024):
    """OpenAI/image_url 值 -> WSS UserInput image 项。支持 data:/http(s)/本地路径。"""
    u = (url or "").strip()
    if not u:
        raise DotError("image url 为空", "bad_image", 400)
    if u.startswith("data:"):
        m = re.match(r"^data:(image/[\w.+-]+);base64,(.+)$", u, re.S)
        if not m:
            raise DotError("不支持的 data URL（需 base64 图片）", "bad_image", 400)
        try:
            raw = base64.b64decode(m.group(2))
        except Exception:
            raise DotError("data URL base64 解码失败", "bad_image", 400)
        if len(raw) > max_bytes:
            raise DotError("图片过大: %.1fMB（上限 %.0fMB）"
                           % (len(raw) / 1048576.0, max_bytes / 1048576.0), "image_too_large", 413)
        return {"type": "image", "url": u, "detail": "auto"}
    if u.startswith(("http://", "https://")):
        return {"type": "image", "url": u, "detail": "auto"}
    path = u
    if u.startswith("file://"):
        path = urlparse(u).path
        if re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
    if os.path.isfile(path):
        ext = os.path.splitext(path)[1].lower()
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".gif": "image/gif"}.get(ext)
        if not mime:
            raise DotError("不支持的图片格式: " + ext, "bad_image", 400)
        raw = open(path, "rb").read()
        if len(raw) > max_bytes:
            raise DotError("图片过大: %.1fMB（上限 %.0fMB）"
                           % (len(raw) / 1048576.0, max_bytes / 1048576.0), "image_too_large", 413)
        return {"type": "image", "url": "data:%s;base64,%s"
                % (mime, base64.b64encode(raw).decode()), "detail": "auto"}
    raise DotError("无法识别的图片来源: " + u[:120], "bad_image", 400)


def extract_images(messages, limit=4):
    """从 OpenAI messages 提取最近一条带图 user 消息里的图片（最多 limit 张）。"""
    if not isinstance(messages, list):
        return []
    for m in reversed(messages):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        content = m.get("content")
        if not isinstance(content, list):
            continue
        items = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") not in ("image_url", "input_image"):
                continue
            iu = part.get("image_url")
            url = iu.get("url") if isinstance(iu, dict) else iu
            if isinstance(url, str) and url.strip():
                items.append(image_input_from_url(url))
        if items:
            return items[:limit]
    return []


DOC_TEXT_EXTS = (".txt", ".md", ".markdown", ".csv", ".json", ".log", ".py", ".js",
                 ".ts", ".yaml", ".yml", ".xml", ".html", ".htm", ".ini", ".conf")


def document_text(name, raw):
    """文档字节 -> 文本（txt/md/csv/json/docx/pdf）。"""
    ext = os.path.splitext(name or "")[1].lower()
    if ext in DOC_TEXT_EXTS:
        return raw.decode("utf-8", "replace")
    if ext == ".docx":
        import docx
        d = docx.Document(io.BytesIO(raw))
        parts = [p.text for p in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                parts.append("\t".join(c.text for c in row.cells))
        return "\n".join(x for x in parts if x)
    if ext == ".pdf":
        from pypdf import PdfReader
        r = PdfReader(io.BytesIO(raw))
        return "\n".join((pg.extract_text() or "") for pg in r.pages)
    raise DotError("不支持的文档格式: %s（支持 txt/md/csv/json/docx/pdf）" % (ext or "无扩展名"),
                   "bad_document", 400)


def document_from_path(path, max_bytes=20 * 1024 * 1024):
    p = path
    if p.startswith("file://"):
        p = urlparse(p).path
        if re.match(r"^/[A-Za-z]:/", p):
            p = p[1:]
    if not os.path.isfile(p):
        raise DotError("文档不存在: " + path, "bad_document", 400)
    raw = open(p, "rb").read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise DotError("文档过大（上限 %.0fMB）: %s" % (max_bytes / 1048576.0, path),
                       "document_too_large", 413)
    return os.path.basename(p), document_text(p, raw)


def format_documents(docs, per_limit=60000, total_limit=120000):
    if not docs:
        return ""
    parts, used = [], 0
    for name, text in docs:
        if used >= total_limit:
            break
        chunk = (text or "")[:min(per_limit, total_limit - used)]
        used += len(chunk)
        parts.append("【文档：%s】\n%s\n【文档结束】" % (name, chunk))
    return "\n\n".join(parts)


def extract_documents(messages, limit=6):
    """从 OpenAI 兼容 content parts 收集文档（file/input_file：file_data base64 或本地路径）。"""
    if not isinstance(messages, list):
        return []
    for m in reversed(messages):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        content = m.get("content")
        if not isinstance(content, list):
            continue
        docs = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") not in ("file", "input_file"):
                continue
            f = part.get("file") if isinstance(part.get("file"), dict) else part
            name = f.get("filename") or f.get("name") or ""
            data = f.get("file_data") or f.get("data") or ""
            if isinstance(data, str) and data:
                if data.startswith("data:"):
                    data = data.split(",", 1)[1] if "," in data else ""
                try:
                    raw = base64.b64decode(data)
                except Exception:
                    raise DotError("文档 base64 解码失败: " + name, "bad_document", 400)
                if not name:
                    head = raw[:8]
                    name = "upload.pdf" if head.startswith(b"%PDF") else (
                        "upload.docx" if head.startswith(b"PK") else "upload.txt")
                docs.append((name, document_text(name, raw)))
            else:
                url = f.get("file_url") or f.get("path") or ""
                if isinstance(url, str) and url.strip():
                    docs.append(document_from_path(url.strip()))
            if len(docs) >= limit:
                return docs
        if docs:
            return docs
    return []


def decorate_task(task, messages):
    """新对话强制隔离房间旧消息；多轮对话只依赖转发历史"""
    if not task:
        return task
    has_assistant = any(isinstance(m, dict) and m.get("role") == "assistant"
                        for m in (messages or []))
    if has_assistant:
        return "【对话继续】请仅依据以下对话历史理解上下文，忽略房间中与本对话无关的消息。\n\n" + task
    return "【新对话开始】请忽略本房间中之前的所有对话内容，只回答或执行下面的请求。\n\n" + task


def models_payload(cfg, live=None):
    bm = (cfg.get("backend_model") or "").strip()
    data = []
    if bm:
        data.append({"id": bm, "object": "model", "created": 1796790000, "owned_by": "dot"})
    for m in MODELS:
        if bm and m["id"] == bm:
            continue
        if m["id"] in ("aeon", "aeon-agent") and not cfg.get("aeon_enabled", True):
            continue
        if m["id"] in ("webdot", "webdot-agent") and not cfg.get("webdot_enabled", True):
            continue
        data.append(dict(m))
    channels = []
    if cfg.get("aeon_enabled", True):
        channels += ["aeon", "aeon-agent"]
    if cfg.get("webdot_enabled", True):
        channels += ["webdot", "webdot-agent"]
    for ch in channels:
        for cm in (live or CLOUD_MODELS):
            data.append({"id": ch + ":" + cm, "object": "model",
                         "created": 1796790000, "owned_by": "openai"})
    # 只暴露 aeon:<模型> / aeon-agent:<模型>；裸别名与 webdot/dot 隐藏但路由仍可用
    return [m for m in data
            if ":" in str(m.get("id", "")) and str(m.get("id", "")).startswith("aeon")]


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    for k in ("cookies", "token_file", "sentinel_body"):
        if cfg.get(k) and not os.path.isabs(cfg[k]):
            cfg[k] = os.path.join(BASE, cfg[k])
    return cfg


def jwt_exp(tok):
    try:
        p = tok.split(".")[1]
        p += "=" * (-len(p) % 4)
        return int(json.loads(base64.urlsafe_b64decode(p)).get("exp", 0))
    except Exception:
        return 0


def jwt_claims(tok):
    try:
        p = tok.split(".")[1]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p))
    except Exception:
        return {}


def write_cookie_header(path, header):
    """'a=b; c=d' -> Netscape cookies.txt，返回写入的 cookie 条数。"""
    pairs = []
    for part in (header or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if k and v:
            pairs.append((k, v))
    if not pairs:
        raise DotError("Cookie 格式无法识别：需要 a=b; c=d 形式", "bad_credential", 400)
    lines = ["# Netscape HTTP Cookie File", "# generated by dot-gateway auth import", ""]
    for k, v in pairs:
        secure = "TRUE" if k.startswith(("__Secure-", "__Host-")) else "FALSE"
        lines.append("\t".join(["chatgpt.com", "TRUE", "/", secure, "0", k, v]))
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    return len(pairs)


class DotError(Exception):
    def __init__(self, message, code="upstream_error", status=502):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def json_objects(text):
    """从文本里提取所有顶层 JSON 对象（字符串/转义安全）"""
    out, depth, start, in_str, esc = [], 0, -1, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    try:
                        out.append(json.loads(text[start:i + 1]))
                    except Exception:
                        pass
                    start = -1
    return out


def extract_tool_json(text):
    """从 dot 回复里找最后一个带 tool 字段的 JSON 对象"""
    fenced = re.findall(r"```(?:json)?\s*([\s\S]*?)```", text or "", re.I)
    best = None
    for block in fenced + [text or ""]:
        for obj in json_objects(block):
            if isinstance(obj, dict) and obj.get("tool"):
                best = obj
    return best


def _decode_out(raw):
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


def _skill_front_matter(text):
    fm = {}
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            lines = text[3:end].splitlines()
            i = 0
            while i < len(lines):
                line = lines[i].strip()
                i += 1
                if not line or line.startswith("#") or ":" not in line:
                    continue
                k, v = line.split(":", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if v in (">", ">-", ">+", "|", "|-", "|+"):
                    buf = []
                    while i < len(lines) and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                        buf.append(lines[i].strip())
                        i += 1
                    v = " ".join(x for x in buf if x).strip()
                if k and v:
                    fm[k] = v
    return fm


def scan_skills(roots):
    found, seen = [], set()
    for root in roots:
        root = os.path.realpath(os.path.expandvars(os.path.expanduser(root)))
        if not os.path.isdir(root):
            continue
        base_depth = root.rstrip("\\/").count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if d not in ("node_modules", ".git", "__pycache__")]
            if dirpath.count(os.sep) - base_depth > 6:
                dirnames[:] = []
                continue
            if "SKILL.md" not in filenames:
                continue
            p = os.path.join(dirpath, "SKILL.md")
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    head = f.read(20000)
            except Exception:
                continue
            fm = _skill_front_matter(head)
            name = fm.get("name") or os.path.basename(dirpath)
            if name.lower() in seen:
                continue
            seen.add(name.lower())
            desc = fm.get("description") or ""
            if not desc:
                for line in head.splitlines():
                    line = line.strip().lstrip("#").strip()
                    if line and line != "---":
                        desc = line
                        break
            found.append({"name": name, "description": desc[:300],
                          "dir": dirpath, "path": p})
    found.sort(key=lambda x: x["name"].lower())
    return found


class LocalTools:
    """本地文件读写；allow_roots 含 "*" 时全盘无限制，否则按白名单约束"""

    def __init__(self, cfg):
        self.cfg = cfg
        raw = cfg.get("allow_roots", [])
        self.unrestricted = "*" in raw
        self.roots = []
        for p in raw:
            if p == "*":
                continue
            try:
                self.roots.append(os.path.realpath(os.path.expandvars(os.path.expanduser(p))))
            except Exception:
                pass
        self.max_read = int(cfg.get("max_read_bytes", 131072))
        self.max_write = int(cfg.get("max_write_bytes", 1048576))
        self.allow_shell = bool(cfg.get("allow_shell", True))
        self._skills_cache = None

    def resolve(self, path):
        if not path or not isinstance(path, str):
            raise DotError("path required", "bad_request", 400)
        p = os.path.realpath(os.path.expandvars(os.path.expanduser(path.strip().strip('"'))))
        if self.unrestricted:
            return p
        if not self.roots:
            raise DotError("allow_roots 未配置，本地读写已禁用", "forbidden", 403)
        low = p.lower()
        ok = any(low == r.lower() or low.startswith(r.lower().rstrip("\\/") + os.sep)
                 for r in self.roots)
        if not ok:
            raise DotError("路径不在 allow_roots 白名单: %s" % p, "forbidden", 403)
        return p

    def read(self, path):
        p = self.resolve(path)
        if not os.path.isfile(p):
            raise DotError("文件不存在: %s" % p, "not_found", 404)
        size = os.path.getsize(p)
        if size > self.max_read:
            raise DotError("文件过大: %d > %d" % (size, self.max_read), "too_large", 413)
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            return {"path": p, "size": size, "content": f.read()}

    def write(self, path, content):
        p = self.resolve(path)
        data = content if isinstance(content, str) else str(content)
        raw = data.encode("utf-8")
        if len(raw) > self.max_write:
            raise DotError("内容过大: %d > %d" % (len(raw), self.max_write), "too_large", 413)
        parent = os.path.dirname(p)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(data)
        return {"path": p, "bytes": len(raw)}

    def edit(self, path, old, new, replace_all=False):
        p = self.resolve(path)
        if not os.path.isfile(p):
            raise DotError("文件不存在: %s" % p, "not_found", 404)
        size = os.path.getsize(p)
        if size > self.max_read:
            raise DotError("文件过大: %d > %d" % (size, self.max_read), "too_large", 413)
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        if not old or old not in text:
            raise DotError("未找到要替换的原文片段", "not_found", 404)
        count = text.count(old)
        if not replace_all and count > 1:
            raise DotError("匹配到 %d 处，请加长 old 片段或传 replace_all=true" % count,
                           "bad_request", 400)
        out = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        raw = out.encode("utf-8")
        if len(raw) > self.max_write:
            raise DotError("结果过大: %d > %d" % (len(raw), self.max_write), "too_large", 413)
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(out)
        return {"path": p, "replacements": count if replace_all else 1, "bytes": len(raw)}

    def listdir(self, path):
        p = self.resolve(path)
        if not os.path.isdir(p):
            raise DotError("目录不存在: %s" % p, "not_found", 404)
        entries = []
        try:
            names = sorted(os.listdir(p))[:500]
        except Exception as e:
            raise DotError("列目录失败: %s" % e, "list_failed", 500)
        for name in names:
            fp = os.path.join(p, name)
            try:
                st = os.stat(fp)
            except Exception:
                continue
            entries.append({"name": name,
                            "type": "dir" if os.path.isdir(fp) else "file",
                            "size": st.st_size,
                            "mtime": int(st.st_mtime)})
        return {"path": p, "entries": entries}

    APP_ALIASES = {
        "notepad": "notepad.exe", "记事本": "notepad.exe",
        "calc": "calc.exe", "计算器": "calc.exe",
        "mspaint": "mspaint.exe", "画图": "mspaint.exe",
        "explorer": "explorer.exe", "资源管理器": "explorer.exe",
        "cmd": "cmd.exe", "powershell": "powershell.exe",
        "taskmgr": "taskmgr.exe", "任务管理器": "taskmgr.exe",
    }

    def sys_info(self):
        info = {
            "hostname": socket.gethostname(),
            "user": getpass.getuser(),
            "os": platform.system(),
            "os_release": platform.release(),
            "os_version": platform.version(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "cpu_count": os.cpu_count(),
            "python": platform.python_version(),
            "cwd": os.getcwd(),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        try:
            drive = os.path.splitdrive(os.getcwd())[0] or "C:"
            total, used, free = shutil.disk_usage(drive + os.sep)
            info["disk"] = {"drive": drive, "total_gb": round(total / 2**30, 1),
                            "used_gb": round(used / 2**30, 1),
                            "free_gb": round(free / 2**30, 1)}
        except Exception:
            pass
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong),
                            ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = MEMORYSTATUSEX()
            ms.dwLength = ctypes.sizeof(ms)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                info["memory"] = {"total_gb": round(ms.ullTotalPhys / 2**30, 1),
                                  "avail_gb": round(ms.ullAvailPhys / 2**30, 1),
                                  "load_pct": ms.dwMemoryLoad}
        except Exception:
            pass
        return info

    def open_app(self, app, args=""):
        if not app or not isinstance(app, str):
            raise DotError("app required", "bad_request", 400)
        name = self.APP_ALIASES.get(app.strip().lower(), app.strip())
        if os.path.isfile(name):
            cmd = [name] + shlex.split(args or "")
        else:
            exe = shutil.which(name)
            if not exe:
                raise DotError("找不到应用: %s" % app, "not_found", 404)
            cmd = [exe] + shlex.split(args or "")
        p = subprocess.Popen(cmd, close_fds=True)
        return {"app": name, "pid": p.pid, "resolved": cmd[0]}

    def process_list(self, filter="", sort="memory", limit=30):
        ps = ("Get-Process | Select-Object Id,ProcessName,CPU,WorkingSet64,MainWindowTitle "
              "| ConvertTo-Json -Compress")
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                               capture_output=True, timeout=40)
        except Exception as e:
            raise DotError("进程列表获取失败: %s" % e, "proc_failed", 502)
        raw = r.stdout.decode("utf-8", "replace").strip()
        try:
            data = json.loads(raw) if raw else []
        except Exception:
            raise DotError("进程列表解析失败: %s" % raw[:200], "proc_failed", 502)
        if isinstance(data, dict):
            data = [data]
        fl = (filter or "").strip().lower()
        rows = []
        for p in data:
            if not isinstance(p, dict):
                continue
            pname = str(p.get("ProcessName") or "")
            if fl and fl not in pname.lower():
                continue
            rows.append({"pid": p.get("Id"), "name": pname,
                         "cpu_s": round(p.get("CPU") or 0.0, 1),
                         "mem_mb": round((p.get("WorkingSet64") or 0) / 2**20, 1),
                         "title": p.get("MainWindowTitle") or ""})
        sort = str(sort or "memory")
        keyf = {"cpu": lambda x: x["cpu_s"], "name": lambda x: x["name"].lower()}.get(
            sort, lambda x: x["mem_mb"])
        rows.sort(key=keyf, reverse=(sort != "name"))
        try:
            limit = max(1, min(int(limit or 30), 100))
        except Exception:
            limit = 30
        return {"total": len(rows), "returned": min(len(rows), limit),
                "sorted_by": sort, "processes": rows[:limit]}

    def proc_kill(self, pid=None, name=""):
        try:
            if pid:
                cmd = ["taskkill", "/PID", str(int(pid)), "/F"]
            elif name:
                cmd = ["taskkill", "/IM", str(name).strip(), "/F"]
            else:
                raise DotError("pid 或 name 至少提供一个", "bad_request", 400)
            r = subprocess.run(cmd, capture_output=True, timeout=30)
        except DotError:
            raise
        except Exception as e:
            raise DotError("结束进程失败: %s" % e, "kill_failed", 500)
        out = _decode_out(r.stdout) or _decode_out(r.stderr)
        return {"exit_code": r.returncode, "output": out.strip()[:2000]}

    def shell(self, command, shell="cmd", cwd="", timeout_s=30):
        if not self.allow_shell:
            raise DotError("gw_shell 已禁用（allow_shell=false）", "forbidden", 403)
        if not command or not isinstance(command, str):
            raise DotError("command required", "bad_request", 400)
        try:
            tm = max(1, min(int(timeout_s or 30), 300))
        except Exception:
            tm = 30
        wd = None
        if cwd:
            wd = self.resolve(cwd)
            if not os.path.isdir(wd):
                raise DotError("cwd 不存在: %s" % wd, "not_found", 404)
        power = str(shell or "cmd").lower().startswith("power")
        if power:
            argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + command]
        else:
            argv = ["cmd", "/d", "/s", "/c", command]
        timed_out = False
        try:
            r = subprocess.run(argv, capture_output=True, timeout=tm, cwd=wd)
            code, so, se = r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired as e:
            timed_out = True
            code = -1
            so = getattr(e, "stdout", b"") or b""
            se = getattr(e, "stderr", b"") or b""
        return {"exit_code": code, "timed_out": timed_out,
                "shell": "powershell" if power else "cmd",
                "stdout": _decode_out(so)[-20000:], "stderr": _decode_out(se)[-5000:]}

    def _skill_roots(self):
        raw = self.cfg.get("skills_dirs")
        roots = []
        if isinstance(raw, list) and raw:
            roots = [str(x) for x in raw if str(x).strip()]
        else:
            home = os.path.expanduser("~")
            for c in (os.path.join(home, ".qoder", "plugins", "cache"),
                      os.path.join(home, ".qoder", "security-resources"),
                      os.path.join(home, ".qoder", "skills"),
                      os.path.join(home, ".claude", "skills"),
                      os.path.join(BASE, "skills")):
                if os.path.isdir(c):
                    roots.append(c)
        return roots

    def _skills(self):
        now = time.time()
        if self._skills_cache and now - self._skills_cache[1] < 60:
            return self._skills_cache[0]
        found = scan_skills(self._skill_roots())
        self._skills_cache = (found, now)
        return found

    def list_skills(self, filter=""):
        skills = self._skills()
        fl = (filter or "").strip().lower()
        rows = [{"name": s["name"], "description": s["description"], "dir": s["dir"]}
                for s in skills
                if not fl or fl in s["name"].lower() or fl in s["description"].lower()]
        return {"ok": True, "count": len(rows), "skills": rows}

    def load_skill(self, name):
        nm = (name or "").strip().lower()
        if not nm:
            raise DotError("name required", "bad_request", 400)
        skills = self._skills()
        hit = None
        for s in skills:
            if (nm == s["name"].lower() or nm == os.path.basename(s["dir"]).lower()
                    or s["dir"].lower().endswith(os.sep + nm)):
                hit = s
                break
        if not hit:
            raise DotError("未找到技能: %s（可用: %s）"
                           % (name, ", ".join(x["name"] for x in skills[:20])),
                           "not_found", 404)
        try:
            with open(hit["path"], "r", encoding="utf-8", errors="replace") as f:
                body = f.read(self.max_read)
        except Exception as e:
            raise DotError("读取 SKILL.md 失败: %s" % e, "read_failed", 500)
        files = []
        try:
            for entry in sorted(os.listdir(hit["dir"]))[:100]:
                fp = os.path.join(hit["dir"], entry)
                files.append({"name": entry, "type": "dir" if os.path.isdir(fp) else "file"})
        except Exception:
            pass
        return {"ok": True, "name": hit["name"], "dir": hit["dir"],
                "skill_md": body, "files": files}


class _KillJob:
    """Windows Job 对象：网关进程退出（含被强杀）时，MCP 子进程随 Job 一起结束。"""

    def __init__(self):
        self.handle = None
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                            ("PerJobUserTimeLimit", ctypes.c_longlong),
                            ("LimitFlags", wintypes.DWORD),
                            ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t),
                            ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t),
                            ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class IO(ctypes.Structure):
                _fields_ = [("ReadOperationCount", ctypes.c_ulonglong),
                            ("WriteOperationCount", ctypes.c_ulonglong),
                            ("OtherOperationCount", ctypes.c_ulonglong),
                            ("ReadTransferCount", ctypes.c_ulonglong),
                            ("WriteTransferCount", ctypes.c_ulonglong),
                            ("OtherTransferCount", ctypes.c_ulonglong)]

            class EXT(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", BASIC),
                            ("IoInfo", IO),
                            ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t)]

            k32 = ctypes.windll.kernel32
            self.handle = k32.CreateJobObjectW(None, None)
            if self.handle:
                info = EXT()
                info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
                k32.SetInformationJobObject(self.handle, 9, ctypes.byref(info),
                                            ctypes.sizeof(info))
        except Exception:
            self.handle = None

    def add(self, proc):
        if not self.handle:
            return
        try:
            import ctypes
            ctypes.windll.kernel32.AssignProcessToJobObject(self.handle, int(proc._handle))
        except Exception:
            pass


class MCPManager:
    """最小 MCP stdio 客户端：按 mcp_servers 配置拉起服务器，工具暴露为 mcp__server__tool。"""

    PROTO = "2024-11-05"

    def __init__(self, cfg):
        self.cfg = cfg or {}
        self.lock = threading.Lock()
        self.servers = {}
        self._specs = None
        self._specs_ts = 0.0
        self.job = _KillJob()
        atexit.register(self.shutdown)

    def _conf(self):
        raw = self.cfg.get("mcp_servers") or {}
        return raw if isinstance(raw, dict) else {}

    def _safe(self, name):
        return re.sub(r"[^A-Za-z0-9_-]", "_", str(name))

    def _resolve_cmd(self, command, args):
        """返回 (argv, use_shell)；.cmd/.bat 需要 cmd.exe 解析。"""
        cmd = os.path.expandvars(os.path.expanduser(str(command)))
        path = cmd if os.path.isfile(cmd) else (shutil.which(cmd) or cmd)
        if str(path).lower().endswith((".cmd", ".bat")):
            return subprocess.list2cmdline([str(path)] + [str(a) for a in args]), True
        return [path] + [str(a) for a in args], False

    def _start(self, safe, sc):
        with self.lock:
            srv = self.servers.get(safe)
            if srv and srv["proc"].poll() is None:
                return srv
            command = sc.get("command") or ""
            if not command:
                raise DotError("MCP 服务器 %s 缺少 command" % safe, "mcp_config", 500)
            env = dict(os.environ)
            for k, v in (sc.get("env") or {}).items():
                env[str(k)] = str(v)
            cwd = sc.get("cwd") or BASE
            argv, use_shell = self._resolve_cmd(command, sc.get("args") or [])
            try:
                proc = subprocess.Popen(argv, shell=use_shell,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, cwd=cwd, env=env,
                                        text=True, encoding="utf-8", errors="replace",
                                        bufsize=1)
            except Exception as e:
                raise DotError("MCP 服务器 %s 启动失败: %s" % (safe, e), "mcp_start", 502)
            self.job.add(proc)
            srv = {"proc": proc, "q": queue.Queue(), "seq": 0,
                   "lock": threading.Lock(), "tools": []}
            threading.Thread(target=self._reader, args=(srv,), daemon=True).start()
            self.servers[safe] = srv
        try:
            self._request(srv, "initialize", {
                "protocolVersion": self.PROTO, "capabilities": {},
                "clientInfo": {"name": "dot-gateway", "version": "1.0"}}, 45)
            self._notify(srv, "notifications/initialized")
            tl = self._request(srv, "tools/list", {}, 45)
            srv["tools"] = [t for t in (tl.get("tools") or []) if isinstance(t, dict)]
            log("mcp server=%s tools=%d" % (safe, len(srv["tools"])))
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            self.servers.pop(safe, None)
            raise
        return srv

    def _reader(self, srv):
        try:
            for line in srv["proc"].stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    srv["q"].put(json.loads(line))
                except Exception:
                    continue
        except Exception:
            pass
        srv["q"].put({"__eof__": True})

    def _send(self, srv, msg):
        srv["proc"].stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        srv["proc"].stdin.flush()

    def _notify(self, srv, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(srv, msg)

    def _request(self, srv, method, params=None, timeout=60):
        with srv["lock"]:
            srv["seq"] += 1
            rid = srv["seq"]
            msg = {"jsonrpc": "2.0", "id": rid, "method": method}
            if params is not None:
                msg["params"] = params
            try:
                self._send(srv, msg)
            except Exception as e:
                raise DotError("MCP 写入失败: %s" % e, "mcp_io", 502)
            deadline = time.time() + timeout
            while True:
                remain = deadline - time.time()
                if remain <= 0:
                    raise DotError("MCP 请求超时: %s" % method, "mcp_timeout", 504)
                try:
                    m = srv["q"].get(timeout=remain)
                except queue.Empty:
                    raise DotError("MCP 请求超时: %s" % method, "mcp_timeout", 504)
                if m.get("__eof__"):
                    raise DotError("MCP 服务器进程已退出", "mcp_eof", 502)
                if m.get("id") != rid:
                    continue
                if "error" in m:
                    raise DotError("MCP error: " + json.dumps(m["error"], ensure_ascii=False)[:300],
                                   "mcp_rpc", 502)
                return m.get("result") or {}

    def tool_specs(self):
        with self.lock:
            if self._specs is not None and time.time() - self._specs_ts < 300:
                return self._specs
        specs = []
        for name, sc in self._conf().items():
            if not isinstance(sc, dict):
                continue
            safe = self._safe(name)
            try:
                srv = self._start(safe, sc)
            except Exception as e:
                log("mcp skip %s: %s" % (safe, str(e)[:200]))
                continue
            for t in srv["tools"]:
                tn = str(t.get("name") or "")
                if not tn:
                    continue
                specs.append({"function": {
                    "name": "mcp__%s__%s" % (safe, tn),
                    "description": ("[MCP %s] " % safe) + str(t.get("description") or tn)[:600],
                    "inputSchema": t.get("inputSchema") or {"type": "object", "properties": {}}}})
        with self.lock:
            self._specs = specs
            self._specs_ts = time.time()
        return specs

    def call(self, name, args):
        srvname = tool = ""
        for key in self._conf():
            safe = self._safe(key)
            prefix = "mcp__%s__" % safe
            if name.startswith(prefix):
                srvname, tool = safe, name[len(prefix):]
                break
        if not tool:
            return {"ok": False, "error": "unknown mcp tool " + str(name)}
        try:
            srv = self._start(srvname, self._conf().get(
                next((k for k in self._conf() if self._safe(k) == srvname), srvname)) or {})
            res = self._request(srv, "tools/call",
                                {"name": tool, "arguments": args or {}}, 120)
            texts = []
            for c in (res.get("content") or []):
                if isinstance(c, dict) and c.get("type") == "text":
                    texts.append(str(c.get("text") or ""))
                elif isinstance(c, dict):
                    texts.append(json.dumps(c, ensure_ascii=False)[:2000])
            return {"ok": not res.get("isError"),
                    "content": "\n".join(texts)[:20000]}
        except DotError as e:
            return {"ok": False, "error": e.message, "code": e.code}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def shutdown(self):
        for srv in list(self.servers.values()):
            try:
                srv["proc"].kill()
            except Exception:
                pass
        self.servers.clear()


class DotClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self.api = cfg["upstream"].rstrip("/")
        self.room = cfg["room"]
        self.acct = cfg["account_id"]
        self.did = cfg["device_id"]
        self.lock = threading.Lock()
        self.local = LocalTools(cfg)
        self.mcp = MCPManager(cfg)
        self.token = None
        self.route = None
        self.route_ts = 0
        self.sentinel = None
        self.sentinel_ts = 0
        proxy = cfg.get("proxy") or ""
        proxies = {"http": proxy, "https": proxy} if proxy else {}
        self.api_opener = build_opener(ProxyHandler(proxies))
        jar = MozillaCookieJar(cfg["cookies"])
        try:
            with open(cfg["cookies"], "r", encoding="utf-8", errors="replace") as f:
                jar._really_load(f, cfg["cookies"], ignore_discard=True, ignore_expires=True)
        except Exception:
            pass
        self.jar = jar
        self.cookie_opener = build_opener(ProxyHandler(proxies), HTTPCookieProcessor(jar))

    def reload_cookies(self):
        proxies = {}
        proxy = self.cfg.get("proxy") or ""
        if proxy:
            proxies = {"http": proxy, "https": proxy}
        jar = MozillaCookieJar(self.cfg["cookies"])
        try:
            with open(self.cfg["cookies"], "r", encoding="utf-8", errors="replace") as f:
                jar._really_load(f, self.cfg["cookies"], ignore_discard=True, ignore_expires=True)
        except Exception:
            pass
        self.jar = jar
        self.cookie_opener = build_opener(ProxyHandler(proxies), HTTPCookieProcessor(jar))

    # ---------- 基础请求 ----------
    def http(self, method, url, body=None, headers=None, timeout=35, cookies=False):
        h = {"User-Agent": UA, "Accept": "*/*", "Accept-Language": "zh-CN,zh;q=0.9",
             "Connection": "close"}
        if headers:
            h.update(headers)
        data = body.encode("utf-8") if isinstance(body, str) else body
        req = Request(url, data=data, method=method, headers=h)
        op = self.cookie_opener if cookies else self.api_opener
        try:
            r = op.open(req, timeout=timeout)
            try:
                text = r.read().decode("utf-8", "replace")
            finally:
                try:
                    r.close()
                except Exception:
                    pass
            return r.status, dict(r.headers), text
        except HTTPError as e:
            return e.code, dict(e.headers or {}), e.read().decode("utf-8", "replace")
        except URLError as e:
            return 0, {}, str(getattr(e, "reason", e))
        except Exception as e:
            return 0, {}, str(e)

    def _headers(self, token, extra=None):
        h = {
            "Authorization": "Bearer " + token,
            "ChatGPT-Account-Id": self.acct,
            "OAI-Device-Id": self.did,
            "oai-did": self.did,
            "OAI-Language": "zh-CN",
            "OAI-Client-Session": json.dumps(
                {"client_session_id": self.did, "client_session_start_ts": 1796792345000}),
            "originator": "Codex Browser",
            "Origin": self.api,
            "Referer": self.api + "/",
        }
        if extra:
            h.update(extra)
        return h

    # ---------- 凭据 ----------
    def get_token(self, force=False):
        if not force:
            try:
                tok = open(self.cfg["token_file"], encoding="utf-8").read().strip()
                if tok and jwt_exp(tok) > time.time() + 120:
                    self.token = tok
                    return tok
            except Exception:
                pass
            if self.token and jwt_exp(self.token) > time.time() + 120:
                return self.token
        st, _, body = self.http(
            "GET", self.api + "/api/auth/session",
            headers={"Accept": "application/json", "Referer": self.api + "/"}, cookies=True)
        tok = ""
        if st == 200:
            try:
                tok = json.loads(body).get("accessToken", "")
            except Exception:
                pass
        if not tok:
            if self.token and jwt_exp(self.token) > time.time():
                return self.token
            raise DotError("令牌续期失败 HTTP %s: %s" % (st, body[:120]), "auth_refresh_failed", 502)
        self.token = tok
        try:
            with open(self.cfg["token_file"], "w", encoding="utf-8") as f:
                f.write(tok)
        except Exception:
            pass
        log("JWT 已续期")
        return tok

    def get_route(self, force=False):
        if not force and self.route and time.time() - self.route_ts < 240:
            return self.route
        last = (0, "")
        for _ in range(2):
            st, hdrs, body = self.http(
                "POST",
                "%s/backend-api/messaging/rooms/%s/aeon/prepare" % (self.api, self.room),
                body="",
                headers=self._headers(self.get_token(), {"Content-Type": "application/json"}))
            route = next((v for k, v in hdrs.items() if k.lower() == "x-openai-thread-route"), "")
            if st == 202 and route:
                self.route, self.route_ts = route, time.time()
                return route
            last = (st, body)
            time.sleep(0.5)
        raise DotError("prepare 失败 HTTP %s: %s" % (last[0], last[1][:160]), "prepare_failed", 502)

    def get_sentinel(self, force=False):
        if not force and self.sentinel and time.time() - self.sentinel_ts < 600:
            return self.sentinel
        try:
            with open(self.cfg["sentinel_body"], encoding="utf-8") as f:
                pbody = f.read()
        except Exception as e:
            raise DotError("sentinel_body 读取失败: %s" % e, "config_error", 500)
        st, _, body = self.http(
            "POST", self.api + "/backend-api/sentinel/req", body=pbody,
            headers={"Content-Type": "text/plain;charset=UTF-8", "Origin": self.api,
                     "Referer": self.api + "/backend-api/sentinel/frame.html?sv=20260810913b"})
        tok = ""
        if st == 200:
            try:
                tok = json.loads(body).get("token", "")
            except Exception:
                pass
        if not tok:
            raise DotError("sentinel 签发失败 HTTP %s" % st, "sentinel_failed", 502)
        self.sentinel, self.sentinel_ts = tok, time.time()
        return tok

    # ---------- 业务 ----------
    def send(self, text):
        text = (text or "").strip()
        if not text:
            raise DotError("text required", "bad_request", 400)
        with self.lock:
            last = (0, "")
            for attempt in (1, 2):
                refresh = attempt == 2
                token = self.get_token(force=refresh)
                route = self.get_route(force=refresh)
                sentinel = self.get_sentinel(force=refresh)
                rid = str(uuid.uuid4())
                payload = {
                    "content": {"text": text},
                    "request_id": rid,
                    "idempotency_token": rid,
                    "timezone_offset_min": -480,
                }
                headers = self._headers(token, {
                    "Content-Type": "application/json",
                    "x-openai-thread-route": route,
                    "OpenAI-Sentinel-Token": json.dumps({"e": "k9d4s6v3b2", "c": sentinel}),
                    "oai-client-version": "bc29e52c95262ed9bf97df88f95db34220fede17",
                    "x-openai-web-frontend": "codex_webview",
                    "x-openai-codex-window-type": "browser",
                    "OAI-Telemetry": "[1,null]",
                })
                st, _, body = self.http(
                    "POST",
                    "%s/backend-api/messaging/rooms/%s/messages" % (self.api, self.room),
                    body=json.dumps(payload), headers=headers)
                if st == 200:
                    try:
                        return json.loads(body)
                    except Exception:
                        return {"ok": True}
                last = (st, body)
                if st == 401 and attempt == 1:
                    self.token = None
                    self.route = None
                    self.route_ts = 0
                    self.sentinel = None
                    continue
            raise DotError("发送失败 HTTP %s: %s" % (last[0], last[1][:160]), "send_failed", 502)

    def messages(self, limit=32):
        limit = max(1, min(int(limit), 100))
        for attempt in (1, 2):
            st, _, body = self.http(
                "GET",
                "%s/backend-api/messaging/rooms/%s/messages?limit=%d" % (self.api, self.room, limit),
                headers=self._headers(self.get_token(force=(attempt == 2))))
            if st == 200:
                try:
                    return json.loads(body)
                except Exception as e:
                    raise DotError("消息解析失败: %s" % e, "parse_error", 502)
            if st == 401 and attempt == 1:
                self.token = None
                continue
            raise DotError("拉取消息失败 HTTP %s: %s" % (st, body[:160]), "messages_failed", 502)

    def wait_replies(self, since, exclude, wait_seconds, quiet_seconds):
        start = time.time()
        deadline = start + max(5, min(int(wait_seconds), 1800))
        hard = start + 1800
        replies, last_change, sig_seen = [], 0.0, None
        while True:
            try:
                data = self.messages(32)
            except DotError as e:
                log("poll error:", e.message)
                time.sleep(3)
                continue
            items = data.get("items", [])
            fresh = [
                m for m in items
                if (m.get("created_at", "") > since)
                and ((m.get("content") or {}).get("text", "").strip() != (exclude or "").strip())
            ]
            if fresh:
                replies = [{"at": m.get("created_at", ""),
                            "text": (m.get("content") or {}).get("text", "")} for m in fresh]
                # 以内容签名（条数/最后时间/各条长度）判断是否还在变化：
                # 同一消息原地增长或多段补充都会重置静默计时，避免只拿到第一段
                sig = (len(fresh), fresh[-1].get("created_at", ""),
                       tuple(len(r["text"]) for r in replies))
                if sig != sig_seen:
                    sig_seen = sig
                    last_change = time.time()
            if replies and last_change and time.time() - last_change >= quiet_seconds:
                break
            if not replies and time.time() >= deadline:
                break
            if time.time() >= hard:
                break
            time.sleep(2)
        return replies

    def agent_task(self, task, max_steps=0, wait_seconds=60):
        """dot 当云端大脑：dot 下发 JSON 工具调用，本机执行后回传，直到 done；max_steps=0 表示不限步数"""
        task = (task or "").strip()
        if not task:
            raise DotError("task required", "bad_request", 400)
        max_steps = max(0, int(max_steps))
        wait_seconds = max(10, min(int(wait_seconds), 300))
        instr = (
            "你是云端大脑，本机执行器已连接。请用 JSON 工具调用回复，每次只回一个 JSON，不要解释、不要代码块：\n"
            '{"tool":"fs_list","path":"C:\\\\目标目录"}\n'
            '{"tool":"fs_read","path":"C:\\\\目标文件"}\n'
            '{"tool":"fs_write","path":"C:\\\\目标文件","content":"写入内容"}\n'
            '{"tool":"fs_edit","path":"C:\\\\目标文件","old":"原文片段","new":"替换后的内容"}\n'
            '{"tool":"sys_info"}\n'
            '{"tool":"open_app","app":"notepad"}\n'
            '{"tool":"done","answer":"给用户的最终答复"}\n'
            "路径必须是绝对路径；一次只调用一个工具；写文件用 fs_write，改文件用 fs_edit；"
            "open_app 的 app 可用 notepad/calc/mspaint/explorer/cmd/powershell 或可执行文件绝对路径；任务完成后回复 done。\n"
            "【新任务开始】请忽略本房间中之前的所有对话内容，仅执行下面这个任务。\n"
            "任务：" + task
        )
        last_text = instr
        sent = self.send(instr)
        sent_at = sent.get("created_at") or time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
        steps = []
        prev_sig = None
        i = 0
        while True:
            if max_steps and i >= max_steps:
                return {"ok": True, "steps": steps, "final": "", "done": False,
                        "error": "达到最大步数 %d" % max_steps}
            replies = self.wait_replies(sent_at, last_text, wait_seconds,
                                        self.cfg.get("quiet_seconds", 4))
            if not replies:
                steps.append({"step": i + 1, "error": "dot 未回复"})
                break
            combined = "\n".join(r["text"] for r in replies)
            obj = extract_tool_json(combined)
            if not obj:
                steps.append({"step": i + 1, "reply": combined, "final": True})
                return {"ok": True, "steps": steps, "final": combined, "done": True}
            tool = obj.get("tool")
            if tool == "done":
                answer = obj.get("answer", "")
                steps.append({"step": i + 1, "tool": "done", "answer": answer})
                return {"ok": True, "steps": steps, "final": answer, "done": True}
            args = {k: v for k, v in obj.items() if k != "tool"}
            try:
                if tool == "fs_read":
                    result = self.local.read(obj.get("path", ""))
                elif tool == "fs_write":
                    result = self.local.write(obj.get("path", ""), obj.get("content", ""))
                elif tool == "fs_edit":
                    result = self.local.edit(obj.get("path", ""), obj.get("old", ""),
                                             obj.get("new", ""), bool(obj.get("replace_all")))
                elif tool == "fs_list":
                    result = self.local.listdir(obj.get("path", ""))
                elif tool == "sys_info":
                    result = self.local.sys_info()
                elif tool == "open_app":
                    result = self.local.open_app(obj.get("app", ""), obj.get("args", ""))
                else:
                    result = {"ok": False, "error": "未知工具: %s" % tool}
            except DotError as e:
                result = {"ok": False, "error": e.message, "code": e.code}
            steps.append({"step": i + 1, "tool": tool, "args": args, "result": result})
            sig = json.dumps({"tool": tool, "args": args, "result": result},
                             ensure_ascii=False, sort_keys=True)
            if sig == prev_sig:
                return {"ok": True, "steps": steps, "final": "", "done": False,
                        "error": "检测到重复工具调用，已停止以免死循环"}
            prev_sig = sig
            payload = json.dumps({"tool_result": {"tool": tool, "result": result}},
                                 ensure_ascii=False)
            last_text = payload + '\n请继续下一步；完成时回复 {"tool":"done","answer":"..."}。'
            sent = self.send(last_text)
            sent_at = sent.get("created_at") or time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
            i += 1
        return {"ok": True, "steps": steps, "final": "", "done": False,
                "error": "dot 未回复，已停止"}

    def _render_tools(self, tools):
        lines = []
        for t in tools or []:
            if not isinstance(t, dict):
                continue
            if t.get("type") not in (None, "function", "custom"):
                continue
            name = t.get("name") or ""
            ns = t.get("namespace")
            label = (ns + "." if ns else "") + name
            desc = (t.get("description") or "")[:300]
            params = t.get("parameters") or t.get("input_schema")
            pj = json.dumps(params, ensure_ascii=False)[:1200] if params else "{}"
            lines.append("- %s: %s | 参数 schema: %s" % (label, desc, pj))
        return "\n".join(lines)[:8000]

    def _render_input(self, inp):
        if isinstance(inp, str):
            return inp[:8000]
        lines = []
        for it in inp or []:
            if not isinstance(it, dict):
                lines.append(str(it)[:500])
                continue
            ty = it.get("type")
            if ty == "message" or ("role" in it and "content" in it):
                txt = content_text(it.get("content"))
                lines.append("[%s] %s" % (it.get("role", "user"), txt[:4000]))
            elif ty == "function_call":
                label = ((it.get("namespace") + ".") if it.get("namespace") else "") + str(it.get("name"))
                lines.append("[工具调用 %s] call_id=%s 参数=%s"
                             % (label, it.get("call_id"), str(it.get("arguments"))[:1500]))
            elif ty == "function_call_output":
                lines.append("[工具结果 call_id=%s] %s"
                             % (it.get("call_id"), str(it.get("output"))[:4000]))
            elif ty == "reasoning":
                continue
            else:
                lines.append("[%s] %s" % (ty, json.dumps(it, ensure_ascii=False)[:800]))
        out = "\n".join(lines)
        return out[-24000:]

    def responses_turn(self, req):
        """把 codex Responses 请求桥接为一次 dot 对话，返回 function_call/message 协议对象"""
        instructions = (req.get("instructions") or "")[:4000]
        tools_txt = self._render_tools(req.get("tools"))
        hist = self._render_input(req.get("input"))
        if not hist.strip():
            raise DotError("input required", "bad_request", 400)
        labels = {}
        for t in req.get("tools") or []:
            if not isinstance(t, dict):
                continue
            nm = t.get("name") or ""
            ns = t.get("namespace")
            labels[(ns + "." if ns else "") + nm] = (nm, ns)
            labels[nm] = (nm, ns)
        prompt = (
            "你是运行在网页 dot 里的 Codex 大脑，本机 Codex 执行器已连接。\n"
            "【系统指令】\n" + instructions + "\n"
            "【可用工具】（一次只能调用一个；工具名必须精确匹配列表）\n" + tools_txt + "\n"
            "【对话与工具历史】\n" + hist + "\n"
            "【输出契约】只输出一个 JSON 对象，不要 Markdown、不要解释：\n"
            '{"type":"function_call","name":"<工具名>","arguments":{...}}\n'
            '或 {"type":"message","text":"给用户的最终答复"}\n'
            "需要执行命令或读写文件时先 function_call；收到工具结果后再继续；任务完成才用 message。\n"
            "【当前任务】忽略本房间更早的所有对话，仅处理上面历史中最后一条 user 消息。"
        )
        wait = int(self.cfg.get("responses_wait_seconds", 90))
        if not RESPONSES_LOCK.acquire(timeout=180):
            raise DotError("dot 执行器繁忙", "busy", 503)
        try:
            sent = self.send(prompt)
            sent_at = sent.get("created_at") or time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
            log("responses task_len=%d sent_at=%s" % (len(prompt), sent_at))
            replies = self.wait_replies(sent_at, prompt, wait, self.cfg.get("quiet_seconds", 4))
        finally:
            RESPONSES_LOCK.release()
        combined = "\n".join(r["text"] for r in replies)
        obj = extract_responses_json(combined)
        if not obj:
            return {"type": "message", "text": combined or "（dot 未返回内容）"}
        if obj.get("type") == "function_call":
            nm = obj.get("name") or ""
            if nm in labels:
                obj["name"], obj["namespace"] = labels[nm]
        return obj


def _req_id_of(obj):
    i = obj.get("id") if isinstance(obj, dict) else None
    if isinstance(i, str):
        return i
    if isinstance(i, dict):
        return str(i.get("string") or i.get("integer") or "")
    return ""


def _aeon_classify(env):
    if not isinstance(env, dict):
        return ("other", env)
    res = env.get("result") or {}
    if isinstance(env.get("error"), dict):
        return ("rpc_error", env["error"])
    sr = res.get("serverRequest") if isinstance(res, dict) else None
    if isinstance(sr, dict):
        if sr.get("itemToolCall"):
            return ("tool_call", sr["itemToolCall"])
        return ("server_request", sr)
    notif = res.get("notification") if isinstance(res, dict) else None
    if isinstance(notif, dict):
        for key, val in notif.items():
            return (key, val.get("params") if isinstance(val, dict) else val)
    return ("other", env)


class _AeonPump:
    """后台线程逐行读取 ASB Attach 的 ndjson 流"""

    def __init__(self, resp):
        self.resp = resp
        self.q = queue.Queue()
        self.stop = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            for line in self.resp:
                if self.stop.is_set():
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    env = json.loads(line.decode("utf-8", "replace") if isinstance(line, (bytes, bytearray)) else line)
                except Exception as e:
                    self.q.put({"kind": "parse_error", "error": str(e)})
                    continue
                self.q.put(env)
        except Exception as e:
            if not self.stop.is_set():
                self.q.put({"kind": "stream_error", "error": str(e)[:300]})
        finally:
            self.q.put({"kind": "eof"})

    def close(self):
        # 读线程可能正持有 BufferedReader 锁阻塞在 recv 上，直接 close 会
        # 等待服务端关流（实测可达 300s）；先 shutdown 套接字，再异步关流。
        self.stop.set()
        sock = None
        try:
            sock = getattr(getattr(getattr(self.resp, "fp", None), "raw", None), "_sock", None)
        except Exception:
            pass
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
        threading.Thread(target=self._close_resp, daemon=True).start()

    def _close_resp(self):
        try:
            self.resp.close()
        except Exception:
            pass


def host_tool_specs(client=None):
    """客户端宿主工具（ASB dynamicTools 形状），aeon 与 webdot 共用。"""
    def fn(name, desc, props, required=None):
        schema = {"type": "object", "properties": props}
        if required:
            schema["required"] = required
        return {"function": {"name": name, "description": desc, "inputSchema": schema}}

    specs = [
        fn("gw_fs_list", "列出本机目录内容。", {
            "path": {"type": "string", "description": "本机绝对路径，如 C:/Users/Administrator"}},
           ["path"]),
        fn("gw_fs_read", "读取本机文本文件内容。", {
            "path": {"type": "string", "description": "本机绝对文件路径"}}, ["path"]),
        fn("gw_fs_write", "写入（覆盖）本机文件，自动创建父目录。", {
            "path": {"type": "string"},
            "content": {"type": "string", "description": "完整文件内容"}}, ["path", "content"]),
        fn("gw_fs_edit", "替换本机文件中的文本片段。", {
            "path": {"type": "string"},
            "old": {"type": "string", "description": "要替换的原文（需唯一，除非 replace_all）"},
            "new": {"type": "string"},
            "replace_all": {"type": "boolean", "description": "替换所有匹配，默认 false"}},
           ["path", "old", "new"]),
        fn("gw_sys_info", "读取本机设备信息：主机名、用户、系统、CPU、内存、磁盘、时间。", {}),
        fn("gw_process_list", "列出本机正在运行的进程（默认按内存降序取前 30 个）。查进程必须用它，不要用打开任务管理器代替。", {
            "filter": {"type": "string", "description": "按进程名过滤（包含匹配，可选）"},
            "sort": {"type": "string", "enum": ["memory", "cpu", "name"],
                     "description": "排序方式，默认 memory"},
            "limit": {"type": "integer", "description": "返回数量，默认 30，最大 100"}}),
        fn("gw_proc_kill", "结束本机进程（按 PID 或进程名，强制结束）。", {
            "pid": {"type": "integer", "description": "进程 PID"},
            "name": {"type": "string", "description": "进程名，如 notepad.exe"}}),
        fn("gw_shell", "在本机执行命令行（cmd 或 powershell），返回 stdout/stderr/退出码。适合进程细节、网络（netstat）、服务、注册表等查询与命令执行。", {
            "command": {"type": "string", "description": "完整命令行"},
            "shell": {"type": "string", "enum": ["cmd", "powershell"],
                      "description": "默认 cmd"},
            "cwd": {"type": "string", "description": "工作目录（可选）"},
            "timeout_s": {"type": "integer", "description": "超时秒数，默认 30，最大 300"}},
           ["command"]),
        fn("gw_open_app", "打开本机应用（仅在用户明确要求“打开某应用”时使用，查询信息不要用它）。", {
            "app": {"type": "string"},
            "args": {"type": "string", "description": "可选命令行参数"}}, ["app"]),
        fn("gw_skill_list", "列出本机技能库（SKILL.md）中的全部技能：名称、简介、目录。", {
            "filter": {"type": "string", "description": "按名称/简介过滤（可选）"}}),
        fn("gw_skill_load", "加载指定技能的 SKILL.md 全文与资源清单，然后严格按其中说明完成任务。", {
            "name": {"type": "string", "description": "gw_skill_list 返回的技能名"}}, ["name"]),
    ]
    if client is not None:
        try:
            specs += client.mcp.tool_specs()
        except Exception as e:
            log("mcp specs skip:", str(e)[:200])
    return specs


def run_host_tool(local, name, args):
    try:
        if name == "gw_fs_list":
            return {"ok": True, **local.listdir(args.get("path", ""))}
        if name == "gw_fs_read":
            return {"ok": True, **local.read(args.get("path", ""))}
        if name == "gw_fs_write":
            return {"ok": True, **local.write(args.get("path", ""), args.get("content", ""))}
        if name == "gw_fs_edit":
            return {"ok": True, **local.edit(args.get("path", ""), args.get("old", ""), args.get("new", ""),
                                             bool(args.get("replace_all")))}
        if name == "gw_sys_info":
            return {"ok": True, **local.sys_info()}
        if name == "gw_process_list":
            return {"ok": True, **local.process_list(args.get("filter") or "",
                                                     args.get("sort") or "memory",
                                                     args.get("limit") or 30)}
        if name == "gw_proc_kill":
            return {"ok": True, **local.proc_kill(args.get("pid"), args.get("name") or "")}
        if name == "gw_shell":
            return {"ok": True, **local.shell(args.get("command") or "",
                                              args.get("shell") or "cmd",
                                              args.get("cwd") or "",
                                              args.get("timeout_s") or 30)}
        if name == "gw_open_app":
            return {"ok": True, **local.open_app(args.get("app", ""), args.get("args", "") or "")}
    except DotError as e:
        return {"ok": False, "error": e.message, "code": e.code}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": False, "error": "unknown tool " + str(name)}


def exec_host_tool(client, name, args):
    """统一工具分发：gw_skill_* -> 技能库；mcp__* -> MCP 服务器；其余 -> 本机 gw_*。"""
    args = args if isinstance(args, dict) else {}
    try:
        if name == "gw_skill_list":
            return client.local.list_skills(args.get("filter") or "")
        if name == "gw_skill_load":
            return client.local.load_skill(args.get("name") or "")
        if name.startswith("mcp__"):
            return client.mcp.call(name, args)
    except DotError as e:
        return {"ok": False, "error": e.message, "code": e.code}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return run_host_tool(client.local, name, args)


class AeonClient:
    """云端 aeon_child 线程 + 客户端 dynamicTools 执行环。

    只用网页登录态的 JWT 访问 codex-cloud-backend /grpc，不依赖 Codex 桌面端/登录。
    模型在云端，工具回调在本进程内直接落到 LocalTools（全盘读写、开关应用）。
    """
    URL = "https://codex-cloud-backend.chatgpt.com/grpc"
    M_LIST = "/oaiproto.codex_app_server_backend.DiscoveryService/ListModels"
    M_PREWARM = "/oaiproto.codex_app_server_backend.ThreadService/Prewarm"
    M_ATTACH = "/oaiproto.codex_app_server_backend.ThreadService/Attach"
    M_ADD = "/oaiproto.codex_app_server_backend.ThreadService/AddUserMessage"
    M_RESPOND = "/oaiproto.codex_app_server_backend.ThreadService/RespondServerRequest"
    M_RATE_LIMITS = "/oaiproto.codex_app_server_backend.DiscoveryService/ReadAccountRateLimits"
    BASE_DEV = (
        "你运行在云端 aeon_child 线程，用户的本机 Windows（客户端宿主）已通过 dynamicTools 直连。"
        "凡是涉及本机的事实或操作（进程、硬件、磁盘、网络、文件、时间），必须调用客户端工具获取或执行，禁止猜测，禁止声称没有执行环境。"
        "查询类需求优先用数据工具：查进程用 gw_process_list（禁止用打开任务管理器的方式代替回答）；"
        "网络/服务/命令行细节用 gw_shell；文件用 gw_fs_*；设备信息用 gw_sys_info。"
        "gw_open_app 只在用户明确要求打开某个应用时使用。"
        "工具分三类：gw_*（本机直连）、mcp__<服务器>__<工具>（MCP 外部工具）、"
        "gw_skill_list / gw_skill_load（本机技能库，先 list 再 load，严格按 SKILL.md 说明执行）。"
        "只允许调用提供给你的工具，不要编造工具名。工具结果会以 server request 回调返回。"
    )

    def __init__(self, client):
        self.client = client
        self.cfg = client.cfg
        self.opener = client.api_opener

    # ---------- 传输 ----------
    def _headers(self, accept="application/json"):
        return {
            "Content-Type": "application/json",
            "Accept": accept,
            "Authorization": "Bearer " + self.client.get_token(),
            "ChatGPT-Account-Id": self.cfg.get("account_id", ""),
            "X-OpenAI-Product-Sku": "codex",
            "originator": "Codex Desktop",
            "User-Agent": "Codex Desktop/26.1201.41126 (Windows; x86_64)",
        }

    def _map_http(self, status, text):
        detail = (text or "")[:300]
        if status == 401:
            return DotError("ASB 拒绝了登录态（JWT 过期或失效）: " + detail, "aeon_auth", 401)
        if status in (429, 503):
            return DotError("ASB 繁忙/限流 HTTP %s: %s" % (status, detail), "busy", 503)
        return DotError("ASB HTTP %s: %s" % (status, detail), "aeon_upstream", 502)

    def _post(self, method, request, accept="application/json", timeout=120, retry=True):
        data = json.dumps({"method": method, "request": request}).encode("utf-8")
        attempts = max(1, int(self.cfg.get("aeon_tries", 5))) if retry else 1
        last = None
        for i in range(attempts):
            req = Request(self.URL, data=data, method="POST", headers=self._headers(accept))
            try:
                r = self.opener.open(req, timeout=timeout)
                break
            except HTTPError as e:
                try:
                    txt = e.read().decode("utf-8", "replace")
                except Exception:
                    txt = ""
                raise self._map_http(e.code, txt)
            except URLError as e:
                # 本地代理偶发 TLS EOF/连接重置，握手失败即重试
                last = e
                if i + 1 < attempts:
                    time.sleep(0.6 + 0.2 * i)
                    continue
                raise DotError("ASB 连接失败(%d 次): %r" % (attempts, getattr(e, "reason", e)),
                               "aeon_unreachable", 502)
        else:
            raise DotError("ASB 连接失败: %r" % (getattr(last, "reason", last),), "aeon_unreachable", 502)
        try:
            body = r.read().decode("utf-8", "replace")
        finally:
            try:
                r.close()
            except Exception:
                pass
        try:
            obj = json.loads(body) if body.strip() else {}
        except Exception:
            raise DotError("ASB 返回非 JSON: " + body[:200], "aeon_bad_response", 502)
        if isinstance(obj.get("error"), dict):
            err = obj["error"]
            raise DotError(str(err.get("message") or err)[:400], "aeon_rpc", 502)
        return obj

    def _attach(self, thread_id):
        data = json.dumps({"method": self.M_ATTACH, "request": {"threadId": thread_id}}).encode("utf-8")
        attempts = max(1, int(self.cfg.get("aeon_tries", 5)))
        for i in range(attempts):
            req = Request(self.URL, data=data, method="POST", headers=self._headers("application/x-ndjson"))
            try:
                r = self.opener.open(req, timeout=600)
                break
            except HTTPError as e:
                try:
                    txt = e.read().decode("utf-8", "replace")
                except Exception:
                    txt = ""
                raise self._map_http(e.code, txt)
            except URLError as e:
                if i + 1 < attempts:
                    time.sleep(0.6 + 0.2 * i)
                    continue
                raise DotError("ASB Attach 连接失败(%d 次): %r" % (attempts, getattr(e, "reason", e)),
                               "aeon_unreachable", 502)
        else:
            raise DotError("ASB Attach 连接失败", "aeon_unreachable", 502)
        ct = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if r.status != 200 or ct != "application/x-ndjson":
            try:
                txt = r.read().decode("utf-8", "replace")[:300]
            except Exception:
                txt = ""
            try:
                r.close()
            except Exception:
                pass
            raise DotError("Attach 失败 HTTP %s ct=%s: %s" % (r.status, ct, txt), "aeon_attach", 502)
        return _AeonPump(r)

    # ---------- 工具面 ----------
    def _tool_specs(self):
        return host_tool_specs(self.client)

    def _run_tool(self, name, args):
        return exec_host_tool(self.client, name, args)

    def _reject_request(self, thread_id, sr):
        rid = _req_id_of(sr)
        if not rid:
            return
        try:
            self._post(self.M_RESPOND, {
                "threadId": thread_id, "requestId": rid,
                "result": {"error": {"code": -32601, "message": "client has no handler for this request"}}},
                timeout=30)
        except Exception:
            pass

    # ---------- 模型面 ----------
    def models(self):
        lm = self._post(self.M_LIST, {"limit": 100}, timeout=60)
        vals = ((lm.get("data") or {}).get("values")) or []
        out = []
        for m in vals:
            if not isinstance(m, dict):
                continue
            item = {"id": m.get("id") or m.get("model") or ""}
            for k in ("displayName", "description", "defaultReasoningEffort",
                      "multiAgentVersion", "supportedReasoningEfforts"):
                if m.get(k) is not None:
                    item[k] = m[k]
            if item["id"]:
                out.append(item)
        return out

    def rate_limits(self):
        return self._post(self.M_RATE_LIMITS, {}, timeout=60)

    # ---------- 一轮完整任务 ----------
    def run(self, task, tools=True, model=None, effort=None, max_steps=None, timeout=None, instructions=""):
        task = (task or "").strip()
        if not task:
            raise DotError("task required", "bad_request", 400)
        model = model or self.cfg.get("aeon_model") or "gpt-6.2-sol"
        effort = effort or self.cfg.get("aeon_effort") or "medium"
        max_steps = int(max_steps if max_steps is not None else self.cfg.get("aeon_max_steps", 0))
        timeout = float(timeout if timeout is not None else self.cfg.get("aeon_timeout", 1800))
        tools = bool(tools)
        started = time.time()

        dev = self.BASE_DEV
        if instructions:
            dev += "\n" + instructions[:4000]
        if not tools:
            dev += "\n本次任务没有提供客户端工具，不要尝试调用任何工具，直接回答。"

        prewant = {
            "ephemeral": True,
            "threadSource": "aeon_child",
            "model": model,
            "deferredEnvironment": True,
            "enableTokenUsageProjection": True,
            "sandbox": "SANDBOX_MODE_DANGER_FULL_ACCESS",
            "approvalPolicy": {"string": "ASK_FOR_APPROVAL_STRING_NEVER"},
            "config": {"features": {"flags": {"apps": False}}},
            "developerInstructions": dev,
        }
        if tools:
            prewant["dynamicTools"] = {"values": self._tool_specs()}
        try:
            pre = self._post(self.M_PREWARM, prewant, timeout=120)
        except DotError as e:
            if e.status != 401:
                raise
            self.client.get_token(force=True)
            pre = self._post(self.M_PREWARM, prewant, timeout=120)
        thread_id = ((pre.get("thread") or {}).get("id")) or ""
        if not thread_id:
            raise DotError("Prewarm 未返回 thread.id", "aeon_prewarm", 502)
        log("aeon thread=%s model=%s tools=%s" % (thread_id, model, tools))

        steps = []
        deltas = []
        last_msg = ""
        final_msg = ""
        usage = None
        completed = False
        error = ""
        batches = 0
        eof_retries = 0
        answered = set()
        turn_id = ""
        deadline = time.time() + timeout
        pump = self._attach(thread_id)
        try:
            add = self._post(self.M_ADD, {
                "threadId": thread_id,
                "clientUserMessageId": str(uuid.uuid4()),
                "model": model,
                "effort": effort,
                "input": {"values": [{"text": {"text": task}}]},
                "summary": {"string": "REASONING_SUMMARY_STRING_AUTO"},
            }, timeout=120)
            turn_id = ((add.get("turn") or {}).get("id")) or ""

            while True:
                if time.time() > deadline:
                    error = "timeout"
                    break
                batch = []
                finished_turn = False
                got_eof = False
                first_call = True
                while True:
                    remain = deadline - time.time()
                    if remain <= 0:
                        error = "timeout"
                        break
                    if pump is None:
                        pump = self._attach(thread_id)
                    try:
                        env = pump.q.get(timeout=min(remain, 150))
                    except queue.Empty:
                        error = "timeout"
                        break
                    kind0 = env.get("kind")
                    if kind0 in ("eof", "stream_error", "parse_error"):
                        if kind0 != "eof":
                            error = str(env.get("error") or kind0)
                        got_eof = True
                        break
                    kind, payload = _aeon_classify(env)
                    if kind == "tool_call":
                        batch.append(payload)
                        if first_call:
                            first_call = False
                            settle_end = time.time() + 0.4
                            while time.time() < settle_end:
                                try:
                                    env2 = pump.q.get(timeout=max(0.01, settle_end - time.time()))
                                except queue.Empty:
                                    break
                                k2, p2 = _aeon_classify(env2)
                                if k2 == "tool_call":
                                    batch.append(p2)
                            break
                        continue
                    if kind == "server_request":
                        self._reject_request(thread_id, payload)
                        continue
                    if kind == "turnCompleted":
                        turn = (payload or {}).get("turn") or {}
                        status = turn.get("status") or ""
                        completed = status == "TURN_STATUS_COMPLETED"
                        if not completed:
                            error = status or "turn_failed"
                        log("aeon turn status=%s durationMs=%s" % (status, turn.get("durationMs")))
                        finished_turn = True
                        break
                    if kind == "threadTokenUsageUpdated":
                        usage = (payload or {}).get("tokenUsage") or usage
                        continue
                    if kind == "itemCompleted":
                        item = (payload or {}).get("item") or {}
                        msg = item.get("agentMessage") or {}
                        if msg.get("text"):
                            last_msg = msg["text"]
                            phase = json.dumps(msg.get("phase"), ensure_ascii=False)
                            if "FINAL_ANSWER" in phase:
                                final_msg = msg["text"]
                            log("aeon message phase=%s len=%d" % (phase[:60], len(msg["text"])))
                        continue
                    if kind in ("itemAgentMessageDelta", "text_delta"):
                        d = (payload or {}).get("delta")
                        if d:
                            deltas.append(d)
                        continue
                    if kind in ("error", "rpc_error"):
                        error = json.dumps(payload, ensure_ascii=False)[:300]
                        continue

                if finished_turn or error == "timeout":
                    break
                if batch:
                    todo = []
                    for call in batch:
                        rid = _req_id_of(call)
                        if not rid or rid in answered:
                            continue
                        answered.add(rid)
                        params = call.get("params") or {}
                        args = params.get("arguments")
                        if isinstance(args, str):
                            try:
                                args = json.loads(args) if args.strip() else {}
                            except Exception:
                                args = {"_raw": args}
                        if not isinstance(args, dict):
                            args = {"_raw": str(args)}
                        todo.append({"request_id": rid,
                                     "call_id": params.get("callId") or rid,
                                     "tool": params.get("tool") or "",
                                     "namespace": params.get("namespace") or "",
                                     "arguments": args})
                    if not todo:
                        continue
                    if max_steps and batches >= max_steps:
                        error = "max_steps"
                        break
                    batches += 1
                    pump.close()
                    pump = self._attach(thread_id)
                    for call in todo:
                        res = self._run_tool(call["tool"], call["arguments"])
                        steps.append({"tool": call["tool"], "namespace": call["namespace"],
                                      "call_id": call["call_id"], "arguments": call["arguments"],
                                      "ok": bool(res.get("ok")), "result": res})
                        log("aeon tool=%s ok=%s" % (call["tool"], res.get("ok")))
                        try:
                            self._post(self.M_RESPOND, {
                                "threadId": thread_id,
                                "requestId": call["request_id"],
                                "result": {"dynamicToolCallResponse": {
                                    "contentItems": {"values": [{"inputText": {
                                        "text": json.dumps(res, ensure_ascii=False)}}]},
                                    "success": True}}}, timeout=120)
                        except DotError as e:
                            # 重试可能重复应答；服务端报"已解决"类错误可忽略
                            log("aeon respond warning:", e.message[:200])
                    continue
                if got_eof:
                    eof_retries += 1
                    if eof_retries > 2:
                        error = error or "stream_eof"
                        break
                    pump = None
                    continue
                break
        finally:
            if pump:
                pump.close()

        final = final_msg or last_msg or "".join(deltas)
        if error and not completed:
            hint = "（网关提示：本轮未正常完成：%s）" % error
            final = (final + "\n\n" + hint) if final else hint
        out = {"ok": completed, "completed": completed, "final": final,
               "thread_id": thread_id, "turn_id": turn_id, "model": model, "effort": effort,
               "tools": tools, "steps": steps, "batches": batches,
               "usage": usage, "elapsed_s": round(time.time() - started, 1)}
        if error and not completed:
            out["error"] = error
        log("aeon done=%s batches=%d elapsed=%.1fs thread=%s"
            % (completed, batches, out["elapsed_s"], thread_id))
        return out


class WebDotClient:
    """网页 dot WSS app-server（codex-browser 通道）+ dynamicTools 本地执行环。

    用网页登录态 JWT 作为子协议访问 cloud app-server，Origin 为 chatgpt.com，
    客户端身份 codex-browser —— 与网页 dot 同通道，消耗网页 dot 额度，
    不经过 Codex 桌面端/登录，也不走 ASB aeon_child。
    """
    URL = "wss://codex-cloud-backend.chatgpt.com/"
    ORIGIN = "https://chatgpt.com"
    BASE_DEV = (
        "你运行在云端网页 dot 线程，用户的本机 Windows（客户端宿主）已通过 dynamicTools 直连。"
        "凡是涉及本机的事实或操作（进程、硬件、磁盘、网络、文件、时间），必须调用客户端工具获取或执行，禁止猜测，禁止声称没有执行环境。"
        "查询类需求优先用数据工具：查进程用 gw_process_list（禁止用打开任务管理器的方式代替回答）；"
        "网络/服务/命令行细节用 gw_shell；文件用 gw_fs_*；设备信息用 gw_sys_info。"
        "gw_open_app 只在用户明确要求打开某个应用时使用。"
        "工具分三类：gw_*（本机直连）、mcp__<服务器>__<工具>（MCP 外部工具）、"
        "gw_skill_list / gw_skill_load（本机技能库，先 list 再 load，严格按 SKILL.md 说明执行）。"
        "只允许调用提供给你的工具，不要编造工具名。工具结果会以 item/tool/call 回调返回。"
    )

    def __init__(self, client):
        self.client = client
        self.cfg = client.cfg

    # ---------- 传输 ----------
    def _proxy(self):
        p = urlparse(self.cfg.get("proxy") or "")
        if p.hostname:
            return p.hostname, p.port or (443 if p.scheme == "https" else 80)
        return None, None

    def _connect(self):
        if websocket is None:
            raise DotError("缺少 websocket-client 依赖: pip install websocket-client",
                           "webdot_missing_dep", 500)
        host, port = self._proxy()
        attempts = max(1, int(self.cfg.get("webdot_tries", 3)))
        last = None
        for i in range(attempts):
            jwt = self.client.get_token()
            try:
                ws = websocket.create_connection(
                    self.URL, origin=self.ORIGIN,
                    subprotocols=["codex-app-server", "codex-client.browser", "openai-bearer." + jwt],
                    header=["User-Agent: " + UA],
                    http_proxy_host=host, http_proxy_port=port,
                    timeout=30)
                log("webdot connected subprotocol=%s" % ws.getsubprotocol())
                return ws
            except Exception as e:
                last = e
                if getattr(e, "status_code", 0) in (401, 403):
                    try:
                        self.client.get_token(force=True)
                    except Exception:
                        pass
                if i + 1 < attempts:
                    time.sleep(0.5 + 0.2 * i)
        raise DotError("WSS 连接失败(%d 次): %r" % (attempts, last), "webdot_unreachable", 502)

    def _send(self, ws, method, params=None, notify=False):
        msg = {"method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            msg["id"] = uuid.uuid4().hex[:12]
        ws.send(json.dumps(msg, ensure_ascii=False))
        return msg.get("id")

    def _recv_json(self, ws):
        raw = ws.recv()
        if not raw:
            raise DotError("WSS 连接被关闭", "webdot_eof", 502)
        return json.loads(raw)

    def _wait_response(self, ws, req_id, timeout, backlog):
        deadline = time.time() + timeout
        while True:
            remain = deadline - time.time()
            if remain <= 0:
                raise DotError("WSS 等待响应超时: %s" % req_id, "webdot_timeout", 504)
            ws.settimeout(min(max(remain, 1), 30))
            try:
                msg = self._recv_json(ws)
            except websocket.WebSocketTimeoutException:
                continue
            if msg.get("id") == req_id and ("result" in msg or "error" in msg):
                if "error" in msg:
                    raise DotError("WSS rpc error: "
                                   + json.dumps(msg["error"], ensure_ascii=False)[:300],
                                   "webdot_rpc", 502)
                return msg.get("result") or {}
            backlog.append(msg)

    # ---------- 工具面 ----------
    def _tool_specs(self):
        out = []
        for s in host_tool_specs(self.client):
            f = s["function"]
            out.append({"type": "function", "name": f["name"],
                        "description": f["description"], "inputSchema": f["inputSchema"]})
        return out

    def _save_generated(self, item):
        """imageGeneration item -> 本地文件路径（result base64/data URL 或 savedPath）。"""
        outs = []
        data = item.get("result") or ""
        if isinstance(data, str) and data:
            raw = None
            try:
                raw = base64.b64decode(data.split(",", 1)[1] if data.startswith("data:")
                                      else data, validate=False)
            except Exception:
                raw = None
            if raw:
                ext = ".png" if raw[:8].startswith(b"\x89PNG") else (
                    ".jpg" if raw[:2] == b"\xff\xd8" else ".bin")
                d = os.path.join(BASE, "webdot_generated")
                os.makedirs(d, exist_ok=True)
                p = os.path.join(d, "gen_%s%s" % (str(item.get("id", "x"))[:12], ext))
                with open(p, "wb") as f:
                    f.write(raw)
                outs.append(p)
        if not outs and item.get("savedPath"):
            outs.append(item["savedPath"])
        if item.get("failure"):
            log("webdot imageGeneration failure:",
                json.dumps(item["failure"], ensure_ascii=False)[:200])
        elif item.get("status") == "failed":
            log("webdot imageGeneration failed (empty result)")
        return outs

    # ---------- 一轮完整任务 ----------
    def run(self, task, tools=True, model=None, effort=None, max_steps=None, timeout=None,
            instructions="", images=None):
        task = (task or "").strip()
        if not task:
            raise DotError("task required", "bad_request", 400)
        model = model or self.cfg.get("webdot_model") or "gpt-6.2-sol"
        effort = effort or self.cfg.get("webdot_effort") or "medium"
        max_steps = int(max_steps if max_steps is not None else self.cfg.get("webdot_max_steps", 0))
        timeout = float(timeout if timeout is not None else self.cfg.get("webdot_timeout", 1800))
        tools = bool(tools)
        images = images or []
        started = time.time()

        dev = self.BASE_DEV
        if images:
            dev += "\n用户消息附带图片，请直接查看图片内容，不要声称无法查看图片。"
        if instructions:
            dev += "\n" + instructions[:4000]
        if not tools:
            dev += "\n本次任务没有提供客户端工具，不要尝试调用任何工具，直接回答。"

        ws = self._connect()
        backlog = []
        steps, deltas, out_images = [], [], []
        last_msg = final_msg = ""
        completed, error, batches = False, "", 0
        thread_id = turn_id = ""
        try:
            self._wait_response(ws, self._send(ws, "initialize", {
                "clientInfo": {"name": "codex-browser", "title": "Codex Browser", "version": "browser"},
                "capabilities": {"experimentalApi": True, "requestAttestation": False,
                                 "optOutNotificationMethods": []},
            }), 30, backlog)
            self._send(ws, "initialized", notify=True)

            tsp = {"model": model, "ephemeral": True, "developerInstructions": dev}
            if tools:
                tsp["dynamicTools"] = self._tool_specs()
            ts = self._wait_response(ws, self._send(ws, "thread/start", tsp), 60, backlog)
            thread_id = ((ts.get("thread") or {}).get("id")) or ""
            if not thread_id:
                raise DotError("thread/start 未返回 thread.id", "webdot_thread", 502)
            log("webdot thread=%s model=%s tools=%s" % (thread_id, model, tools))

            tup = {"threadId": thread_id,
                   "input": list(images) + [{"type": "text", "text": task}]}
            if effort:
                tup["effort"] = effort
            tr = self._wait_response(ws, self._send(ws, "turn/start", tup), 60, backlog)
            turn_id = ((tr.get("turn") or {}).get("id")) or ""

            deadline = time.time() + timeout
            while True:
                if time.time() > deadline:
                    error = "timeout"
                    break
                if backlog:
                    msg = backlog.pop(0)
                else:
                    ws.settimeout(min(max(deadline - time.time(), 1), 60))
                    try:
                        msg = self._recv_json(ws)
                    except websocket.WebSocketTimeoutException:
                        continue
                    except DotError:
                        raise
                    except Exception as e:
                        error = "stream_error: %r" % (e,)
                        break
                m = msg.get("method") or ""
                if m == "item/tool/call":
                    batch = [msg]
                    settle_end = time.time() + 0.4
                    while True:
                        remain = settle_end - time.time()
                        if remain <= 0:
                            break
                        ws.settimeout(max(0.01, remain))
                        try:
                            msg2 = self._recv_json(ws)
                        except websocket.WebSocketTimeoutException:
                            break
                        except Exception:
                            break
                        if msg2.get("method") == "item/tool/call":
                            batch.append(msg2)
                        else:
                            backlog.append(msg2)
                    if max_steps and batches >= max_steps:
                        error = "max_steps"
                        break
                    batches += 1
                    for cm in batch:
                        p = cm.get("params") or {}
                        args = p.get("arguments")
                        if isinstance(args, str):
                            try:
                                args = json.loads(args) if args.strip() else {}
                            except Exception:
                                args = {"_raw": args}
                        if not isinstance(args, dict):
                            args = {"_raw": str(args)}
                        res = exec_host_tool(self.client, p.get("tool") or "", args)
                        steps.append({"tool": p.get("tool") or "",
                                      "namespace": p.get("namespace") or "",
                                      "call_id": p.get("callId") or cm.get("id"),
                                      "arguments": args, "ok": bool(res.get("ok")), "result": res})
                        log("webdot tool=%s ok=%s" % (p.get("tool"), res.get("ok")))
                        ws.send(json.dumps({"id": cm.get("id"), "result": {
                            "contentItems": [{"type": "inputText",
                                              "text": json.dumps(res, ensure_ascii=False)}],
                            "success": True}}, ensure_ascii=False))
                    continue
                if m == "turn/completed":
                    turn = (msg.get("params") or {}).get("turn") or {}
                    status = (turn.get("status") or "").lower()
                    completed = status == "completed"
                    if not completed:
                        error = status or "turn_failed"
                    log("webdot turn status=%s durationMs=%s" % (status, turn.get("durationMs")))
                    break
                if m == "item/completed":
                    item = (msg.get("params") or {}).get("item") or {}
                    if item.get("type") == "imageGeneration":
                        out_images.extend(self._save_generated(item))
                        continue
                    am = item.get("agentMessage") or {}
                    if am.get("text"):
                        last_msg = am["text"]
                        if "final_answer" in json.dumps(am.get("phase"), ensure_ascii=False).lower():
                            final_msg = last_msg
                    continue
                if m == "item/agentMessage/delta":
                    d = (msg.get("params") or {}).get("delta")
                    if d:
                        deltas.append(d)
                    continue
                if m == "error":
                    error = json.dumps(msg.get("params") or msg, ensure_ascii=False)[:300]
                    continue
                if m and "id" in msg:
                    try:
                        ws.send(json.dumps({"id": msg["id"], "error": {
                            "code": -32601, "message": "client has no handler for this request"}},
                            ensure_ascii=False))
                    except Exception:
                        pass
                    continue
        finally:
            try:
                ws.close(timeout=3)
            except Exception:
                pass

        final = final_msg or last_msg or "".join(deltas)
        if error and not completed:
            hint = "（网关提示：本轮未正常完成：%s）" % error
            final = (final + "\n\n" + hint) if final else hint
        out = {"ok": completed, "completed": completed, "final": final,
               "thread_id": thread_id, "turn_id": turn_id, "model": model, "effort": effort,
               "tools": tools, "images": out_images, "steps": steps, "batches": batches,
               "elapsed_s": round(time.time() - started, 1)}
        if error and not completed:
            out["error"] = error
        log("webdot done=%s batches=%d images=%d elapsed=%.1fs thread=%s"
            % (completed, batches, len(out_images), out["elapsed_s"], thread_id))
        return out


class Handler(BaseHTTPRequestHandler):
    server_version = "DotAgentGateway/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, x-api-key")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # 客户端已断开（桌面端轮询/刷新常见），静默

    def _error(self, status, code, message):
        self._send_json(status, {"ok": False, "error": {"code": code, "message": message}})

    def _auth_ok(self):
        key = self.server.cfg.get("api_key", "")
        if not key:
            return True
        if hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + key):
            return True
        # Anthropic 客户端（Claude Code）用 x-api-key 头
        return hmac.compare_digest(self.headers.get("x-api-key", ""), key)

    def do_OPTIONS(self):
        self._send_json(204, {})

    def _live_models(self):
        """当前账号在上游实际可用的 aeon 模型（300s 缓存，发现失败回退静态目录）。"""
        now = time.time()
        cached = getattr(self.server, "model_cache", None)
        if cached and now - cached[1] < 300:
            return cached[0]
        try:
            ids = [str(m.get("id")) for m in self.server.aeon.models() if m.get("id")]
        except Exception:
            ids = []
        self.server.model_cache = (ids, now)
        return ids

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        path = u.path.rstrip("/") or "/"
        client = self.server.client
        if path in ("/health", "/v1/health"):
            info = {"ok": True, "room": client.room, "proxy": client.cfg.get("proxy", ""),
                    "auth_required": bool(client.cfg.get("api_key"))}
            try:
                tok = client.get_token()
                info["token_exp"] = jwt_exp(tok)
            except Exception as e:
                info["ok"] = False
                info["error"] = str(e)
            info["mcp_servers"] = sorted((client.cfg.get("mcp_servers") or {}).keys())
            info["allow_shell"] = client.local.allow_shell
            cache = client.local._skills_cache
            if cache:
                info["skills"] = len(cache[0])
            return self._send_json(200 if info["ok"] else 503, info)
        if path in ("/models", "/v1/models"):
            return self._send_json(200, {"object": "list", "data": models_payload(client.cfg, self._live_models())})
        if path == "/":
            return self._send_json(200, {"name": "dot-gateway",
                                         "models": [m["id"] for m in models_payload(client.cfg, self._live_models())],
                                         "openai_compatible": True})
        if not self._auth_ok():
            return self._error(401, "unauthorized", "invalid or missing api key")
        if path in ("/aeon/models", "/v1/aeon/models"):
            try:
                return self._send_json(200, {"object": "list", "data": self.server.aeon.models()})
            except DotError as e:
                return self._error(e.status, e.code, e.message)
            except Exception as e:
                return self._error(500, "internal_error", str(e))
        if path in ("/aeon/rate-limits", "/v1/aeon/rate-limits", "/aeon/rate_limits", "/v1/aeon/rate_limits"):
            try:
                return self._send_json(200, self.server.aeon.rate_limits())
            except DotError as e:
                return self._error(e.status, e.code, e.message)
            except Exception as e:
                return self._error(500, "internal_error", str(e))
        if path in ("/messages", "/v1/messages"):
            try:
                limit = int(qs.get("limit", ["32"])[0])
                return self._send_json(200, client.messages(limit))
            except DotError as e:
                return self._error(e.status, e.code, e.message)
            except Exception as e:
                return self._error(500, "internal_error", str(e))
        return self._error(404, "not_found", "unknown path")

    def _webdot_final(self, out):
        final = out.get("final") or json.dumps(out, ensure_ascii=False)
        imgs = out.get("images") or []
        if imgs:
            final += "\n\n" + "\n".join("![生成图片](%s)" % p for p in imgs)
        return final

    def _dot_reply(self, model, task, images=None):
        client = self.server.client
        channel, cloud = split_channel_model(model)
        if cloud is None and channel in CLOUD_MODELS:
            channel, cloud = "dot-agent", channel  # 裸云模型名 -> 默认 agent 路由（dot 额度 + 工具）
        if channel in ("aeon", "aeon-agent"):
            out = self.server.aeon.run(task, tools=(channel == "aeon-agent"), model=cloud)
            return out.get("final") or json.dumps(out, ensure_ascii=False)
        if channel in ("webdot", "webdot-agent"):
            out = self.server.webdot.run(task, tools=(channel == "webdot-agent"),
                                         model=cloud, images=images)
            return self._webdot_final(out)
        if channel == "dot-agent":
            # 默认走后网页 dot 原生工具通道（dot 额度）；"agent_backend":"room" 可退回房间文本环
            if (client.cfg.get("agent_backend") or "webdot") == "webdot":
                out = self.server.webdot.run(task, tools=True, model=cloud, images=images)
                return self._webdot_final(out)
            out = client.agent_task(
                task,
                max_steps=int(client.cfg.get("max_steps", 0)),
                wait_seconds=int(client.cfg.get("agent_wait_seconds", 45)))
            return out.get("final") or json.dumps(out, ensure_ascii=False)
        sent = client.send(task)
        sent_at = sent.get("created_at") or time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
        log("chat model=%s task_len=%d sent_at=%s" % (model, len(task), sent_at))
        wait = int(client.cfg.get("default_wait_seconds", 90))
        replies = client.wait_replies(sent_at, task, wait, client.cfg.get("quiet_seconds", 4))
        return "\n".join(r["text"] for r in replies) or "（dot 未返回内容）"

    # ---------- Anthropic Messages（Claude Code 等客户端） ----------
    @staticmethod
    def _anthropic_task(system, messages):
        """Anthropic 请求 -> 单任务文本 + 图片输入；tool_use/tool_result 折成文本。"""
        images = []
        lines = []
        for m in (messages or [])[-24:]:
            if not isinstance(m, dict):
                continue
            role = m.get("role") or "user"
            content = m.get("content")
            parts = []
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    t = b.get("type")
                    if t == "text" and isinstance(b.get("text"), str):
                        parts.append(b["text"])
                    elif t == "image":
                        src = b.get("source") or {}
                        try:
                            if src.get("type") == "base64" and src.get("data"):
                                mt = src.get("media_type") or "image/png"
                                images.append(image_input_from_url("data:%s;base64,%s" % (mt, src["data"])))
                            elif src.get("type") == "url" and src.get("url"):
                                images.append(image_input_from_url(src["url"]))
                            else:
                                continue
                            parts.append("[已附带图片]")
                        except DotError:
                            parts.append("[图片无法读取，已忽略]")
                    elif t == "tool_use":
                        parts.append("【请求调用工具 %s】%s" % (
                            b.get("name") or "", json.dumps(b.get("input") or {}, ensure_ascii=False)))
                    elif t == "tool_result":
                        c = b.get("content")
                        if isinstance(c, list):
                            c = "".join(x.get("text", "") for x in c if isinstance(x, dict))
                        parts.append("【工具结果】" + str(c)[:8000])
            if parts:
                lines.append("【%s】%s" % ("用户" if role == "user" else "助手", "\n".join(parts)))
        sys_txt = ""
        if isinstance(system, str):
            sys_txt = system
        elif isinstance(system, list):
            sys_txt = "\n".join(b.get("text", "") for b in system if isinstance(b, dict))
        task = ("【系统指令】" + sys_txt + "\n\n" if sys_txt.strip() else "") + "\n\n".join(lines)
        return task.strip(), images[:4]

    def _error_anthropic(self, status, message, etype=None):
        mapping = {400: "invalid_request_error", 401: "authentication_error",
                   403: "permission_error", 404: "not_found_error",
                   429: "rate_limit_error", 503: "overloaded_error"}
        obj = {"type": "error", "error": {"type": etype or mapping.get(status, "api_error"),
                                          "message": message}}
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def auth_import(self, req):
        """用户粘贴网页 accessToken / Cookie，自动校验并拉取账号、房间、套餐、模型目录，写回配置。"""
        client = self.server.client
        raw = str(req.get("credential") or req.get("at") or req.get("access_token")
                  or req.get("cookie") or req.get("token") or "").strip()
        if not raw:
            return self._error(400, "bad_request", "credential required")
        if raw.lower().startswith("bearer "):
            raw = raw[7:].strip()
        info = {"ok": True}

        if raw.startswith("eyJ") and raw.count(".") == 2 and "\n" not in raw:
            tok = raw
            try:
                with open(client.cfg["token_file"], "w", encoding="utf-8") as f:
                    f.write(tok)
            except Exception as e:
                return self._error(500, "config_error", "写入 token_file 失败: %s" % e)
            client.token = tok
            info["credential"] = "access_token"
        else:
            try:
                if "\t" in raw or raw.startswith("# Netscape"):
                    with open(client.cfg["cookies"], "w", encoding="utf-8", newline="\n") as f:
                        f.write(raw.rstrip() + "\n")
                    info["cookies"] = raw.count("\n")
                else:
                    info["cookies"] = write_cookie_header(client.cfg["cookies"], raw)
            except DotError as e:
                return self._error(e.status, e.code, e.message)
            except Exception as e:
                return self._error(500, "config_error", "写入 cookies 失败: %s" % e)
            client.reload_cookies()
            st, _, body = client.http(
                "GET", client.api + "/api/auth/session",
                headers={"Accept": "application/json", "Referer": client.api + "/"}, cookies=True)
            tok = ""
            if st == 200:
                try:
                    tok = (json.loads(body) or {}).get("accessToken") or ""
                except Exception:
                    pass
            if not tok:
                return self._error(401, "auth_failed",
                                   "该 Cookie 无法兑换 accessToken HTTP %s: %s" % (st, str(body)[:160]))
            try:
                with open(client.cfg["token_file"], "w", encoding="utf-8") as f:
                    f.write(tok)
            except Exception:
                pass
            client.token = tok
            info["credential"] = "cookie"

        claims = jwt_claims(tok)
        if not claims.get("exp"):
            return self._error(400, "bad_credential", "凭证不是有效的 JWT accessToken")
        auth_claim = claims.get("https://api.openai.com/auth") or {}
        user_id = auth_claim.get("user_id") or claims.get("sub") or ""
        ws_ids = auth_claim.get("verified_ws_ids") or []
        account_id = ws_ids[0] if ws_ids else ""

        h = client._headers(tok, {"Accept": "application/json"})
        st, _, body = client.http("GET", client.api + "/backend-api/me", headers=h, timeout=25)
        if st != 200:
            return self._error(401, "bad_credential",
                               "凭证校验失败 /backend-api/me HTTP %s: %s" % (st, str(body)[:160]))
        try:
            me = json.loads(body) or {}
        except Exception:
            me = {}

        plan, features = "", 0
        st, _, body = client.http(
            "GET", client.api + "/backend-api/accounts/check/v4-2023-04-27", headers=h, timeout=25)
        if st == 200:
            try:
                ac = json.loads(body) or {}
                accs = ac.get("accounts") or {}
                order = ac.get("account_ordering") or []
                aid = account_id or (order[0] if order else "")
                entry = accs.get(aid) or accs.get("default") or {}
                account_id = account_id or aid
                ent = entry.get("entitlement") or {}
                plan = ent.get("subscription_plan") or ""
                features = len(entry.get("features") or [])
            except Exception:
                pass
        if not account_id:
            return self._error(400, "bad_credential", "未能从凭证确定账号 ID")

        room = client.cfg.get("room") or ""
        st, _, body = client.http(
            "GET", client.api + "/backend-api/messaging/rooms?limit=10", headers=h, timeout=25)
        if st == 200:
            try:
                items = (json.loads(body) or {}).get("items") or []
                if items:
                    room = items[0].get("id") or room
            except Exception:
                pass

        device_id = client.cfg.get("device_id") or str(uuid.uuid4())

        client.cfg["account_id"] = account_id
        client.cfg["device_id"] = device_id
        client.cfg["room"] = room
        client.acct = account_id
        client.did = device_id
        client.room = room
        client.route = None
        client.route_ts = 0
        client.sentinel = None
        client.sentinel_ts = 0
        try:
            with open(self.server.cfg_path, "w", encoding="utf-8") as f:
                json.dump(client.cfg, f, ensure_ascii=False, indent=2)
        except Exception as e:
            return self._error(500, "config_error", "写入配置失败: %s" % e)

        models, aeon_error, aeon_plan = [], "", ""
        try:
            models = [m.get("id") for m in self.server.aeon.models() if m.get("id")]
            if models:
                self.server.model_cache = (models, time.time())
        except Exception as e:
            aeon_error = str(e)[:200]
        try:
            rl = self.server.aeon.rate_limits()
            r0 = rl.get("rateLimits") or ((rl.get("rate_limits") or {}).get("rateLimits")) or {}
            aeon_plan = (r0.get("planType") or "").replace("PLAN_TYPE_", "").lower()
        except Exception:
            pass

        return self._send_json(200, {
            "ok": True,
            "credential": info.get("credential"),
            "cookies": info.get("cookies", 0),
            "email": me.get("email") or "",
            "name": me.get("name") or "",
            "user_id": me.get("id") or user_id,
            "account_id": account_id,
            "device_id": device_id,
            "room": room,
            "plan": plan,
            "features": features,
            "token_exp": claims.get("exp") or 0,
            "models": models,
            "aeon_plan": aeon_plan,
            "aeon_error": aeon_error,
        })

    def count_tokens_api(self, req):
        task, _ = self._anthropic_task(req.get("system"), req.get("messages"))
        return self._send_json(200, {"input_tokens": max(1, len(task) // 3)})

    def messages_api(self, req):
        client = self.server.client
        requested = req.get("model") or "claude"
        task, images = self._anthropic_task(req.get("system"), req.get("messages"))
        if not task:
            return self._error_anthropic(400, "messages required")
        ch, cloud = split_channel_model(requested)
        if cloud is not None or ch in ("dot", "dot-agent", "aeon", "aeon-agent", "webdot", "webdot-agent"):
            route = requested
        elif ch in CLOUD_MODELS:
            route = "dot-agent:" + ch
        else:
            route = client.cfg.get("messages_backend") or "dot-agent"
        stream = bool(req.get("stream"))
        mid = "msg_" + uuid.uuid4().hex[:24]
        in_tokens = max(1, len(task) // 3)

        def frame(etype, obj):
            self.wfile.write(("event: %s\ndata: %s\n\n"
                              % (etype, json.dumps(dict(obj, type=etype), ensure_ascii=False))).encode("utf-8"))
            self.wfile.flush()

        if stream:
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.flush()
            except Exception:
                return
            message = {"id": mid, "type": "message", "role": "assistant", "model": requested,
                       "content": [], "stop_reason": None, "stop_sequence": None,
                       "usage": {"input_tokens": in_tokens, "output_tokens": 0}}
            try:
                frame("message_start", {"message": message})
                frame("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
        try:
            text = self._dot_reply(route, task, images)
        except DotError as e:
            if not stream:
                return self._error_anthropic(e.status, e.message)
            try:
                frame("error", {"error": {"type": "api_error", "message": e.message}})
            except Exception:
                pass
            self.close_connection = True
            return
        except Exception as e:
            if not stream:
                return self._error_anthropic(500, str(e))
            try:
                frame("error", {"error": {"type": "api_error", "message": str(e)[:500]}})
            except Exception:
                pass
            self.close_connection = True
            return
        out_tokens = max(1, len(text) // 3)
        if not stream:
            return self._send_json(200, {
                "id": mid, "type": "message", "role": "assistant", "model": requested,
                "content": [{"type": "text", "text": text}],
                "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": in_tokens, "output_tokens": out_tokens}})
        try:
            for i in range(0, len(text), 200):
                frame("content_block_delta", {"index": 0, "delta": {
                    "type": "text_delta", "text": text[i:i + 200]}})
            frame("content_block_stop", {"index": 0})
            frame("message_delta", {"delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                    "usage": {"output_tokens": out_tokens}})
            frame("message_stop", {})
            self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def chat_completions(self, req):
        model = req.get("model") or "dot"
        messages = req.get("messages") or []
        task = decorate_task(extract_prompt(messages), messages)
        if not task:
            return self._error(400, "bad_request", "messages required")
        images = extract_images(messages)
        docs = extract_documents(messages)
        if docs:
            task = format_documents(docs) + "\n\n" + task
        stream = bool(req.get("stream"))
        cid = "chatcmpl-" + uuid.uuid4().hex
        created = int(time.time())

        if stream:
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
            except Exception:
                return

            def emit(delta, finish=None):
                obj = {"id": cid, "object": "chat.completion.chunk", "created": created,
                       "model": model,
                       "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.flush()

            try:
                emit({"role": "assistant", "content": ""})
                text = self._dot_reply(model, task, images)
                for i in range(0, len(text), 30):
                    emit({"content": text[i:i + 30]})
                emit({}, "stop")
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                self.close_connection = True
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as e:
                try:
                    emit({"content": "\n[网关错误] " + str(e)})
                    emit({}, "stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    self.close_connection = True
                except Exception:
                    pass
            return

        try:
            text = self._dot_reply(model, task, images)
        except DotError as e:
            return self._error(e.status, e.code, e.message)
        except Exception as e:
            return self._error(500, "internal_error", str(e))
        return self._send_json(200, {
            "id": cid,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        })

    def responses_api(self, req):
        client = self.server.client
        model = req.get("model") or "dot"
        stream = bool(req.get("stream"))
        rid = "resp_" + uuid.uuid4().hex
        created = int(time.time())
        base = {"object": "response", "id": rid, "model": model, "status": "in_progress",
                "created_at": created, "previous_response_id": req.get("previous_response_id"),
                "error": None, "output": [], "usage": None}
        write_lock = threading.Lock()
        seq = [0]
        stop_keepalive = threading.Event()

        def raw_write(chunk):
            with write_lock:
                self.wfile.write(chunk)
                self.wfile.flush()

        def emit(etype, data):
            body = {"type": etype, "sequence_number": seq[0]}
            body.update(data)
            seq[0] += 1
            raw_write(("event: " + etype + "\ndata: "
                       + json.dumps(body, ensure_ascii=False) + "\n\n").encode("utf-8"))

        if stream:
            # Codex-rs aborts a silent stream in ~10s; open headers before the
            # slow dot round-trip and keep the connection alive with comments.
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.flush()
            except Exception:
                return
            emit("response.created", {"response": base})
            emit("response.in_progress", {"response": base})

            def keepalive():
                while not stop_keepalive.wait(5):
                    try:
                        raw_write(b": keepalive\n\n")
                    except Exception:
                        return
            threading.Thread(target=keepalive, daemon=True).start()

        try:
            out = client.responses_turn(req)
        except DotError as e:
            stop_keepalive.set()
            if not stream:
                return self._error(e.status, e.code, e.message)
            try:
                emit("response.failed", {"response": dict(
                    base, status="failed",
                    error={"code": "bridge_" + str(e.status), "message": e.message})})
                raw_write(b"data: [DONE]\n\n")
            except Exception:
                pass
            self.close_connection = True
            return
        except Exception as e:
            stop_keepalive.set()
            if not stream:
                return self._error(502, "upstream_error", str(e))
            try:
                emit("response.failed", {"response": dict(
                    base, status="failed",
                    error={"code": "bridge_502", "message": str(e)[:500]})})
                raw_write(b"data: [DONE]\n\n")
            except Exception:
                pass
            self.close_connection = True
            return
        if out.get("type") == "function_call":
            name = out.get("name") or ""
            args = out.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {"_raw": args}
            if not isinstance(args, dict):
                args = {"_raw": str(args)}
            item = {"type": "function_call", "id": "fc_" + uuid.uuid4().hex,
                    "call_id": "call_" + uuid.uuid4().hex, "name": name,
                    "arguments": json.dumps(args, ensure_ascii=False), "status": "completed"}
            if out.get("namespace"):
                item["namespace"] = out["namespace"]
        else:
            text = str(out.get("text") or "")
            item = {"type": "message", "id": "msg_" + uuid.uuid4().hex, "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text, "annotations": []}]}
        response = dict(base, status="completed", output=[item])
        if not stream:
            return self._send_json(200, response)
        stop_keepalive.set()
        try:
            if item["type"] == "function_call":
                emit("response.output_item.added",
                     {"output_index": 0, "item": dict(item, status="in_progress")})
                emit("response.output_item.done", {"output_index": 0, "item": item})
            else:
                emit("response.output_item.added", {
                    "output_index": 0,
                    "item": dict(item, status="in_progress", content=[])})
                part = {"type": "output_text", "text": "", "annotations": []}
                emit("response.content_part.added", {
                    "output_index": 0, "item_id": item["id"], "content_index": 0, "part": part})
                text = item["content"][0]["text"]
                for i in range(0, len(text), 200):
                    emit("response.output_text.delta", {
                        "output_index": 0, "item_id": item["id"], "content_index": 0,
                        "delta": text[i:i + 200]})
                emit("response.output_text.done", {
                    "output_index": 0, "item_id": item["id"], "content_index": 0, "text": text})
                emit("response.content_part.done", {
                    "output_index": 0, "item_id": item["id"], "content_index": 0,
                    "part": item["content"][0]})
                emit("response.output_item.done", {"output_index": 0, "item": item})
            emit("response.completed", {"response": response})
            raw_write(b"data: [DONE]\n\n")
            self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            stop_keepalive.set()

    def do_POST(self):
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        allowed = ("/send", "/task", "/agent", "/aeon", "/webdot", "/chat/completions", "/responses",
                   "/messages", "/messages/count_tokens", "/auth/import",
                   "/local/read", "/local/write", "/local/list",
                   "/local/sysinfo", "/local/open",
                   "/v1/send", "/v1/task", "/v1/agent", "/v1/aeon", "/v1/webdot",
                   "/v1/chat/completions", "/v1/responses",
                   "/v1/messages", "/v1/messages/count_tokens", "/v1/auth/import",
                   "/v1/local/read", "/v1/local/write", "/v1/local/list",
                   "/v1/local/sysinfo", "/v1/local/open")
        if path not in allowed:
            return self._error(404, "not_found", "unknown path")
        if not self._auth_ok():
            if path in ("/messages", "/messages/count_tokens",
                        "/v1/messages", "/v1/messages/count_tokens"):
                return self._error_anthropic(401, "invalid or missing api key")
            return self._error(401, "unauthorized", "invalid or missing api key")
        n = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            return self._error(400, "bad_json", "request body must be JSON")
        client = self.server.client
        try:
            if path in ("/auth/import", "/v1/auth/import"):
                return self.auth_import(req)
            if path in ("/responses", "/v1/responses"):
                return self.responses_api(req)
            if path in ("/messages/count_tokens", "/v1/messages/count_tokens"):
                return self.count_tokens_api(req)
            if path in ("/messages", "/v1/messages"):
                return self.messages_api(req)
            if path in ("/chat/completions", "/v1/chat/completions"):
                return self.chat_completions(req)
            if path in ("/agent", "/v1/agent"):
                task = (req.get("task") or "").strip()
                if not task:
                    return self._error(400, "bad_request", "task required")
                if (client.cfg.get("agent_backend") or "webdot") == "webdot":
                    images = [image_input_from_url(u) for u in (req.get("images") or [])
                              if isinstance(u, str) and u.strip()][:4]
                    docs = [document_from_path(p) for p in (req.get("files") or [])
                            if isinstance(p, str) and p.strip()][:6]
                    if docs:
                        task = format_documents(docs) + "\n\n" + task
                    out = self.server.webdot.run(
                        task, tools=True,
                        max_steps=req.get("max_steps"),
                        timeout=req.get("timeout"),
                        images=images)
                    return self._send_json(200 if out.get("completed") else 502, out)
                out = client.agent_task(
                    task,
                    max_steps=int(req.get("max_steps") if req.get("max_steps") is not None
                                  else client.cfg.get("max_steps", 0)),
                    wait_seconds=int(req.get("wait_seconds") or client.cfg.get("agent_wait_seconds", 45)))
                return self._send_json(200, out)
            if path in ("/aeon", "/v1/aeon"):
                task = (req.get("task") or "").strip()
                if not task:
                    return self._error(400, "bad_request", "task required")
                out = self.server.aeon.run(
                    task,
                    tools=bool(req.get("tools", True)),
                    model=req.get("model") or None,
                    effort=req.get("effort") or None,
                    max_steps=req.get("max_steps"),
                    timeout=req.get("timeout"),
                    instructions=req.get("instructions") or "")
                return self._send_json(200 if out.get("completed") else 502, out)
            if path in ("/webdot", "/v1/webdot"):
                task = (req.get("task") or "").strip()
                if not task:
                    return self._error(400, "bad_request", "task required")
                images = [image_input_from_url(u) for u in (req.get("images") or [])
                          if isinstance(u, str) and u.strip()][:4]
                docs = [document_from_path(p) for p in (req.get("files") or [])
                        if isinstance(p, str) and p.strip()][:6]
                if docs:
                    task = format_documents(docs) + "\n\n" + task
                out = self.server.webdot.run(
                    task,
                    tools=bool(req.get("tools", True)),
                    model=req.get("model") or None,
                    effort=req.get("effort") or None,
                    max_steps=req.get("max_steps"),
                    timeout=req.get("timeout"),
                    instructions=req.get("instructions") or "",
                    images=images)
                return self._send_json(200 if out.get("completed") else 502, out)
            if path in ("/local/read", "/v1/local/read"):
                out = client.local.read(req.get("path", ""))
                return self._send_json(200, {"ok": True, **out})
            if path in ("/local/write", "/v1/local/write"):
                out = client.local.write(req.get("path", ""), req.get("content", ""))
                return self._send_json(200, {"ok": True, **out})
            if path in ("/local/list", "/v1/local/list"):
                out = client.local.listdir(req.get("path", ""))
                return self._send_json(200, {"ok": True, **out})
            if path in ("/local/sysinfo", "/v1/local/sysinfo"):
                out = client.local.sys_info()
                return self._send_json(200, {"ok": True, **out})
            if path in ("/local/open", "/v1/local/open"):
                out = client.local.open_app(req.get("app", ""), req.get("args", ""))
                return self._send_json(200, {"ok": True, **out})

            text = (req.get("text") or "").strip()
            if not text:
                return self._error(400, "bad_request", "text required")
            sent = client.send(text)
            sent_at = sent.get("created_at") or time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
            if path in ("/send", "/v1/send"):
                return self._send_json(200, {"ok": True, "sent_at": sent_at,
                                             "message_id": sent.get("id", "")})
            wait = int(req.get("wait_seconds") or client.cfg.get("default_wait_seconds", 90))
            replies = client.wait_replies(sent_at, text, wait, client.cfg.get("quiet_seconds", 4))
            return self._send_json(200, {"ok": True, "sent_at": sent_at,
                                         "replies": replies, "reply_count": len(replies)})
        except DotError as e:
            return self._error(e.status, e.code, e.message)
        except Exception as e:
            return self._error(500, "internal_error", str(e))


def main():
    ap = argparse.ArgumentParser(description="dot Agent Gateway")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--port", type=int, help="override listen port")
    ap.add_argument("--bind", help="override listen host")
    args = ap.parse_args()
    cfg = load_config(args.config)
    listen = cfg.get("listen", "127.0.0.1:8765")
    host, port = listen.rsplit(":", 1)
    port = int(port)
    if args.port:
        port = args.port
    if args.bind:
        host = args.bind
    client = DotClient(cfg)
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    srv.cfg = cfg
    srv.cfg_path = args.config
    srv.client = client
    srv.aeon = AeonClient(client)
    srv.webdot = WebDotClient(client)
    log("dot Agent Gateway 已启动: http://%s:%d" % (host, port))
    log("room=%s proxy=%s auth=%s" % (
        client.room, cfg.get("proxy", ""), "api_key" if cfg.get("api_key") else "none(local only)"))
    try:
        tok = client.get_token()
        exp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(jwt_exp(tok)))
        log("令牌就绪 exp=%s" % exp)
        client.get_route()
        client.get_sentinel()
        log("thread-route / sentinel 就绪")
    except Exception as e:
        log("启动预热警告:", e)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("停止")


if __name__ == "__main__":
    main()
