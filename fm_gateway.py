#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fm_gateway.py — 常驻 OpenAI 兼容网关，给 WorkBuddy / 任意客户端用

作用：把 fm.py 的十几条免费通道 + 校内「人人有算力」额度，统一成一个
      127.0.0.1:4000/v1 的端点。客户端只看到一个地址，背后自动选通道、自动降级。

路由规则（model 字段）：
    fm-auto                      → 按 CHAIN_ORDER 自动降级（默认）
    bupt:deepseek-v4-flash       → 校内网关指定模型
    bupt:qwen3.8-27b
    bupt:deepseek-v4.1-flash     → 带推理链，长文会把预算烧光，仅短对话
    glm-4-flash / qwen-flash …   → 旧名字自动映射到对应通道（兼容老配置）

启动：
    python fm_gateway.py
    python fm_gateway.py --port 4000

自检：
    curl http://127.0.0.1:4000/health
    curl http://127.0.0.1:4000/v1/models
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fm  # noqa: E402  复用通道表 / 密钥加载 / 模型列表

DEFAULT_PORT = int(os.environ.get("FM_GATEWAY_PORT", "4000"))
HOST = "127.0.0.1"
DEFAULT_TIMEOUT = int(os.environ.get("FM_GATEWAY_TIMEOUT", "600"))
LOG_PATH = os.path.join(HERE, "gateway.log.jsonl")

AUTO_IDS = {"", "auto", "fm-auto", "free", "fm", "default"}

# 无冒号写法 / 旧配置的固定别名（WorkBuddy 的 models.json 里可能残留这些 id）
ALIASES = {
    "bupt-qwen": ("bupt", "qwen3.8-27b"),
    "bupt-dsv4": ("bupt", "deepseek-v4-flash"),
    "bupt-dsv41": ("bupt", "deepseek-v4.1-flash"),
    "glm-4-flash": ("zhipu", "glm-4-flash"),
    "qwen-flash": ("modelscope", "Qwen/Qwen3.8-Flash-Next"),
    "zhipu-glm53": ("zhipu", "glm-5.3-flash"),
    "bupt-glm53": ("bupt", "glm-5.3-flash-test"),
}

# 别名降级链：首选通道的模型挂了就自动换下一个，客户端不用改 id
ALIAS_CHAINS = {
    # 2026-12-19 实测：校内 deepseek-v4-flash 上游 500（rrgw upstream connection error），
    # 智谱 glm-5.3-flash 429 余额不足 → 旧选择「校内 · DeepSeek-V4-Flash」必须能自愈。
    # 直接把 bupt-dsv4 落到校内仍在线的模型：qwen3.8-27b → deepseek-v4.1-flash。
    "bupt-dsv4": [("bupt", "qwen3.8-27b"), ("bupt", "deepseek-v4.1-flash")],
    # 同名完整 id 也兜住（UI 里直接点 "bupt:deepseek-v4-flash" 的情况）
    "bupt:deepseek-v4-flash": [("bupt", "qwen3.8-27b"), ("bupt", "deepseek-v4.1-flash")],
    # 2026-12-19 实测：智谱 glm-5.3-flash 429「余额不足或无可用资源包」，models.json 里的
    # 「主力 · GLM-5.3-Flash」会直接 502。先试 5.3（充值后自动恢复），不行落 glm-4-flash（可用）→ 校内 qwen。
    "zhipu-glm53": [("zhipu", "glm-5.3-flash"), ("zhipu", "glm-4-flash"), ("bupt", "qwen3.8-27b")],
    "zhipu:glm-5.3-flash": [("zhipu", "glm-5.3-flash"), ("zhipu", "glm-4-flash"), ("bupt", "qwen3.8-27b")],
}


# ---------------------------------------------------------------- 上游描述
def endpoint_of(name: str, keys: dict):
    """返回 (url, headers, key)。base 统一走 fm.base_of()，与 CLI / doctor 同源。"""
    p = fm.PROVIDERS[name]
    base = fm.base_of(name, keys)
    url = base.rstrip("/") + (p.get("chat_path") or "/chat/completions")
    headers = {"Content-Type": "application/json", "User-Agent": "fm-gateway/1.0"}
    headers.update(p.get("headers", {}))
    key = fm.provider_key(name, keys) or ""
    return url, headers, key


