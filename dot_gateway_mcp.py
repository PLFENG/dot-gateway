#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dot Agent Gateway 的 MCP stdio 适配器
让支持 MCP 的 AI Agent（Trae / Claude Desktop / Cursor 等）直接调用网页 dot。

工具：
  dot_health   检查网关与令牌状态
  dot_send     只发送消息
  dot_ask      发送并等待 dot 回复
  dot_messages 拉取房间最近消息

依赖同目录 gateway_config.json 与已启动的 dot_agent_gateway.py。
"""
import json
import os
import sys
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from urllib.parse import urlparse

BASE = os.path.dirname(os.path.abspath(__file__))


def load_cfg():
    with open(os.path.join(BASE, "gateway_config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    listen = cfg.get("listen", "127.0.0.1:8765")
    host, port = listen.rsplit(":", 1)
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return cfg, "http://%s:%s" % (host, port)


CFG, GW = load_cfg()
API_KEY = CFG.get("api_key", "")
OPENER = build_opener(ProxyHandler({}))  # 访问本地网关，不走代理


def call_gateway(method, path, payload=None, timeout=40):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if API_KEY:
        headers["Authorization"] = "Bearer " + API_KEY
    req = Request(GW + path, data=data, method=method, headers=headers)
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return json.loads(body)
        except Exception:
            return {"ok": False, "error": {"code": "http_%s" % e.code, "message": body[:200]}}
    except Exception as e:
        return {"ok": False, "error": {"code": "gateway_unreachable", "message": str(e)}}


TOOLS = [
    {
        "name": "dot_health",
        "description": "检查网页 dot 网关、令牌和房间状态。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "dot_send",
        "description": "向网页 dot 房间发送一条消息，不等待回复。",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "要发送的消息文本"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dot_ask",
        "description": "向网页 dot 发送任务并等待其回复，返回回复文本列表。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "任务内容"},
                "wait_seconds": {"type": "integer", "minimum": 5, "maximum": 300,
                                 "description": "最长等待秒数，默认 90"},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dot_messages",
        "description": "拉取 dot 房间最近的消息列表。",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 100}},
            "additionalProperties": False,
        },
    },
    {
        "name": "agent_task",
        "description": "让网页 dot 当云端大脑：dot 下发文件读写工具调用，本机执行并回传，直到完成任务。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "要完成的任务"},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": 10},
                "wait_seconds": {"type": "integer", "minimum": 10, "maximum": 120},
            },
            "required": ["task"],
            "additionalProperties": False,
        },
    },
    {
        "name": "local_read",
        "description": "读取本机文件（受 allow_roots 白名单限制）。",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "绝对路径"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "local_write",
        "description": "写入本机文件（受 allow_roots 白名单限制，自动创建父目录）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "绝对路径"},
                "content": {"type": "string", "description": "写入内容"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "local_list",
        "description": "列出本机目录内容（受 allow_roots 白名单限制）。",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "绝对路径"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
]


def tool_result(payload):
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": text}],
            "isError": not bool(payload.get("ok", True))}


def handle(msg):
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": params.get("protocolVersion") or "2024-11-05",
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "dot-agent-gateway", "version": "1.0.0"},
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            if name == "dot_health":
                out = call_gateway("GET", "/health")
            elif name == "dot_send":
                out = call_gateway("POST", "/v1/send", {"text": args.get("text", "")})
            elif name == "dot_ask":
                wait = int(args.get("wait_seconds") or CFG.get("default_wait_seconds", 90))
                out = call_gateway("POST", "/v1/task",
                                   {"text": args.get("text", ""), "wait_seconds": wait},
                                   timeout=wait + 40)
            elif name == "dot_messages":
                out = call_gateway("GET", "/v1/messages?limit=%d" % int(args.get("limit") or 32))
            elif name == "agent_task":
                ms = int(args.get("max_steps") or CFG.get("max_steps", 6))
                ws = int(args.get("wait_seconds") or CFG.get("agent_wait_seconds", 45))
                out = call_gateway("POST", "/v1/agent",
                                   {"task": args.get("task", ""),
                                    "max_steps": ms, "wait_seconds": ws},
                                   timeout=ms * ws + 60)
            elif name == "local_read":
                out = call_gateway("POST", "/v1/local/read", {"path": args.get("path", "")})
            elif name == "local_write":
                out = call_gateway("POST", "/v1/local/write",
                                   {"path": args.get("path", ""), "content": args.get("content", "")})
            elif name == "local_list":
                out = call_gateway("POST", "/v1/local/list", {"path": args.get("path", "")})
            else:
                out = {"ok": False, "error": {"code": "unknown_tool", "message": name}}
            return {"jsonrpc": "2.0", "id": mid, "result": tool_result(out)}
        except Exception as e:
            return {"jsonrpc": "2.0", "id": mid, "result": tool_result(
                {"ok": False, "error": {"code": "tool_failed", "message": str(e)}})}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": "method not found: %s" % method}}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if "id" not in msg:  # notification
            continue
        resp = handle(msg)
        if resp is None:
            continue
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
