#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bupt_gateway.py — 「人人有算力」Cookie 网关（OpenAI 兼容适配层）
================================================================
背景：该平台不发 API Key，额度绑在登录态（NextAuth Cookie）上。
     本脚本在本地起一个 OpenAI 兼容服务，把你的 Cookie 带上转发，
     让 fm.py / 任何 OpenAI 客户端都能把它当成一条普通通道。

      客户端  ──OpenAI 格式──▶  127.0.0.1:18800  ──Cookie──▶  myai.bupt.edu.cn/api/...

用法：
  1) 填配置：~/.freemind/bupt_gateway.json
     （cookie / chat_path / models_path 必须真实，其余可留默认）
  2) 启动：python bupt_gateway.py
  3) 让 fm.py 用它：
       keys.json 里  "FM_BUPT_BASE": "http://127.0.0.1:18800/v1"
                     "FM_BUPT_KEY":  "cookie"        # 占位，网关不校验
  4) 自检：curl http://127.0.0.1:18800/v1/models
  5) 出问题看日志：bupt_gateway.log（记录了原始请求/响应，便于一次改对）

兼容策略：
  * 上游返回已经是 OpenAI 格式 → 原样转发，只改 model 名
  * 上游返回自有格式        → 自动抽取正文，包成 OpenAI 格式
  * stream=true            → SSE 直通，不缓冲
纯标准库，零依赖。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(ROOT, "bupt_gateway.json")
LOG_PATH = os.path.join(ROOT, "bupt_gateway.log")
PORT = 18800

DEFAULT_CONF = {
    "_说明": "cookie 从浏览器 F12 → Network → 任一 /api 请求 → Request Headers → cookie 整行复制",
    "_注意": "只含 Cookie 文本，不要带 'cookie:' 前缀；session 过期后要重新粘",
    "host": "https://myai.bupt.edu.cn",
    "origin": "https://myai.bupt.edu.cn",
    "referer": "https://myai.bupt.edu.cn/",
    "cookie": "",
    "models_path": "/api/models",
    "chat_path": "/api/chat",
    "extra_headers": {},
    "body_template": None,
    "timeout": 180,
}


def load_conf() -> dict:
    if not os.path.exists(CONF_PATH):
        with open(CONF_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONF, f, ensure_ascii=False, indent=2)
        print(f"[init] 已生成配置模板：{CONF_PATH}\n       填好 cookie 再启动。")
        sys.exit(1)
    with open(CONF_PATH, "r", encoding="utf-8") as f:
        conf = {**DEFAULT_CONF, **json.load(f)}
    if not conf.get("cookie"):
        print(f"[err] 配置里 cookie 为空：{CONF_PATH}")
        sys.exit(1)
    return conf


CONF = load_conf()


def log(ev: dict) -> None:
    ev["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False)[:8000] + "\n")
    except Exception:
        pass


def headers_for(conf: dict) -> dict:
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Cookie": conf["cookie"],
        "Origin": conf.get("origin", ""),
        "Referer": conf.get("referer", ""),
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    h.update(conf.get("extra_headers") or {})
    return {k: v for k, v in h.items() if v}


def upstream(path: str, payload: dict | None = None) -> tuple[int, bytes, str]:
    url = CONF["host"].rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers_for(CONF),
                                 method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=CONF["timeout"]) as r:
            return r.status, r.read(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:4000], e.headers.get("Content-Type", "")
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}".encode(), "text/plain"


def norm_models(raw: bytes) -> dict:
    """把各种形状的模型列表归一成 OpenAI /v1/models。"""
    try:
        j = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return {"object": "list", "data": [],
                "x_error": "上游不是 JSON，看 bupt_gateway.log"}
    items = j.get("data") if isinstance(j, dict) else j
    if isinstance(items, dict):
        items = items.get("list") or items.get("models") or []
    out = []
    for it in items or []:
        if isinstance(it, str):
            out.append({"id": it, "object": "model", "owned_by": "bupt"})
        elif isinstance(it, dict):
            mid = it.get("id") or it.get("model") or it.get("name") or it.get("key")
            if mid:
                out.append({"id": str(mid), "object": "model", "owned_by": "bupt",
                            "raw": it})
    return {"object": "list", "data": out}