# 实测淘汰：上下文实际只到约 5.9 万 token，超出后静默截断并编造答案（实测 10.8 万输入时给出错误常数）
HIDDEN_MODELS = {"bupt:deepseek-v4.1-flash"}


def model_catalog(keys: dict):
    """暴露给客户端的模型全量清单。"""
    out = [{"id": "fm-auto", "object": "model", "owned_by": "fm",
            "description": "自动降级链，按 CHAIN_ORDER 依次尝试"}]
    for name in fm.CHAIN_ORDER:
        if not fm.provider_key(name, keys):
            continue
        for m in fm.models_of(name, keys):
            mid = f"{name}:{m}"
            if mid in HIDDEN_MODELS:
                continue
            out.append({"id": mid, "object": "model", "owned_by": name})
    return out


def route(model_id: str, keys: dict):
    """model 字段 → [(provider, model), ...] 尝试顺序。"""
    mid = (model_id or "").strip()
    # 客户端会给自定义模型加前缀（custom-local:xxx），剥掉再路由
    if mid.startswith("custom-local:"):
        mid = mid[len("custom-local:"):]
    if mid.endswith(":latest"):
        mid = mid[: -len(":latest")]
    if mid in AUTO_IDS:
        return fm.resolve_chain(None, None, keys)
    if mid in ALIAS_CHAINS:
        return [(p, m) for p, m in ALIAS_CHAINS[mid] if fm.provider_key(p, keys)]
    if mid in ALIASES:
        p, m = ALIASES[mid]
        return [(p, m)] if fm.provider_key(p, keys) else []
    if ":" in mid:
        pre, rest = mid.split(":", 1)
        if pre in fm.PROVIDERS and rest:
            if not fm.provider_key(pre, keys):
                return []
            return [(pre, rest)]
    # 旧名字 / 裸模型名：看谁声明了这个模型
    owners = [n for n in fm.CHAIN_ORDER if mid in fm.models_of(n, keys)]
    chain = [(n, mid) for n in owners if fm.provider_key(n, keys)]
    if chain:
        return chain
    return fm.resolve_chain(mid, None, keys)


# ---------------------------------------------------------------- 日志
def log_event(ev: dict) -> None:
    try:
        ev["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- 上游请求
def build_body(payload: dict, model: str, stream: bool, provider: str = "") -> dict:
    body = {
        "model": model,
        "messages": payload.get("messages") or [],
        "stream": stream,
    }
    for k in ("temperature", "top_p", "max_tokens", "max_completion_tokens",
              "stop", "seed", "presence_penalty", "frequency_penalty",
              "response_format", "tools", "tool_choice", "parallel_tool_calls"):
        if k in payload and payload[k] is not None:
            body[k] = payload[k]
    if "max_tokens" not in body and "max_completion_tokens" not in body:
        body["max_tokens"] = 4096

    # 校内 vLLM / 魔搭的推理型模型：默认关掉思考链。
    # 实测 qwen3.8-27b 思考吃满 max_tokens 会返回 content=null，
    # deepseek-v4.1-flash 长上下文更是直接把预算烧光 -> 15 秒空答。
    # 关掉之后：qwen 4 token 出答案，v4.1 从 15.4 秒降到 1.1 秒。
    if os.environ.get("FM_GATEWAY_THINK", "0") != "1" and provider in ("bupt", "modelscope"):
        low = model.lower()
        if any(t in low for t in ("qwen", "deepseek", "glm-4.7")):
            body["chat_template_kwargs"] = {"enable_thinking": False}
    # GLM-5.3/5.4 强制思考且不能关；默认 reasoning_effort=max 会烧光小 max_tokens。
    if provider == "zhipu" and model.lower().startswith(("glm-5.3", "glm-5.4")):
        body["thinking"] = {"type": "enabled"}
        body["reasoning_effort"] = os.environ.get("FM_GLM_EFFORT", "low")
    return body


def open_upstream(url: str, headers: dict, key: str, body: dict, timeout: int):
    hdr = dict(headers)
    if key:
        hdr["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers=hdr, method="POST")
    return urllib.request.urlopen(req, timeout=timeout)


def classify_error(err: Exception) -> tuple[str, bool]:
    """返回 (描述, 是否值得换通道重试)。"""
    if isinstance(err, urllib.error.HTTPError):
        detail = ""
        try:
            detail = err.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        # 400/401/403/404 属于“这条通道对这个请求本身就不可用”
        return f"HTTP {err.code} {detail}".strip(), err.code in (408, 409, 429, 500, 502, 503, 504)
    return f"{type(err).__name__}: {err}", True


# ---------------------------------------------------------------- HTTP 服务
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "fm-gateway/1.0"

    def log_message(self, fmt, *args):  # 静音默认访问日志
        pass

    # ---- 基础响应工具
    def _json(self, code: int, obj: dict):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _err(self, code: int, message: str, etype: str = "gateway_error"):
        self._json(code, {"error": {"message": message, "type": etype}})

    # ---- GET
    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        if path in ("/health", ""):
            keys = fm.load_keys()
            alives = fm.available_providers(keys)
            self._json(200, {"status": "ok", "providers": alives,
                             "port": self.server.server_address[1]})
            return
        if path in ("/v1/models", "/models"):
            self._json(200, {"object": "list", "data": model_catalog(fm.load_keys())})
            return
        self._err(404, f"unknown path: {path}")

    # ---- POST
    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._err(404, f"unknown path: {path}")
            return

        try:
            ln = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(ln) or b"{}")
        except Exception as e:
            self._err(400, f"bad request body: {e}")
            return

        keys = fm.load_keys()
        chain = route(payload.get("model", ""), keys)
        if not chain:
            self._err(400, f"no available provider for model={payload.get('model')!r}")
            return

        stream = bool(payload.get("stream"))
        started = time.time()
        errors = []

        for name, model in chain:
            try:
                url, headers, key = endpoint_of(name, keys)
            except Exception as e:
                errors.append(f"{name}: {e}")
                continue
            # 网关和 CLI 共用同一份落盘配额（fm.rate_wait），
            # 否则 agent 从网关批量打的时候会把 30/min 直接打穿。
            try:
                fm.rate_wait(name)
            except Exception as e:
                errors.append(f"{name}: {e}")
                continue
            body = build_body(payload, model, stream, name)
            try:
                resp = open_upstream(url, headers, key, body, DEFAULT_TIMEOUT)
            except Exception as e:
                desc, retryable = classify_error(e)
                errors.append(f"{name}/{model}: {desc}")
                if not retryable and len(chain) > 1:
                    # 本身就是这个请求不合法，换通道也白搭；但先试下一个更便宜
                    continue
                continue

            if stream:
                self._relay_stream(resp, name, model, started)
            else:
                self._relay_json(resp, name, model, started, url, headers, key, body)
            return

        log_event({"event": "all_failed", "chain": [f"{a}:{b}" for a, b in chain],
                   "errors": errors[:6], "ms": int((time.time() - started) * 1000)})
        self._err(502, "；".join(errors[-3:]) or "all providers failed", "upstream_error")

    # ---- 响应转发：非流式
    def _relay_json(self, resp, name: str, model: str, started: float,
                    url: str = "", headers: dict | None = None, key: str = "",
                    body: dict | None = None):
        try:
            raw = resp.read()
        except Exception as e:
            self._err(502, f"read upstream failed: {e}", "upstream_error")
            return
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            self._err(502, f"upstream returned non-json: {raw[:200]!r}", "upstream_error")
            return
        if isinstance(data, dict) and data.get("error"):
            self._err(502, json.dumps(data["error"], ensure_ascii=False)[:400], "upstream_error")
            return

        # 空正文兜底：推理链吃满 token 时上游会给 content=null。
        # 这里补一次「强制关思考 + 放大 max_tokens」的重试，仍空则用思考尾部顶上。
        if self._content_empty(data) and body:
            try:
                retry_body = dict(body)
                retry_body["chat_template_kwargs"] = {"enable_thinking": False}
                cur = retry_body.get("max_tokens") or 4096
                retry_body["max_tokens"] = min(int(cur) * 2, 32768)
                resp2 = open_upstream(url, headers or {}, key, retry_body, DEFAULT_TIMEOUT)
                raw2 = resp2.read()
                data2 = json.loads(raw2.decode("utf-8", "replace"))
                if not self._content_empty(data2):
                    data = data2
                    log_event({"event": "retry_empty_ok", "provider": name, "model": model})
            except Exception as e:
                log_event({"event": "retry_empty_fail", "provider": name, "model": model,
                           "err": f"{type(e).__name__}: {e}"})
            if self._content_empty(data):
                try:
                    rsn = (data["choices"][0]["message"].get("reasoning_content") or "").strip()
                    if rsn:
                        data["choices"][0]["message"]["content"] = rsn[-2000:]
                        log_event({"event": "reasoning_fallback", "provider": name, "model": model})
                except Exception:
                    pass

        usage = (data or {}).get("usage") or {}
        log_event({"event": "ok", "stream": False, "provider": name, "model": model,
                   "pt": usage.get("prompt_tokens", 0), "ct": usage.get("completion_tokens", 0),
                   "ms": int((time.time() - started) * 1000)})
        self._json(200, data)

    @staticmethod
    def _content_empty(data) -> bool:
        try:
            msg = data["choices"][0]["message"]
            c = msg.get("content")
            if isinstance(c, list):
                c = "".join(s.get("text", "") for s in c if isinstance(s, dict))
            return not (c or "").strip() and not msg.get("tool_calls")
        except Exception:
            return False

    # ---- 响应转发：流式（SSE 原样透传）
    def _relay_stream(self, resp, name: str, model: str, started: float):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "close")
        self.end_headers()

        pt = ct = 0
        chunks = 0
        try:
            for raw in resp:
                if not raw:
                    continue
                chunks += 1
                self.wfile.write(raw)
                self.wfile.flush()
                if b'"usage"' in raw:
                    try:
                        txt = raw.decode("utf-8", "replace")
                        for seg in txt.split("data:"):
                            seg = seg.strip()
                            if not seg or seg == "[DONE]":
                                continue
                            obj = json.loads(seg)
                            u = obj.get("usage") or {}
                            pt = u.get("prompt_tokens", pt) or pt
                            ct = u.get("completion_tokens", ct) or ct
                    except Exception:
                        pass
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            log_event({"event": "stream_break", "provider": name, "model": model,
                       "err": f"{type(e).__name__}: {e}"})
        finally:
            try:
                resp.close()
            except Exception:
                pass
            log_event({"event": "ok", "stream": True, "provider": name, "model": model,
                       "pt": pt, "ct": ct, "chunks": chunks,
                       "ms": int((time.time() - started) * 1000)})
            fm.log_event({"event": "ok", "provider": name, "model": model,
                          "pt": pt, "ct": ct, "ms": int((time.time() - started) * 1000),
                          "in_chars": 0, "out_chars": 0})