def extract_text(j) -> str:
    """从未知格式里硬抠正文。"""
    if isinstance(j, str):
        return j
    if not isinstance(j, dict):
        return ""
    for key in ("content", "text", "answer", "output", "result", "reply"):
        v = j.get(key)
        if isinstance(v, str) and v.strip():
            return v
    for key in ("message", "data", "choices", "response"):
        v = j.get(key)
        if isinstance(v, (dict, list)):
            t = extract_text(v[0] if isinstance(v, list) and v else v)
            if t:
                return t
    return ""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):   # 静音默认日志
        pass

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return {}

    # ---------------------------------------------------------------- 路由
    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/v1/models", "/models"):
            code, raw, _ = upstream(CONF["models_path"])
            log({"event": "models", "status": code, "raw": raw.decode("utf-8", "replace")[:2000]})
            if code != 200:
                return self._json(502, {"error": {"message": f"上游 {code}",
                                                  "type": "upstream_error",
                                                  "upstream": raw.decode("utf-8", "replace")[:500],
                                                  "hint": "cookie 过期或 models_path 不对"}})
            return self._json(200, norm_models(raw))
        if p in ("/health", "/"):
            return self._json(200, {"ok": True, "conf": CONF_PATH,
                                    "chat_path": CONF["chat_path"],
                                    "models_path": CONF["models_path"]})
        return self._json(404, {"error": {"message": f"no route {p}"}})

    def do_POST(self):
        p = self.path.split("?")[0]
        if p not in ("/v1/chat/completions", "/chat/completions"):
            return self._json(404, {"error": {"message": f"no route {p}"}})

        body = self._read_body()
        messages = body.get("messages") or []
        model = body.get("model") or "default"
        stream = bool(body.get("stream"))

        # 上游载荷：默认直传 OpenAI 形状，平台若不认就在 body_template 里改
        payload = body
        if CONF.get("body_template"):
            payload = dict(CONF["body_template"])
            payload["messages"] = messages
            payload.setdefault("model", model)
        payload["stream"] = False        # 上游统一要非流式，本地再分包，兼容性最好

        code, raw, ctype = upstream(CONF["chat_path"], payload)
        text = raw.decode("utf-8", "replace")
        log({"event": "chat", "status": code, "model": model,
             "req": payload, "resp": text[:4000]})

        if code != 200:
            return self._json(502, {"error": {
                "message": f"上游 {code}", "type": "upstream_error",
                "upstream": text[:500],
                "hint": "看 bupt_gateway.log 的 resp 字段；cookie 过期 / chat_path 不对 / 缺必填字段"}})

        # 上游已是 OpenAI 格式 → 原样返回
        try:
            j = json.loads(text)
        except Exception:
            j = None
        if isinstance(j, dict) and j.get("choices"):
            j.setdefault("model", model)
            if stream:
                return self._sse(j.get("choices", [{}])[0], model)
            return self._json(200, j)

        # 否则抽取正文包成 OpenAI 格式
        content = extract_text(j) if j is not None else text
        usage = (j or {}).get("usage") if isinstance(j, dict) else None
        out = {
            "id": f"bupt-{int(time.time()*1000)}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content}}],
            "usage": usage or {},
        }
        if stream:
            return self._sse(out["choices"][0], model)
        return self._json(200, out)

    def _sse(self, choice: dict, model: str) -> None:
        """把完整结果拆成 SSE 分片吐给客户端。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        content = (choice.get("message") or {}).get("content") or ""
        base = {"id": "bupt-sse", "object": "chat.completion.chunk",
                "created": int(time.time()), "model": model}
        for piece in (content[i:i + 40] for i in range(0, len(content), 40)) or [""]:
            chunk = {**base, "choices": [{"index": 0, "delta": {"content": piece},
                                          "finish_reason": None}]}
            self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
            self.wfile.flush()
        done = {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        self.wfile.write(f"data: {json.dumps(done, ensure_ascii=False)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def main() -> int:
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"[ok] 网关已启动 http://127.0.0.1:{PORT}/v1")
    print(f"     配置 {CONF_PATH}   日志 {LOG_PATH}")
    print(f"     自检 curl http://127.0.0.1:{PORT}/v1/models")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[exit] 已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