def main():
    ap = argparse.ArgumentParser(prog="fm_gateway", description="fm 统一 OpenAI 兼容网关")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--host", default=HOST)
    args = ap.parse_args()

    keys = fm.load_keys()
    alives = fm.available_providers(keys)

    def _startup_log(msg: str) -> None:
        try:
            with open(str(Path(__file__).with_name("fm_gateway.startup.log")), "a",
                      encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} {msg}\n")
        except Exception:
            pass

    class _Srv(ThreadingHTTPServer):
        # Windows 上 SO_REUSEADDR 会允许两个进程同时绑同一端口（与 Unix 不同），
        # 必须显式关掉，否则重复启动会静默起出第二个实例互相抢请求。
        allow_reuse_address = False
        daemon_threads = True

    try:
        srv = _Srv((args.host, args.port), Handler)
    except OSError as e:
        _startup_log(f"BIND_FAILED {args.host}:{args.port} -> {e}（多半是已有实例在跑，属正常）")
        return 2
    _startup_log(f"STARTED http://{args.host}:{args.port}/v1 channels={','.join(alives)}")

    print("=" * 62)
    print("fm 统一网关已启动")
    print(f"  地址      http://{args.host}:{args.port}/v1")
    print(f"  可用通道  {', '.join(alives) or '(无)'}")
    print(f"  模型总数  {len(model_catalog(keys))}")
    print(f"  日志      {LOG_PATH}")
    print("  Ctrl+C 停止")
    print("=" * 62)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
