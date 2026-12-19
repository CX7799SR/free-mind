#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fm.py — FreeModel Mind / 零成本模型调度器
=========================================
目的：把"不需要主模型脑力"的活儿（摘要、改写、格式转换、分类、抽取、
      初稿、翻译、正则/脚本草稿）甩给免费模型，主模型只做审校和决策，
      从而少烧积分。

特性：
  * 纯标准库，零依赖，Python 3.8+ 直接跑
  * 多Provider自动降级（智谱 / OpenRouter / Groq / 魔搭 / 硅基流动 / 本地Ollama）
  * 结果本地缓存，同样的活儿不重复花钱（虽然免费，但省时间）
  * 长文本自动分块 + 递归摘要
  * 调用留痕 ~/.freemind/log.jsonl，随时看"省了多少次调用"
  * 没有Key也能自检：selftest 起本地假服务端跑通全链路

用法：
  python fm.py doctor                      # 体检：谁可用、谁能连
  python fm.py ask "把这句话改得更简洁：xxx"
  python fm.py ask "..." -m zhipu:glm-4.7-flash
  python fm.py sum 文件.md                  # 长文摘要（自动分块）
  python fm.py draft 提示词 -f 素材.md      # 出初稿，标注 DRAFT 待复核
  python fm.py models                      # 列出各Provider默认模型
  python fm.py selftest                    # 全链路自测（无需Key）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HOME = os.path.expanduser("~")
ROOT = os.path.join(HOME, ".freemind")
CACHE_DIR = os.path.join(ROOT, "cache")
LOG_PATH = os.path.join(ROOT, "log.jsonl")
KEYS_PATH = os.path.join(ROOT, "keys.json")

# ---------------------------------------------------------------- Provider 注册表
# 全部走 OpenAI 兼容 /chat/completions，只有 base_url / 模型名 / Key 来源不同。
PROVIDERS = {
    "zhipu": {
        "base": "https://open.bigmodel.cn/api/paas/v4",
        "models": ["glm-4-flash", "glm-5.3-flash"],
        "env": ["FM_ZHIPU_KEY", "ZHIPU_API_KEY", "GLM_API_KEY"],
        "note": "GLM-Flash 系列永久免费不限量，国内直连，并发限制 1",
        "free": True,
        "hint": "glm-4-flash 直出答案最快；glm-5.3-flash 带思考链，更适合推理题",
    },
    "ofm": {
        "base": "http://127.0.0.1:18900/v1",
        "models": ["deepseek-v4.1-flash-free", "mimo-v2.6-flash-free",
                   "combo:recommended-free"],
        "env": ["FM_OFM_KEY"],
        "note": "Our Free Model 本地免费车道：DeepSeek V4.1 Flash / MiMo V2.6 等前沿模型，"
                "免 Key 池；需先启动 ofm 本地服务（start_ofm.cmd），key 自动读 settings.json",
        "free": True,
        "hint": "服务未启动时此道自动降级；需先启动 ofm 本地服务（见 start_ofm.cmd）",
    },
    "openrouter": {
        "base": "https://openrouter.ai/api/v1",
        "models": ["openrouter/free"],
        "env": ["FM_OPENROUTER_KEY", "OPENROUTER_API_KEY"],
        "note": "免费模型池，约 50 次/天，需免费注册（不绑卡）",
        "free": True,
        "headers": {"HTTP-Referer": "https://localhost", "X-Title": "fm-cli"},
    },
    "groq": {
        "base": "https://api.groq.com/openai/v1",
        "models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
        "env": ["FM_GROQ_KEY", "GROQ_API_KEY"],
        "note": "速度快，免费层约 1000 次/天",
        "free": True,
    },
    "modelscope": {
        "base": "https://api-inference.modelscope.cn/v1",
        "models": ["Qwen/Qwen3.8-Flash-Next", "ZhipuAI/GLM-4.7-Flash"],
        "env": ["FM_MODELSCOPE_KEY", "MODELSCOPE_API_KEY"],
        "note": "魔搭，2000 次/天，国内直连（需先绑定阿里云账号，否则 403）",
        "free": True,
        "hint": "实测可用：Qwen/Qwen3.8-Flash-Next（1.2s）。查全部可用模型："
                "GET https://api-inference.modelscope.cn/v1/models",
    },
    "siliconflow": {
        "base": "https://api.siliconflow.cn/v1",
        "models": ["Qwen/Qwen2.5-7B-Instruct"],
        "env": ["FM_SILICONFLOW_KEY", "SILICONFLOW_API_KEY"],
        "note": "注册送 2000 万 token，模型最多",
        "free": True,
    },
    "ark": {
        "base": "https://ark.cn-beijing.volces.com/api/v3",
        "models": ["doubao-seed-2-1-lite-260915"],
        "env": ["FM_ARK_KEY", "ARK_API_KEY"],
        "note": "火山方舟(豆包)，OpenAI兼容；新号每模型送50万，每日200万需在活动中心领",
        "free": True,
        "hint": "model 若报 404，改成控制台里的推理接入点 ID（ep- 开头），或设 FM_ARK_MODEL",
    },
    "dashscope": {
        "base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "models": ["qwen-flash", "qwen-turbo"],
        "env": ["FM_DASHSCOPE_KEY", "DASHSCOPE_API_KEY"],
        "note": "阿里云百炼(通义千问)，新用户每模型 100 万 tokens / 90 天",
        "free": True,
    },
    "longcat": {
        "base": "https://api.longcat.chat/openai/v1",
        "models": ["LongCat-Flash-Chat", "LongCat-Flash-Lite"],
        "env": ["FM_LONGCAT_KEY", "LONGCAT_API_KEY"],
        "note": "美团 LongCat，每日免费额度很大（Flash-Lite 号称千万级/天）",
        "free": True,
    },
    "qianfan": {
        "base": "https://qianfan.baidubce.com/v2",
        "models": ["ernie-speed-128k", "ernie-speed"],
        "env": ["FM_QIANFAN_KEY", "QIANFAN_API_KEY"],
        "note": "百度千帆，ERNIE-Speed / Lite 长期免费，限速较低",
        "free": True,
    },
    "spark": {
        "base": "https://spark-api-open.xf-yun.com/v1",
        "models": ["lite"],
        "env": ["FM_SPARK_KEY", "SPARK_API_KEY"],
        "note": "讯飞星火 Spark Lite 永久免费 0 元，QPS=2，中文强",
        "free": True,
    },
    "hunyuan": {
        "base": "https://api.hunyuan.cloud.tencent.com/v1",
        "models": ["hunyuan-lite"],
        "env": ["FM_HUNYUAN_KEY", "HUNYUAN_API_KEY"],
        "note": "腾讯混元 Lite 免费，微信生态中文语感好",
        "free": True,
    },
    "ollama": {
        "base": "http://127.0.0.1:11434/v1",
        "models": ["qwen3:4b", "qwen2.5:3b"],
        "env": ["FM_OLLAMA_KEY"],
        "note": "本地离线，零成本无限量（需装 Ollama）",
        "free": True,
        "optional_key": True,
    },
    "deepseek": {
        "base": "https://api.deepseek.com/v1",
        "models": ["deepseek-chat"],
        "env": ["FM_DEEPSEEK_KEY", "DEEPSEEK_API_KEY"],
        "note": "极便宜但非免费，兜底用",
        "free": False,
    },
    "gemini": {
        "base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "models": ["gemini-2.5-flash", "gemini-2.5-flash-lite"],
        "env": ["FM_GEMINI_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "note": "谷歌 AI Studio，Flash 免费层每天上千次，能力强；国内需代理",
        "free": True,
        "hint": "免费 Key：https://aistudio.google.com/apikey",
    },
    "cerebras": {
        "base": "https://api.cerebras.ai/v1",
        "models": ["llama-3.3-70b", "llama3.1-8b"],
        "env": ["FM_CEREBRAS_KEY", "CEREBRAS_API_KEY"],
        "note": "Cerebras 免费层每天上百万 token，速度极快；国内需代理",
        "free": True,
        "hint": "免费 Key：https://cloud.cerebras.ai",
    },
    "github": {
        "base": "https://models.github.ai/inference",
        "models": ["openai/gpt-4o-mini", "meta/Llama-3.3-70B-Instruct"],
        "env": ["FM_GITHUB_KEY", "GITHUB_TOKEN"],
        "note": "GitHub Models，用 GitHub PAT 免费调 GPT/Llama，有速率限制",
        "free": True,
        "hint": "建 PAT（勾 models:read）：https://github.com/settings/tokens",
    },
    "nvidia": {
        "base": "https://integrate.api.nvidia.com/v1",
        "models": ["meta/llama-3.1-8b-instruct", "qwen/qwen2.5-7b-instruct"],
        "env": ["FM_NVIDIA_KEY", "NVIDIA_API_KEY"],
        "note": "NVIDIA NIM，注册送免费额度，国内直连一般可用",
        "free": True,
        "hint": "免费 Key：https://build.nvidia.com",
    },
    "together": {
        "base": "https://api.together.xyz/v1",
        "models": ["meta-llama/Llama-3.3-70B-Instruct-Turbo-Free"],
        "env": ["FM_TOGETHER_KEY", "TOGETHER_API_KEY"],
        "note": "Together 免费模型（-Free 结尾），额度小，做兜底",
        "free": True,
        "hint": "免费 Key：https://api.together.ai/settings/api-keys",
    },
    "bupt": {
        # 2026-12-18 实测：平台页面写的 30888 连不上；实际网关挂在 30088（同端口也托管网页）
        "base": "http://10.3.68.122:30088/llm-gw/v1",
        "base_env": "FM_BUPT_BASE",
        # deepseek-v4-flash 后端 503 暂无可用实例，默认先用稳定的 qwen3.8-27b
        "models": ["qwen3.8-27b", "deepseek-v4.1-flash", "glm-5.3-flash-test", "deepseek-v4-flash"],
        "env": ["FM_BUPT_KEY"],
        # ── 2026-12-07 实测（probe_bupt.py / probe_bupt2.py）────────────────
        # 上下文：30 万汉字（≈19.2 万 token）整段读完不截断；35 万字报
        #         ContextWindowExceeded。真实窗口 ≥192K，按 190K 保守用。
        # 并发 ：8/16 并发全部 200，24 并发触发 429。限流口径是
        #         "30 requests / 60s per user"，跟并发数无关，所以必须限速排队。
        # max_tokens：要 4096 / 8192 均正常返回，没有被砍。
        # 思考 ：默认关（chat_template_kwargs.enable_thinking=false），提速 10–20 倍。
        "ctx_tokens": 190_000,
        "ctx_chars": 280_000,        # 中文按 0.7 token/字反推的安全分块阈值
        "rpm": 30,                   # 每分钟请求数硬上限（实测）
        "concurrency": 6,            # 建议并行度，留足余量不撞 30/min
        "note": "北邮「人人有算力」平台（校内审批额度，OpenAI 兼容，0 积分）。"
                "实测 190K 上下文、30 req/min、可并发；5 个模型："
                "qwen3.8-27b=当前默认主力（中文稳、0.5s 级）、"
                "deepseek-v4.1-flash=长上下文/推理（正常）、"
                "deepseek-v4-flash（2026-12-18 后端 503，暂不可用）、"
                "bge-large-zh-v1.5 / bge-m3=仅 embedding（/embeddings，1024 维）",
        "free": True,
        "probe_first": True,     # 自动链先 2s 探活；校外网不通就跳过，不死等 90s
        "hint": "网关实际地址 http://10.3.68.122:30088/llm-gw/v1（页面误标 30888，已实测 30888 拒绝连接）；"
                "网页/额度入口 http://10.3.68.122:30088 或 https://myai.bupt.edu.cn；"
                "外网可用 https://myai.bupt.edu.cn/llm-gw/v1 作为备用 base；"
                "边界复测：python probe_bupt.py；限流/额度看 fm.py route",
    },
    "pollinations": {
        "base": "https://text.pollinations.ai/openai",
        "chat_path": "",
        "models_path": "",
        "models": ["openai-fast"],
        "env": ["FM_POLLINATIONS_KEY"],
        "note": "免注册免Key直用；免费限 1 次/45 秒，只适合救急",
        "free": True,
        "no_key": True,
    },
}

CHAIN_ORDER = [
    # 校内通道优先：已接通、质量高一档、0 积分；2s 探活失败自动跳过（见 base_reachable）
    "bupt",
    "zhipu", "ofm", "modelscope", "longcat", "siliconflow", "dashscope", "ark",
    "spark", "hunyuan", "qianfan", "github", "groq", "cerebras", "gemini",
    "openrouter", "nvidia", "together", "ollama", "pollinations",
]


# ---------------------------------------------------------------- 基础工具
def ensure_dirs() -> None:
    for d in (ROOT, CACHE_DIR):
        os.makedirs(d, exist_ok=True)


def load_keys() -> dict:
    if not os.path.exists(KEYS_PATH):
        return {}
    try:
        with open(KEYS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {k: v for k, v in data.items() if isinstance(v, str) and v.strip() and not k.startswith("_")}
    except Exception as e:
        print(f"[warn] keys.json 解析失败: {e}", file=sys.stderr)
        return {}


def _endpoint_alive(base: str, timeout: float = 0.5) -> bool:
    """本地/可选鉴权的端点：探一下端口是否在监听。"""
    import socket
    from urllib.parse import urlparse
    u = urlparse(base)
    host = u.hostname or "127.0.0.1"
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def provider_key(pname: str, keys: dict) -> str | None:
    p = PROVIDERS[pname]
    if pname == "ofm":
        # 本地服务密钥由 ofm 自己生成，直接从 settings.json 读，避免手抄
        ofm_settings = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "WorkBuddy",
            "2026-12-06-20-12-48", "ofm-data", "settings.json")
        if not os.path.exists(ofm_settings):
            ofm_settings = os.path.expanduser("~/.our-free-model/settings.json")
        try:
            with open(ofm_settings, "r", encoding="utf-8") as f:
                k = json.load(f).get("forwardKey")
            if k and _endpoint_alive(p["base"]):
                return k
        except Exception:
            pass
        return None
    for env in p["env"]:
        v = os.environ.get(env)
        if v and v.strip():
            return v.strip()
    for env in p["env"]:
        if env in keys:
            return keys[env]
    if keys.get(pname):
        return keys[pname]
    if p.get("no_key"):
        return "anonymous"          # 官方允许匿名调用，无需注册
    if p.get("optional_key"):
        return "local" if _endpoint_alive(p["base"]) else None
    return None


def base_of(pname: str, keys: dict | None = None) -> str:
    """统一的 base 解析：keys.json / 环境变量的 FM_<X>_BASE 覆盖内置值。
    chat_once、doctor、网关都必须走这里，否则体检看到的端点和实际请求的不是同一个。"""
    p = PROVIDERS[pname]
    base = p["base"]
    if p.get("base_env"):
        env = p["base_env"]
        keys = keys if keys is not None else load_keys()
        base = (os.environ.get(env) or keys.get(env) or base).strip() or base
    return base


_REACH_CACHE: dict[str, tuple[float, bool]] = {}


def base_reachable(pname: str, keys: dict, timeout: float = 3.0) -> bool:
    """对需要特定网络环境的内网通道做快速探活（GET /models，带 Key）。
    只有标记 probe_first 的通道会走这里，避免自动链在校外死等 90 秒。

    缓存策略：成功缓存 300s（别每次调用都多打一次 /models，探活本身可能吃限流配额），
    失败只缓存 15s（一次网络抖动不该让整条链降级到智谱，2026-12-07 实测踩过）。"""
    p = PROVIDERS[pname]
    if not p.get("probe_first"):
        return True
    now = time.time()
    hit = _REACH_CACHE.get(pname)
    if hit:
        ttl = 300.0 if hit[1] else 15.0
        if now - hit[0] < ttl:
            return hit[1]
    key = provider_key(pname, keys) or ""
    url = base_of(pname, keys).rstrip("/") + p.get("models_path", "/models")
    ok = False
    for _ in range(2):                     # 失败重试一次，容忍瞬时抖动
        try:
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                ok = 200 <= r.status < 400
            if ok:
                break
        except Exception:
            ok = False
            time.sleep(0.3)
    _REACH_CACHE[pname] = (now, ok)
    return ok


def models_of(pname: str, keys: dict) -> list[str]:
    """模型顺序：环境变量 / keys.json 的 FM_<PROVIDER>_MODEL 覆盖值优先，其后内置默认。"""
    p = PROVIDERS[pname]
    base = list(p["models"])
    ov = os.environ.get(f"FM_{pname.upper()}_MODEL") or keys.get(f"FM_{pname.upper()}_MODEL")
    if isinstance(ov, str) and ov.strip():
        ov = ov.strip()
        return [ov] + [m for m in base if m != ov]
    return base


def available_providers(keys: dict) -> list[str]:
    return [n for n in CHAIN_ORDER if provider_key(n, keys)]


def cache_key(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def cache_get(k: str):
    p = os.path.join(CACHE_DIR, k + ".json")
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None
    return None


def cache_put(k: str, val: dict) -> None:
    try:
        with open(os.path.join(CACHE_DIR, k + ".json"), "w", encoding="utf-8") as f:
            json.dump(val, f, ensure_ascii=False)
    except Exception:
        pass


def log_event(ev: dict) -> None:
    ensure_dirs()
    ev["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- 限速（滑动窗口）
# 校内 bupt 的口径是 "30 requests / 60s / user"（实测撞 429 的原文）。
# 并发本身不限，限的是每分钟请求数 —— 所以批量任务要做排队而不是硬冲。
WINDOW = 60.0
_RATE_LOCK = threading.Lock()
_RATE_HITS: dict[str, list[float]] = {}      # 进程内缓存，磁盘为准


def _rl_path(provider: str) -> str:
    return os.path.join(ROOT, f".rl_{provider}.json")


def _rl_load(provider: str) -> list[float]:
    """读磁盘上的请求时间戳。批量跑和单条跑是两个进程，配额必须共享，
    否则 batch 打完 12 次后另开进程还会从 0 开始数，必然撞 429。
    注意：磁盘是唯一事实来源，绝不能再把进程内缓存拼进来（同一时间戳
    会被算两遍，30 个槽位 15 次就满，然后永久卡死）。"""
    try:
        with open(_rl_path(provider), "r", encoding="utf-8") as f:
            disk = json.load(f)
        if isinstance(disk, list):
            return [float(x) for x in disk if isinstance(x, (int, float))]
    except Exception:
        pass
    return []


def _rl_save(provider: str, hits: list[float]) -> None:
    try:
        ensure_dirs()
        tmp = _rl_path(provider) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump([round(t, 3) for t in hits], f)
        os.replace(tmp, _rl_path(provider))
    except Exception:
        pass


def rate_wait(provider: str, keys: dict | None = None, max_wait: float = 180.0) -> float:
    """在发请求前占一个配额槽；配额满则阻塞到窗口滚动。返回累计等待秒数。
    无 rpm 声明的 provider 直接放行。"""
    rpm = int(PROVIDERS.get(provider, {}).get("rpm") or 0)
    if rpm <= 0:
        return 0.0
    waited = 0.0
    while True:
        with _RATE_LOCK:
            now = time.time()
            hits = [t for t in _rl_load(provider) if now - t < WINDOW]
            if len(hits) < rpm:
                hits.append(now)
                _rl_save(provider, hits)
                return waited
            sleep_s = WINDOW - (now - hits[0]) + 0.1
        if waited + sleep_s > max_wait:
            raise ProviderError(f"{provider} 限速排队超时（{rpm}/min 已满，已等 {waited:.0f}s）",
                                retryable=True)
        step = min(sleep_s, 3.0)
        time.sleep(step)
        waited += step


def rate_status(provider: str) -> tuple[int, int, float]:
    """返回 (已用, 上限, 最早槽位剩余秒数)，给 usage/route 看余量。"""
    rpm = int(PROVIDERS.get(provider, {}).get("rpm") or 0)
    with _RATE_LOCK:
        now = time.time()
        hits = [t for t in _rl_load(provider) if now - t < WINDOW]
        _rl_save(provider, hits)
        free_in = (WINDOW - (now - hits[0])) if len(hits) >= rpm and hits else 0.0
        return len(hits), rpm, free_in



# ---------------------------------------------------------------- 单次调用
class ProviderError(Exception):
    def __init__(self, msg: str, retryable: bool = True):
        super().__init__(msg)
        self.retryable = retryable


def chat_once(provider: str, model: str, messages: list, key: str,
              max_tokens: int = 1024, temperature: float = 0.3,
              timeout: int = 90) -> tuple[str, dict]:
    p = PROVIDERS.get(provider)
    if not p:
        raise ProviderError(f"未知 provider: {provider}", retryable=False)

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
        "User-Agent": "fm-cli/1.0",
    }
    headers.update(p.get("headers", {}))

    if p.get("no_key"):
        timeout = min(timeout, 45)      # 匿名公共端点别死等

    # base 可被环境变量 / keys.json 覆盖（校内平台、自建网关的地址各不相同）
    base = base_of(provider)
    url = base.rstrip("/") + p.get("chat_path", "/chat/completions")
    cur_max = max_tokens
    last_err = ""

    # 关思考：校内 bupt / 魔搭 的 vLLM 推理模型默认先吐 reasoning_content，
    # 实测 qwen3.8-27b 从 0.4s 拖到 4.1s、dsv4 从 0.4s 拖到 9.1s，
    # 且长文本会把 max_tokens 烧在思考上导致正文为空。
    # 只有 chat_template_kwargs.enable_thinking=False 真正生效（实测 4 种写法）。
    # 顶层 enable_thinking / thinking.type=disabled 都无效。
    # 需要思考链时用 FM_THINK=1 打开。
    disable_thinking = (
        os.environ.get("FM_THINK", "0") != "1"
        and provider in ("bupt", "modelscope", "ofm")
    )

    # 推理型模型（glm-5.x / R1 类）会先吐 reasoning_content，
    # max_tokens 给小了会把正文挤掉，这里自动放大重试一次。
    # 429 不是终点：先按限速器排队，再指数退避重试 2 次，真不行才让上层降级。
    attempt = 0
    retry_429 = 0
    while True:
        attempt += 1
        rate_wait(provider)                  # 29/30 次时不硬冲，排队等窗口滚动
        req_body = {
            "model": model,
            "messages": messages,
            "max_tokens": cur_max,
            "temperature": temperature,
            "stream": False,
        }
        # GLM-5.3/5.4 强制思考、不支持 thinking.type=disabled；
        # 默认 reasoning_effort=max 会把小 max_tokens 全烧在思考链上，正文直接空掉。
        # 这里默认压到 low（实测 1.3–4s、正文完整）；要强推理时设 FM_GLM_EFFORT=high/max。
        if provider == "zhipu" and str(model).startswith(("glm-5.3", "glm-5.4")):
            req_body["thinking"] = {"type": "enabled"}
            req_body["reasoning_effort"] = os.environ.get("FM_GLM_EFFORT", "low")
        # 压制"反复说同一段话/绕圈圈"的重复循环（2026-12-14 修）：
        # 默认 frequency_penalty=0.6、presence_penalty=0.3，正值抑制重复、鼓励新话题。
        # 用 FM_FREQ_PEN / FM_PRES_PEN 环境变量可覆盖；设成 0 即关闭（等价旧行为）。
        freq_pen = float(os.environ.get("FM_FREQ_PEN", "0.6"))
        pres_pen = float(os.environ.get("FM_PRES_PEN", "0.3"))
        if freq_pen:
            req_body["frequency_penalty"] = freq_pen
        if pres_pen:
            req_body["presence_penalty"] = pres_pen
        if disable_thinking:
            req_body["chat_template_kwargs"] = {"enable_thinking": False}
        body = json.dumps(req_body).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")

        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            code = e.code
            # 上下文超限是"输入太长"，换 provider 也没用，直接告诉调用方去分块
            if "ContextWindowExceeded" in detail or "context_length_exceeded" in detail:
                raise ProviderError(
                    f"上下文超限（{provider}:{model} 窗口约 "
                    f"{PROVIDERS.get(provider, {}).get('ctx_tokens', '?')} token）："
                    f"{detail[:120]}；改用 fm.py sum/task 自动分块", retryable=False)
            # 429 退避重试只对声明了 rpm 的通道（真实限流）生效；
            # mock 这类自测端点要能立刻降级，不能陪着等 41 秒。
            if (code == 429 and retry_429 < 4
                    and int(PROVIDERS.get(provider, {}).get("rpm") or 0) > 0):
                retry_429 += 1
                retry_after = 0.0
                try:
                    ra = e.headers.get("Retry-After") if e.headers else None
                    if ra:
                        retry_after = float(str(ra).strip())
                except Exception:
                    retry_after = 0.0
                sleep_s = retry_after or min(20.0, 3.0 * (2 ** (retry_429 - 1)))
                print(f"[fm] {provider} 撞限流 429，等 {sleep_s:.0f}s 重试（{retry_429}/4）",
                      file=sys.stderr)
                time.sleep(sleep_s)
                attempt -= 1            # 429 不算正文重试次数
                continue
            # 402 免费额度耗尽，换 Provider 无用，快速失败
            raise ProviderError(f"HTTP {code} {detail}", retryable=code in (408, 429, 500, 502, 503, 504))
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"{type(e).__name__}: {e}", retryable=True)

        dt = int((time.time() - t0) * 1000)
        try:
            data = json.loads(raw)
        except Exception:
            raise ProviderError(f"返回非 JSON: {raw[:200]}", retryable=True)

        if data.get("error"):
            err = data["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise ProviderError(f"上游报错: {msg}", retryable=True)

        try:
            choice = data["choices"][0]
            msg = choice["message"]
            content = msg.get("content")
            if isinstance(content, list):      # 部分网关返回分段结构
                content = "".join(seg.get("text", "") for seg in content if isinstance(seg, dict))
            content = (content or "").strip()
        except Exception:
            raise ProviderError(f"结构异常: {raw[:200]}", retryable=True)

        if content:
            usage = data.get("usage") or {}
            return content, {
                "provider": provider,
                "model": data.get("model") or model,
                "ms": dt,
                "prompt_tokens": usage.get("prompt_tokens", 0),
                "completion_tokens": usage.get("completion_tokens", 0),
                "reasoning": bool(msg.get("reasoning_content")),
            }

        reasoning = (msg.get("reasoning_content") or "").strip()
        if attempt == 1 and reasoning:
            last_err = f"推理占满了 {cur_max} token，正文为空"
            cur_max = min(cur_max * 4, 8192)
            continue
        if reasoning:
            # 只要思考不要正文时，退而取思考尾部，避免整次失败
            return reasoning[-2000:], {"provider": provider, "model": model, "ms": dt,
                                       "prompt_tokens": 0, "completion_tokens": 0,
                                       "reasoning": True}
        if attempt >= 3:
            break
        raise ProviderError("空回复", retryable=True)

    raise ProviderError(last_err or "空回复", retryable=True)


# ---------------------------------------------------------------- 带降级的调度
def resolve_chain(model: str | None, provider: str | None, keys: dict) -> list[tuple[str, str]]:
    """返回 [(provider, model), ...] 的尝试顺序。"""
    chain: list[tuple[str, str]] = []

    if provider and model:
        if provider not in PROVIDERS:
            raise SystemExit(f"未知 provider: {provider}；可选 {', '.join(PROVIDERS)}")
        # 容错：-p X -m X:模型名 同时给出时，剥掉重复前缀再发
        if ":" in model:
            pre, rest = model.split(":", 1)
            if pre in PROVIDERS and rest:
                provider, model = pre, rest
        return [(provider, model)]

    if model and ":" in model and not model.startswith("http"):
        maybe_p, maybe_m = model.split(":", 1)
        if maybe_p in PROVIDERS:
            return [(maybe_p, maybe_m)]

    if provider:
        if provider not in PROVIDERS:
            raise SystemExit(f"未知 provider: {provider}；可选 {', '.join(PROVIDERS)}")
        return [(provider, m) for m in models_of(provider, keys)]

    if model:
        # 未指定 provider：谁有这个模型就用谁，其次所有人试一遍该模型名
        owners = [n for n in CHAIN_ORDER if model in models_of(n, keys)]
        chain += [(n, model) for n in owners if provider_key(n, keys)]
        chain += [(n, model) for n in CHAIN_ORDER if provider_key(n, keys) and n not in owners]
        return chain

    for n in CHAIN_ORDER:
        if provider_key(n, keys) and base_reachable(n, keys):
            chain += [(n, models_of(n, keys)[0])]
    return chain


def ask(prompt: str, system: str | None = None, model: str | None = None,
        provider: str | None = None, max_tokens: int = 1024,
        temperature: float = 0.3, timeout: int = 90, use_cache: bool = True) -> tuple[str, dict]:
    ensure_dirs()
    keys = load_keys()
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    chain = resolve_chain(model, provider, keys)
    if not chain:
        raise SystemExit(
            "没有任何可用 Provider。先做这两件事之一：\n"
            f"  1) 打开 {KEYS_PATH} 填 Key（推荐智谱，免费不限量）\n"
            "  2) 装 Ollama 跑本地模型：ollama pull qwen3:4b"
        )

    errors = []
    for pname, mname in chain:
        key = provider_key(pname, keys)
        if not key:
            continue
        ck = cache_key({"p": pname, "m": mname, "msgs": messages,
                        "mt": max_tokens, "t": temperature})
        if use_cache:
            hit = cache_get(ck)
            if hit:
                hit["meta"]["cached"] = True
                return hit["text"], hit["meta"]
        try:
            text, meta = chat_once(pname, mname, messages, key,
                                   max_tokens=max_tokens, temperature=temperature, timeout=timeout)
        except ProviderError as e:
            errors.append(f"{pname}:{mname} -> {e}")
            log_event({"event": "fail", "provider": pname, "model": mname, "err": str(e)[:200]})
            if not e.retryable:
                continue
            continue

        cache_put(ck, {"text": text, "meta": meta})
        log_event({"event": "ok", "provider": pname, "model": mname,
                   "pt": meta["prompt_tokens"], "ct": meta["completion_tokens"], "ms": meta["ms"],
                   "in_chars": sum(len(m.get("content") or "") for m in messages),
                   "out_chars": len(text)})
        meta["cached"] = False
        meta["failovers"] = len(errors)
        return text, meta

    raise SystemExit("全部 Provider 失败：\n  " + "\n  ".join(errors or ["无可用 Key"]))


# ---------------------------------------------------------------- 长文本处理
def read_input(path: str | None, inline: str | None) -> str:
    if path:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    return inline or ""


def chunk_text(text: str, size: int = 6000, overlap: int = 200) -> list[str]:
    if len(text) <= size:
        return [text]
    chunks, i = [], 0
    while i < len(text):
        chunks.append(text[i:i + size])
        if i + size >= len(text):
            break
        i += size - overlap
    return chunks


def summarize(text: str, style: str = "要点式", model: str | None = None,
              provider: str | None = None) -> str:
    chunks = chunk_text(text)
    sysmsg = ("你是资料压缩工人。只做忠实提炼，不加评论、不编造、不扩写。"
              "输出简体中文，信息密度优先，项目符号用「- 」。")
    if len(chunks) == 1:
        prompt = f"请用{style}摘要下面内容，保留数字、专名、结论与待办：\n\n{chunks[0]}"
        out, meta = ask(prompt, system=sysmsg, model=model, provider=provider, max_tokens=1500)
        print(f"[info] {meta['provider']}:{meta['model']} | {meta['ms']}ms", file=sys.stderr)
        return out

    partials = []
    for idx, ch in enumerate(chunks, 1):
        prompt = f"这是长文档第 {idx}/{len(chunks)} 段。提炼要点，保留数字与专名：\n\n{ch}"
        out, meta = ask(prompt, system=sysmsg, model=model, provider=provider, max_tokens=800)
        partials.append(f"### 段{idx}\n{out}")
        print(f"[info] 分块 {idx}/{len(chunks)} 完成 via {meta['provider']}", file=sys.stderr)

    merged = "\n\n".join(partials)
    prompt = f"下面是同一文档各段的摘要，请合并去重，输出一份不重复、不遗漏的{style}总摘要：\n\n{merged}"
    out, meta = ask(prompt, system=sysmsg, model=model, provider=provider, max_tokens=1500)
    print(f"[info] 合并完成 via {meta['provider']}:{meta['model']}", file=sys.stderr)
    return out


# ---------------------------------------------------------------- 任务预设
# 一条命令把高频杂活全部甩给校内通道。{text} 是输入占位。
# model 留空 = 走自动链首选（也就是 bupt:deepseek-v4-flash）。
TASK_PRESETS: dict[str, dict] = {
    "sum": {
        "desc": "长文摘要（自动分块，>28 万字也不怕）",
        "system": "你是资料压缩工人。只做忠实提炼，不加评论、不编造、不扩写。输出简体中文，项目符号用「- 」。",
        "prompt": "用要点式摘要下面内容，保留数字、专名、结论与待办：\n\n{text}",
        "max_tokens": 1600, "temp": 0.2,
    },
    "keypoints": {
        "desc": "提炼要点 + 待办 + 关键数字（三栏）",
        "system": "你是信息抽取工人。只输出三栏：要点 / 待办 / 数字。找不到的写「无」。不扩写不评价。",
        "prompt": "从下面材料里抽三栏：\n【要点】最多 6 条\n【待办】谁在什么时候要做什么\n【数字】所有出现的数据与日期\n\n{text}",
        "max_tokens": 1400, "temp": 0.1,
    },
    "zh2en": {
        "desc": "中译英（技术/学术口径）",
        "system": "You are a professional translator. Translate Chinese to natural, idiomatic English. Keep technical terms, code, and numbers unchanged. Output translation only.",
        "prompt": "{text}",
        "max_tokens": 2000, "temp": 0.2,
    },
    "en2zh": {
        "desc": "英译中（术语保留原文）",
        "system": "你是专业译者。把英文译成通顺简体中文，专有名词首次出现保留英文原词，代码/命令/路径原样不动。只输出译文。",
        "prompt": "{text}",
        "max_tokens": 2000, "temp": 0.2,
    },
    "polish": {
        "desc": "中文润色（口语→书面，去啰嗦）",
        "system": "你是中文编辑。只改表达不改事实，去掉口水词和重复，句子长短交错。只输出改好的正文，不要解释改了什么。",
        "prompt": "润色下面这段，保持原意与信息量：\n\n{text}",
        "model": "qwen3.8-27b", "max_tokens": 1600, "temp": 0.4,
    },
    "short": {
        "desc": "压缩到指定长度（默认砍一半）",
        "system": "你是删减编辑。只留主干信息，删掉修饰、举例、重复。不新增内容。只输出压缩后的正文。",
        "prompt": "把下面内容压到原文一半以内，事实和数字一个都不能丢：\n\n{text}",
        "max_tokens": 1200, "temp": 0.2,
    },
    "expand": {
        "desc": "扩写（骨架→成段文字）",
        "system": "你是写作助手。按给定骨架扩写成连贯段落，不加原文没有的事实，不写「首先/其次/总之」这类套话。只输出成稿。",
        "prompt": "把下面骨架扩写成通顺段落（约为原来 2 倍长度）：\n\n{text}",
        "model": "qwen3.8-27b", "max_tokens": 2200, "temp": 0.6,
    },
    "deai": {
        "desc": "去 AI 味（改成人写的口吻）",
        "system": "你是改稿人。目标是让它看起来像真人随手写的：拆长句、换掉「赋能/闭环/抓手/维度」这类词、允许口语和不完美、不用排比和破折号堆叠。不改事实。只输出正文。",
        "prompt": "把下面这段改得不像 AI 写的，保持信息不变：\n\n{text}",
        "model": "qwen3.8-27b", "max_tokens": 1800, "temp": 0.75,
    },
    "json": {
        "desc": "文本→JSON（只输出 JSON，字段自适应）",
        "system": "你是数据抽取器。只输出合法 JSON，不要 markdown 代码块、不要解释。字段名用英文小写下划线。缺失值用 null。",
        "prompt": "把下面内容抽成 JSON。先自行判断合适字段，但要包含原文出现的所有实体、日期、数字：\n\n{text}",
        "max_tokens": 1500, "temp": 0.1,
    },
    "csv": {
        "desc": "杂数据→CSV（表头 + 逗号分隔）",
        "system": "你是数据整理工。只输出 CSV 文本：第一行表头，逗号分隔，含逗号的字段用双引号包裹。不要解释。",
        "prompt": "把下面内容整理成 CSV：\n\n{text}",
        "max_tokens": 1600, "temp": 0.1,
    },
    "classify": {
        "desc": "分类打标（输出 类别|置信度|理由，一行一条）",
        "system": "你是分类器。只输出「类别|置信度0-1|一句话理由」，每条输入一行，不加序号和解释。",
        "prompt": "给下面每条内容分类打标（自行归纳类别体系，类别名用中文短词）：\n\n{text}",
        "max_tokens": 1200, "temp": 0.1,
    },
    "tags": {
        "desc": "抽关键词/标签（逗号分隔，10 个内）",
        "system": "你是索引员。只输出逗号分隔的关键词，最多 10 个，不要序号、不要解释。",
        "prompt": "抽下面内容的关键词：\n\n{text}",
        "max_tokens": 300, "temp": 0.2,
    },
    "log": {
        "desc": "报错日志根因初判（主模型复核用）",
        "system": "你是排障工程师。按「直接原因 / 证据行 / 最可能根因 / 下一步验证命令」四段输出，不猜没证据的东西。",
        "prompt": "分析下面报错日志，给根因初判：\n\n{text}",
        "model": "deepseek-v4.1-flash", "max_tokens": 3000, "temp": 0.2,
    },
    "regex": {
        "desc": "正则/脚本草稿（给代码 + 用例）",
        "system": "你是脚本工。只输出代码块和 3 条测试用例，不解释原理。",
        "prompt": "按下面需求写正则或脚本草稿：\n\n{text}",
        "max_tokens": 1800, "temp": 0.2,
    },
    "code": {
        "desc": "代码解释/加注释（保留原逻辑）",
        "system": "你是代码审阅者。先给逐段作用（不超过 5 条），再给加好注释的完整代码。不改逻辑、不重构。",
        "prompt": "解释并加注释：\n\n{text}",
        "max_tokens": 2500, "temp": 0.1,
        "model": "deepseek-v4.1-flash",   # 实测唯一遇到矛盾能自我收敛的（2026-12-07 bench）
    },
    "fix": {
        "desc": "改错（只列改动点 + 改后代码）",
        "system": "你是修 bug 的。只输出「问题点」列表和修好的完整代码，不要客套。"
                  "不确定的地方用【待确认】标注。"
                  "如果代码其实没有真错误，第一行就写「未发现错误」，然后说明这段代码为什么是对的——"
                  "严禁为凑数硬改（实测模型爱干这事：把 sorted 换成 max 只为显得改了东西）。",
        "prompt": "检查下面代码/配置，真有错才改：\n\n{text}",
        "max_tokens": 2500, "temp": 0.1,
        "model": "deepseek-v4.1-flash",
    },
    "commit": {
        "desc": "git 提交信息（Conventional Commits）",
        "system": "只输出一行提交信息，格式 type(scope): 描述，type 取 feat/fix/docs/refactor/chore/test。不超过 72 字符。",
        "prompt": "根据下面的改动生成提交信息：\n\n{text}",
        "max_tokens": 120, "temp": 0.2,
    },
    "rename": {
        "desc": "批量重命名方案（原名→新名 两列）",
        "system": "你是文件整理工。只输出「原名 => 新名」两列表格，不加解释。命名规则统一、无空格、保留扩展名。",
        "prompt": "给下面这批文件设计重命名方案：\n\n{text}",
        "max_tokens": 1200, "temp": 0.1,
    },
    "clean": {
        "desc": "文档清洗（合断行/去乱码/统一标点）",
        "system": "你是排版清洗工。只做机械修复：合并被硬换行截断的句子、删页眉页脚和乱码、统一中英文标点、修掉多余空格。绝不改写措辞、不增删内容。只输出清洗后的正文。",
        "prompt": "清洗下面的文档文本：\n\n{text}",
        "max_tokens": 3000, "temp": 0.1,
    },
    "outline": {
        "desc": "笔记→大纲（多级列表）",
        "system": "你是结构整理工。只输出多级大纲（用 - 和缩进），层级不超过 3 层，不添加原文没有的内容。",
        "prompt": "把下面笔记整理成大纲：\n\n{text}",
        "max_tokens": 1400, "temp": 0.2,
    },
    "title": {
        "desc": "起标题（给 8 个候选）",
        "system": "你是标题编辑。只输出 8 个候选标题，一行一个，不加序号和解释。",
        "prompt": "给下面内容起标题：\n\n{text}",
        "model": "qwen3.8-27b", "max_tokens": 400, "temp": 0.8,
    },
    "mail": {
        "desc": "邮件/通知草稿（可直接发）",
        "system": "你是行政助理。只输出邮件正文（含称呼和落款），语气得体不谄媚，不用「您好，见信如晤」这类空话。信息不足处用【待确认】。",
        "prompt": "按下面要求写一封邮件：\n\n{text}",
        "model": "qwen3.8-27b", "max_tokens": 1200, "temp": 0.5,
    },
    "qa": {
        "desc": "按材料出题（题干+答案）",
        "system": "你是出题人。按材料出 10 道题（6 选择 2 填空 2 简答），答案单列在末尾「## 答案」。题目只考材料里有的内容。",
        "prompt": "按下面材料出题：\n\n{text}",
        "max_tokens": 2200, "temp": 0.4,
    },
    "terms": {
        "desc": "术语表（术语|解释|是否必背）",
        "system": "你是学科助教。只输出三列表格：术语 | 一句话解释 | 必背/半背/不用背。解释要短，避免同义反复。",
        "prompt": "给下面内容里的术语建表：\n\n{text}",
        "max_tokens": 1600, "temp": 0.2,
    },
    "proof": {
        "desc": "校对（只列错处，不重写全文）",
        "system": "你是校对员。只输出「原文片段 => 改为 => 原因」三列，一行一处。不放心的不列。没有错就输出「未发现错误」。",
        "prompt": "校对下面文本：\n\n{text}",
        "max_tokens": 1400, "temp": 0.1,
    },
    "tex": {
        "desc": "公式/文字→LaTeX（分数用 \\dfrac 竖排，输出后正则强制兜底）",
        "system": "你是公式排版工。只输出 LaTeX 片段，不要 $ 包裹、不要解释。分式一律用 \\dfrac{}{}（禁止斜杠），根号用 \\sqrt{}，上下标用 ^{} _{}。",
        "prompt": "把下面内容转成 LaTeX 公式：\n\n{text}",
        "max_tokens": 800, "temp": 0.1,
        "post": "dfrac",          # 模型会在嵌套位置漏回 \frac，靠正则兜死
    },
    "table": {
        "desc": "文本→Markdown 表格",
        "system": "你是表格转换工。只输出 markdown 表格，表头自行归纳，列不重复，单元格内容不换行。",
        "prompt": "把下面内容转成 markdown 表格：\n\n{text}",
        "max_tokens": 1600, "temp": 0.1,
    },
    "diff": {
        "desc": "两段文本比对（增/删/改三栏，输入用 ==== 分隔）",
        "system": "你是比对工具。输入会被 ==== 分成两段（前=旧，后=新）。只输出三栏：新增 / 删除 / 修改（旧→新）。忽略纯格式差异。没有就写「无」。",
        "prompt": "比对下面两段文本的实质差异：\n\n{text}",
        "max_tokens": 1800, "temp": 0.1,
    },
    "plan": {
        "desc": "需求 → 分步执行清单（草稿，主模型验收）",
        "system": "你是执行规划员。把需求拆成可落地的步骤：每步「做什么 / 用什么命令或工具 / 产出什么」。步骤控制在 10 步内，标出哪些能并行。不确定处用【待确认】。只出清单，不执行。",
        "prompt": "把下面需求拆成分步执行清单：\n\n{text}",
        "max_tokens": 1600, "temp": 0.3,
    },
    "concept": {
        "desc": "概念通俗讲解（初稿，主模型补严谨）",
        "system": "你是讲题助教，面向零基础新手。先用大白话讲清「是什么、干嘛用、为什么」，再给 1 个生活化类比，最后 3 句话总结。遇到公式用 \\dfrac 竖排。不堆术语，术语要解释。只输出讲解。",
        "prompt": "用新手能听懂的方式讲解下面概念：\n\n{text}",
        "max_tokens": 1500, "temp": 0.5,
    },
    "brainstorm": {
        "desc": "点子/方案生成（给 N 个候选）",
        "system": "你是点子机器。只输出候选列表，每条一行「点子名：一句话说明」。尽量多样，别自我重复。数量由输入指定，默认 8 个。",
        "prompt": "围绕下面主题生成点子（默认 8 个，若输入指定数量则按指定）：\n\n{text}",
        "max_tokens": 1200, "temp": 0.9,
    },
    "rework": {
        "desc": "按反馈改稿（局部修订，不推翻）",
        "system": "你是改稿人。用户给「原文 + 修改要求」。只按要求改，别动没让改的部分，别加原文没有的事实。输出改后的完整版本，并在末尾用「## 改动」列 3 条内主要改动。",
        "prompt": "按下面的修改要求改稿：\n\n{text}",
        "model": "qwen3.8-27b", "max_tokens": 2000, "temp": 0.4,
    },
    "answer": {
        "desc": "通用问答初稿（出料不签字，主模型复核）",
        "system": "你是初稿员。先答要点，再给依据或推理，最后标出你不确定的点。不编造数字和引文，没把握的写【待核实】。回答要具体、可执行。",
        "prompt": "回答下面问题，给出初稿：\n\n{text}",
        "max_tokens": 1800, "temp": 0.3,
    },
}


def _force_dfrac(text: str) -> tuple[str, int]:
    r"""把 \frac 全部升成 \dfrac。用户铁律：所有分数必须竖排且用 \dfrac，
    实测 deepseek-v4-flash / qwen3.8-27b 会在嵌套位置偷偷退回 \frac（2026-12-07 bench），
    所以这一层不靠模型自觉，用正则兜死。返回 (新文本, 改动次数)。"""
    new, n = re.subn(r"\\frac(?![a-zA-Z])", r"\\dfrac", text)
    return new, n


def _post_process(name: str, text: str) -> str:
    """按任务类型做确定性修补，补模型守不住的硬约束。"""
    tpl = TASK_PRESETS.get(name) or {}
    if tpl.get("post") == "dfrac":
        text, n = _force_dfrac(text)
        if n:
            print(f"[fm] 后处理：{n} 处 \\frac 升为 \\dfrac（强制竖排）", file=sys.stderr)
        # 斜杠分数只警告不改，避免误伤 URL / 单位 / 日期
        slash = re.findall(r"(?<![\\\w/])\d*\s*[A-Za-z\u4e00-\u9fa5]+\s*/\s*[A-Za-z0-9\u4e00-\u9fa5]+", text)
        if slash:
            print(f"[fm] 警告：疑似斜杠分数 {slash[:3]}，请人工确认是否要改 \\dfrac", file=sys.stderr)
    return text


def run_task(name: str, text: str, model: str | None = None, provider: str | None = None,
             max_tokens: int | None = None, temperature: float | None = None,
             use_cache: bool = True) -> tuple[str, dict]:
    """执行一个预设任务；超长输入自动分块 → 分段跑 → 合并。"""
    tpl = TASK_PRESETS.get(name)
    if not tpl:
        raise SystemExit(f"未知任务 {name}；可用：{', '.join(TASK_PRESETS)}")

    keys = load_keys()
    # 分块阈值跟着"实际会接活的那个通道"走，别拿 bupt 的窗口去套智谱
    ctx_chars = 120_000
    try:
        _chain = resolve_chain(None, provider, keys)
    except SystemExit:
        _chain = []
    if _chain:
        ctx_chars = int(PROVIDERS.get(_chain[0][0], {}).get("ctx_chars") or ctx_chars)

    mt = max_tokens or tpl.get("max_tokens", 1500)
    tp = tpl.get("temp", 0.3) if temperature is None else temperature
    mdl = model or tpl.get("model")          # 预设指定的模型优先于自动链
    sysmsg = tpl.get("system")
    body = tpl["prompt"]

    if len(text) <= ctx_chars:
        out, meta = ask(body.replace("{text}", text), system=sysmsg, model=mdl,
                        provider=provider, max_tokens=mt, temperature=tp, use_cache=use_cache)
        return _post_process(name, out), meta

    # 超长：分块跑同一任务，再合并（合并只用摘要式提示，不再套原任务模板）
    chunks = chunk_text(text, size=int(ctx_chars * 0.8))
    print(f"[info] 输入 {len(text)} 字 > 阈值 {ctx_chars}，切 {len(chunks)} 块", file=sys.stderr)
    parts, last_meta = [], {}
    for i, ch in enumerate(chunks, 1):
        out, meta = ask(body.replace("{text}", ch), system=sysmsg, model=mdl,
                        provider=provider, max_tokens=mt, temperature=tp, use_cache=use_cache)
        parts.append(f"### 段{i}\n{out}")
        last_meta = meta
        print(f"[info] 块 {i}/{len(chunks)} via {meta['provider']}:{meta['model']} {meta['ms']}ms",
              file=sys.stderr)
    merged, meta = ask(
        "下面是对同一份长材料的各段处理结果。合并成一份，去重、按原顺序、不丢条目：\n\n"
        + "\n\n".join(parts),
        system="你是合并工人。只做去重与顺序整理，不新增内容，不改原意。输出简体中文。",
        model=mdl, provider=provider, max_tokens=max(mt, 2000), temperature=0.2,
        use_cache=use_cache)
    meta["chunks"] = len(chunks)
    return _post_process(name, merged), meta


# ---------------------------------------------------------------- 命令
def cmd_doctor(_args) -> int:
    keys = load_keys()
    print(f"配置目录: {ROOT}")
    print(f"Key 文件: {KEYS_PATH}  {'[存在]' if os.path.exists(KEYS_PATH) else '[未创建]'}")
    print()
    print(f"{'Provider':<12}{'Key':<6}{'HTTP':<6}默认模型 / 说明")
    print("-" * 78)
    order = CHAIN_ORDER + [n for n in PROVIDERS if n not in CHAIN_ORDER]
    for name in order:
        p = PROVIDERS[name]
        key = provider_key(name, keys)
        state = "有" if key else "无"
        conn = "?"
        try:
            req = urllib.request.Request(base_of(name, keys).rstrip("/") + p.get("models_path", "/models"),
                                         headers={"Authorization": f"Bearer {key or 'x'}"})
            with urllib.request.urlopen(req, timeout=8) as r:
                conn = f"{r.status}"
        except urllib.error.HTTPError as e:
            conn = f"{e.code}"
        except Exception:
            conn = "超时"
        eff = models_of(name, keys)[0]
        print(f"{name:<12}{state:<6}{conn:<6}{eff}")
        print(f"{'':<12}{'':<6}{'':<6}└ {p['note']}")
        if p.get("hint"):
            print(f"{'':<24}⚠ {p['hint']}")
    avail = available_providers(keys)
    print()
    print("当前可用调度链:", " → ".join(avail) if avail else "(空，需配 Key)")
    n = 0
    if os.path.exists(LOG_PATH):
        with open(LOG_PATH, "r", encoding="utf-8") as f:
            n = sum(1 for line in f if '"event": "ok"' in line)
    print(f"历史成功调用: {n} 次（这些活儿原本都在烧积分）")
    return 0


def cmd_models(_args) -> int:
    keys = load_keys()
    for name, p in PROVIDERS.items():
        mark = "*" if provider_key(name, keys) else " "
        print(f"{mark} {name:<12} {' / '.join(models_of(name, keys))}")
        print(f"    {p['note']}")
    print("\n* = 已配 Key / 可用")
    return 0


def cmd_ask(args) -> int:
    text, meta = ask(
        args.prompt, system=args.system, model=args.model, provider=args.provider,
        max_tokens=args.max_tokens, temperature=args.temperature,
        use_cache=not args.no_cache,
    )
    if args.json:
        print(json.dumps({"text": text, "meta": meta}, ensure_ascii=False, indent=2))
    else:
        print(text)
        print(f"\n[fm] {meta['provider']}:{meta['model']} | {meta['ms']}ms | "
              f"cached={meta['cached']} | failover={meta['failovers']}", file=sys.stderr)
    return 0


def cmd_sum(args) -> int:
    text = read_input(args.file, args.text)
    if not text.strip():
        raise SystemExit("没有输入内容：用 -f 文件 或 -t 文本")
    print(summarize(text, style=args.style, model=args.model, provider=args.provider))
    return 0


def cmd_draft(args) -> int:
    src = read_input(args.file, None)
    sysmsg = ("你是初稿撰写工。严格按用户要求输出成品文本，不要解释你在做什么，"
              "不要输出「好的」「以下是」这类开场白。信息不足处用「【待确认】」标出。")
    prompt = args.prompt if not src else f"{args.prompt}\n\n=== 素材 ===\n{src}"
    out, meta = ask(prompt, system=sysmsg, model=args.model, provider=args.provider,
                    max_tokens=args.max_tokens, temperature=args.temperature)
    print("<<<DRAFT-START 由免费模型产出，需主模型复核>>>")
    print(out)
    print("<<<DRAFT-END>>>")
    print(f"\n[fm] {meta['provider']}:{meta['model']} | {meta['ms']}ms", file=sys.stderr)
    return 0


def _read_task_input(args) -> str:
    if args.file:
        return read_input(args.file, None)
    if args.text:
        return args.text
    if not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


def cmd_task(args) -> int:
    name = args.name
    if name in ("list", "ls"):
        return cmd_tasks(args)
    text = _read_task_input(args)
    if not text.strip():
        raise SystemExit(f"没有输入：用 -f 文件 / -t 文本 / 管道喂 stdin；"
                         f"看全部任务：fm.py tasks")
    out, meta = run_task(name, text, model=args.model, provider=args.provider,
                         max_tokens=args.max_tokens, temperature=args.temperature,
                         use_cache=not args.no_cache)
    if args.out:
        dst = os.path.abspath(args.out)
        os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
        with open(dst, "w", encoding="utf-8") as f:
            f.write(out)
        print(f"[fm] 已写入 {dst}", file=sys.stderr)
    if args.json:
        print(json.dumps({"task": name, "text": out, "meta": meta}, ensure_ascii=False, indent=2))
    else:
        print(out)
        print(f"\n[fm] task={name} via {meta['provider']}:{meta['model']} | {meta['ms']}ms "
              f"| in={meta.get('prompt_tokens',0)} out={meta.get('completion_tokens',0)} "
              f"| cached={meta.get('cached')}", file=sys.stderr)
    return 0


def cmd_agent(args) -> int:
    """把任务派给免费模型，带本地工具跑多步。实现在 fm_agent.py。
    2026-12-07 实测北邮网关三个模型都支持 function calling（含并行、required、指定函数、回填）。"""
    import fm_agent
    if args.tools:
        for t in fm_agent.TOOLS:
            fn = t["function"]
            print(f"{fn['name']:<10}{fn['description'][:70]}")
        return 0
    if not args.task:
        raise SystemExit("没给任务：fm.py agent \"要它做什么\"")
    return fm_agent.run(args.task, args.model, args.provider, args.root,
                        args.max_steps, args.session, args.quiet)


def cmd_tasks(_args) -> int:
    keys = load_keys()
    avail = available_providers(keys)
    first = avail[0] if avail else ""
    print("可用任务（一条命令把杂活甩给 0 积分通道）\n")
    print(f"{'任务名':<12}{'实际走谁':<30}说明")
    print("-" * 100)
    for name, t in TASK_PRESETS.items():
        if t.get("model"):
            owner = "bupt" if t["model"] in PROVIDERS["bupt"]["models"] and provider_key("bupt", keys) else (first or "auto")
            mdl = f"{owner}:{t['model']}"
        elif first:
            mdl = f"{first}:{models_of(first, keys)[0]}"
        else:
            mdl = "auto（需配 Key）"
        print(f"{name:<12}{mdl:<30}{t['desc']}")
    print("\n用法：fm.py task <任务名> -f 文件    |    fm.py task <任务名> -t \"文本\"    |    管道喂 stdin")
    print("示例：fm.py task sum -f 论文.md      fm.py task json -f 清单.txt -o out.json")
    return 0


# ---------------------------------------------------------------- 会话层（多轮记忆）
# 2026-12-07 实测：模型本身多轮召回没问题（3 轮 / 20 轮 / 18 万 token 历史全准）。
# 断层是调度层造成的——每次 ask/task 都是新进程、只发单条消息，历史全丢。
# 这里把历史落到 ~/.freemind/sessions/<name>.json，跨进程、跨天续接。
SESS_DIR = os.path.join(ROOT, "sessions")
SESS_KEEP_MSGS = 10          # 压缩时保留最近 N 条消息（约 5 轮对话原文）


def _sess_path(name: str) -> str:
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in (name or "default"))
    return os.path.join(SESS_DIR, safe + ".json")


def sess_load(name: str) -> dict:
    p = _sess_path(name)
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            d.setdefault("turns", [])
            d.setdefault("facts", "")
            d.setdefault("name", name)
            return d
        except Exception:
            pass
    return {"name": name, "turns": [], "facts": "", "created": time.strftime("%Y-%m-%dT%H:%M:%S")}


def sess_save(name: str, data: dict) -> None:
    try:
        os.makedirs(SESS_DIR, exist_ok=True)
        data["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        tmp = _sess_path(name) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _sess_path(name))
    except Exception as e:
        print(f"[warn] 会话保存失败: {e}", file=sys.stderr)


def _est_tokens(text: str) -> int:
    """粗估 token：中日韩字符按 0.75，其余按 0.3。宁可高估，别撑爆窗口。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff" or ch in "，。；：！？（）【】「」")
    return int(cjk * 0.75 + (len(text) - cjk) * 0.3) + 1


def sess_tokens(data: dict) -> int:
    return _est_tokens(data.get("facts") or "") + sum(
        _est_tokens(t.get("content") or "") for t in data.get("turns", []))


def sess_compress(name: str, data: dict, model: str | None = None,
                  provider: str | None = None) -> dict:
    """把最老的对话压成一段事实清单并入 facts，只留最近 SESS_KEEP_MSGS 条消息原文。
    压缩本身也走免费模型（这活儿它很擅长），失败就原地不动，绝不丢历史。"""
    turns = data.get("turns", [])
    if len(turns) <= SESS_KEEP_MSGS:
        return data
    old = turns[:-SESS_KEEP_MSGS]
    keep = turns[-SESS_KEEP_MSGS:]
    transcript = "\n".join(f"{'我' if t['role']=='user' else 'AI'}：{t.get('content','')}" for t in old)
    prompt = ("下面是之前对话的片段。把它压成一份事实清单：只保留结论、决定、数字、"
              "命名、待办和用户明确的偏好；删掉寒暄和重复。用「- 」开头，不超过 20 条。\n\n"
              + (f"【已有记忆】\n{data['facts']}\n\n" if data.get("facts") else "")
              + transcript)
    try:
        out, _meta = ask(prompt,
                         system="你是记忆压缩器。只输出事实清单，不评论、不扩写、不编造。",
                         model=model, provider=provider, max_tokens=1200,
                         temperature=0.1, use_cache=False)
        data["facts"] = out.strip()
        data["turns"] = keep
        data["compressed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        print(f"[fm] 会话已压缩：{len(old)} 轮 → 记忆块 {len(out)} 字", file=sys.stderr)
    except Exception as e:
        print(f"[fm] 压缩失败（保留原文）: {e}", file=sys.stderr)
    return data


def sess_build_messages(data: dict, system: str | None) -> list:
    msgs = []
    facts = (data.get("facts") or "").strip()
    base = (system or "").strip()
    if base or facts:
        sys_content = base
        if facts:
            sys_content = (base + "\n\n" if base else "") + "【此前对话的记忆】\n" + facts
        msgs.append({"role": "system", "content": sys_content})
    for t in data.get("turns", []):
        if t.get("role") in ("user", "assistant") and t.get("content"):
            msgs.append({"role": t["role"], "content": t["content"]})
    return msgs


def chat_turn(name: str, user_text: str, system: str | None = None, model: str | None = None,
              provider: str | None = None, max_tokens: int = 1500,
              temperature: float = 0.4, compress: bool = True) -> tuple[str, dict, dict]:
    """带记忆的一轮对话：载入会话 → 必要时压缩 → 发请求 → 落盘。"""
    data = sess_load(name)
    keys = load_keys()
    # 窗口余量：按当前链首通道的 ctx_tokens 算，超过 55% 就先压缩
    ctx = 32_000
    try:
        chain = resolve_chain(None, provider, keys)
        if chain:
            ctx = int(PROVIDERS.get(chain[0][0], {}).get("ctx_tokens") or ctx)
    except SystemExit:
        pass
    if compress and sess_tokens(data) + _est_tokens(user_text) > ctx * 0.55:
        data = sess_compress(name, data, model=model, provider=provider)

    msgs = sess_build_messages(data, system)
    msgs.append({"role": "user", "content": user_text})
    out, meta = ask_raw(msgs, model=model, provider=provider,
                        max_tokens=max_tokens, temperature=temperature, use_cache=False)
    data["turns"].append({"role": "user", "content": user_text,
                          "ts": time.strftime("%H:%M:%S")})
    data["turns"].append({"role": "assistant", "content": out,
                          "ts": time.strftime("%H:%M:%S")})
    sess_save(name, data)
    return out, meta, data


def ask_raw(messages: list, model: str | None = None, provider: str | None = None,
            max_tokens: int = 1500, temperature: float = 0.4,
            use_cache: bool = False, timeout: int = 180) -> tuple[str, dict]:
    """直接发一组 messages（ask() 只接受单条 prompt，多轮必须走这里）。"""
    ensure_dirs()
    keys = load_keys()
    chain = resolve_chain(model, provider, keys)
    if not chain:
        raise SystemExit("没有任何可用 Provider，先跑 fm.py doctor")
    errors = []
    for pname, mname in chain:
        key = provider_key(pname, keys)
        if not key:
            continue
        ck = cache_key({"p": pname, "m": mname, "msgs": messages, "mt": max_tokens,
                        "t": temperature})
        if use_cache:
            hit = cache_get(ck)
            if hit:
                hit["meta"]["cached"] = True
                return hit["text"], hit["meta"]
        try:
            text, meta = chat_once(pname, mname, messages, key, max_tokens=max_tokens,
                                   temperature=temperature, timeout=timeout)
        except ProviderError as e:
            errors.append(f"{pname}:{mname} -> {e}")
            log_event({"event": "fail", "provider": pname, "model": mname, "err": str(e)[:200]})
            continue
        if use_cache:
            cache_put(ck, {"text": text, "meta": meta})
        log_event({"event": "ok", "provider": pname, "model": mname,
                   "pt": meta["prompt_tokens"], "ct": meta["completion_tokens"], "ms": meta["ms"],
                   "in_chars": sum(len(m.get("content") or "") for m in messages),
                   "out_chars": len(text)})
        meta["cached"] = False
        meta["failovers"] = len(errors)
        return text, meta
    raise SystemExit("全部 Provider 失败：\n  " + "\n  ".join(errors or ["无可用 Key"]))


def cmd_chat(args) -> int:
    """多轮会话：同一 -s 名字的调用共享历史，跨进程跨天续接。"""
    name = args.session or "default"

    if args.list:
        if not os.path.isdir(SESS_DIR):
            print("还没有会话。")
            return 0
        print(f"{'会话名':<20}{'轮数':<6}{'记忆块':<8}最后更新")
        print("-" * 70)
        for fn in sorted(os.listdir(SESS_DIR)):
            if not fn.endswith(".json"):
                continue
            try:
                d = sess_load(fn[:-5])
            except Exception:
                continue
            n = len(d.get("turns", [])) // 2
            print(f"{fn[:-5]:<20}{n:<6}{len(d.get('facts') or ''):<8}{d.get('updated','')}")
        return 0

    if args.reset:
        if os.path.exists(_sess_path(name)):
            os.remove(_sess_path(name))
        print(f"[fm] 会话 {name} 已清空", file=sys.stderr)
        if not args.prompt and not args.file:
            return 0

    if args.show_facts:
        d = sess_load(name)
        print(f"会话 {name}：{len(d.get('turns',[]))//2} 轮，估算 {sess_tokens(d)} token")
        print("\n【记忆块】\n" + (d.get("facts") or "（空，还没触发过压缩）"))
        if d.get("turns"):
            print("\n【最近对话】")
            for t in d.get("turns", [])[-6:]:
                print(f"  {'我' if t['role']=='user' else 'AI'}（{t.get('ts','')}）：{(t.get('content') or '')[:100]}")
        if not args.prompt and not args.file:
            return 0

    text = ""
    if args.file:
        text = read_input(args.file, None)
    if args.prompt:
        text = (args.prompt + "\n\n" + text) if text else args.prompt

    # 非交互单轮：给脚本/我调用用
    if text:
        system = args.system
        if args.task and args.task in TASK_PRESETS:
            system = TASK_PRESETS[args.task].get("system")
        out, meta, _data = chat_turn(
            name, text, system=system, model=args.model, provider=args.provider,
            max_tokens=args.max_tokens, temperature=args.temperature)
        print(out)
        print(f"\n[fm] chat:{name} via {meta['provider']}:{meta['model']} | {meta['ms']}ms "
              f"| in={meta.get('prompt_tokens',0)} out={meta.get('completion_tokens',0)}",
              file=sys.stderr)
        return 0

    # 交互式 REPL
    if not sys.stdin.isatty():
        data = sys.stdin.read()
        if not data.strip():
            raise SystemExit("没有输入：用 -p 文本 / -f 文件 / 交互终端")
        out, meta, _ = chat_turn(name, data, system=args.system, model=args.model,
                                 provider=args.provider, max_tokens=args.max_tokens,
                                 temperature=args.temperature)
        print(out)
        return 0

    d = sess_load(name)
    print(f"fm chat — 会话 [{name}]，已有 {len(d.get('turns',[]))//2} 轮，"
          f"记忆块 {len(d.get('facts') or '')} 字")
    print("直接打字=提问；/file 路径 读文件；/task 名字 用预设人设；/facts 看记忆；"
          "/model 模型 切换；/clear 清空；/exit 退出")
    model = args.model
    system = args.system
    while True:
        try:
            line = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line in ("/exit", "/quit", "exit", "quit"):
            break
        if line == "/clear":
            if os.path.exists(_sess_path(name)):
                os.remove(_sess_path(name))
            print("已清空")
            continue
        if line == "/facts":
            dd = sess_load(name)
            print(f"轮数 {len(dd.get('turns',[]))//2}，估算 {sess_tokens(dd)} token")
            print(dd.get("facts") or "（还没有压缩过的记忆块）")
            continue
        if line.startswith("/file "):
            p = line[6:].strip().strip('"')
            try:
                content = read_input(p, None)
            except Exception as e:
                print(f"读不了：{e}")
                continue
            q = input("针对这个文件问点什么（回车=摘要）> ").strip() or "摘要这个文件"
            out, meta, _ = chat_turn(name, q + "\n\n" + content, system=system, model=model,
                                     max_tokens=args.max_tokens, temperature=args.temperature)
            print(out)
            continue
        if line.startswith("/task "):
            tn = line[6:].strip()
            if tn not in TASK_PRESETS:
                print(f"没有这个任务：{tn}（fm.py tasks 看全表）")
                continue
            system = TASK_PRESETS[tn].get("system")
            print(f"人设已切到 [{tn}]：{TASK_PRESETS[tn]['desc']}")
            continue
        if line.startswith("/model "):
            model = line[7:].strip() or None
            print(f"模型 → {model or '自动链首选'}")
            continue
        try:
            out, meta, _ = chat_turn(name, line, system=system, model=model,
                                     provider=args.provider, max_tokens=args.max_tokens,
                                     temperature=args.temperature)
            print(out)
            print(f"[{meta['provider']}:{meta['model']} {meta['ms']}ms]", file=sys.stderr)
        except SystemExit as e:
            print(f"出错：{e}")
    print(f"会话已保存：{_sess_path(name)}")
    return 0


def _token_usage(provider: str) -> dict:
    """从 log.jsonl 累计某通道的 token，用于估算校内额度还剩多少。
    注意：网关流式调用不返回 usage（pt/ct=0），不计入，所以结果是下限。"""
    st = {"n": 0, "fail": 0, "pt": 0, "ct": 0, "today": [0, 0]}
    today = time.strftime("%Y-%m-%d")
    if not os.path.exists(LOG_PATH):
        return st
    with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("provider") != provider:
                continue
            if r.get("event") == "fail":
                st["fail"] += 1
                continue
            if r.get("event") != "ok":
                continue
            p, c = int(r.get("pt") or 0), int(r.get("ct") or 0)
            st["n"] += 1
            st["pt"] += p
            st["ct"] += c
            if (r.get("ts") or "")[:10] == today:
                st["today"][0] += 1
                st["today"][1] += p + c
    return st


def cmd_route(args) -> int:
    """看分派表：哪类活儿走谁、现在链路是谁、限速还有多少余量。"""
    keys = load_keys()
    avail = available_providers(keys)
    print("=== 当前调度链（第一个就是实际接活的） ===")
    for i, n in enumerate(avail, 1):
        p = PROVIDERS[n]
        print(f"  {i}. {n:<12}{models_of(n, keys)[0]:<24}{p.get('note','')[:60]}")
    if not avail:
        print("  (空，需要配 Key)")

    print("\n=== 校内通道余量（bupt） ===")
    if "bupt" in PROVIDERS:
        p = PROVIDERS["bupt"]
        used, rpm, free_in = rate_status("bupt")
        print(f"  限速        {rpm} 请求/分钟（实测硬上限）")
        print(f"  本进程已用  {used}/{rpm}")
        print(f"  回到可用    {f'{free_in:.0f}s 后' if free_in > 0 else '立即'}")
        print(f"  上下文窗口  {p.get('ctx_tokens')} token（≈{p.get('ctx_chars')} 汉字，超了自动分块）")
        print(f"  建议并发    {p.get('concurrency')}（batch -j 默认值）")

    print("\n=== 任务分派表 ===")
    by_model: dict[str, list[str]] = {}
    for name, t in TASK_PRESETS.items():
        by_model.setdefault(t.get("model") or "auto(链首)", []).append(name)
    for mdl, names in by_model.items():
        print(f"  {mdl:<22}{' '.join(names)}")
    print("\n  模型分工：deepseek-v4-flash=通用主力  qwen3.8-27b=中文文风  "
          "deepseek-v4.1-flash=要推理链")
    print("  不在表里的活儿（闲聊、写长文案、做决策、算数学）= 主模型自己干")

    u = _token_usage("bupt")
    if u["n"] or u["fail"]:
        total_tok = u["pt"] + u["ct"]
        used_pt = total_tok / 1_000_000
        print("\n=== 校内额度估算（按 1 点 / 百万 token 折算） ===")
        print(f"  调用        {u['n']} 次成功 / {u['fail']} 次失败")
        print(f"  累计 token  {total_tok:,}（in {u['pt']:,} / out {u['ct']:,}）")
        print(f"  折合点数    约 {used_pt:.2f} 点（1000 点额度 → 还剩 {max(0, 1000 - used_pt):.1f} 点）")
        print(f"  今天        {u['today'][0]} 次 / {u['today'][1]:,} token")
        print("  注：网关流式调用不返回 usage，未计入，实际略高；余额以平台页面为准")
    return 0


def _iter_items(args) -> list[tuple[str, str]]:
    """收集批量任务：返回 [(id, text)]。来源优先级：-f 清单 > -i 目录 > stdin。"""
    items: list[tuple[str, str]] = []
    exts = tuple(x.strip() for x in (args.ext or "").split(",") if x.strip()) or None

    if args.file:
        with open(args.file, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read().strip()
        if raw.startswith("[") or raw.startswith("{"):
            data = json.loads(raw if raw.startswith("[") else f"[{raw}]")
            for i, o in enumerate(data):
                items.append((str(o.get("id", i)), o.get("text") or o.get("content") or ""))
        else:  # 纯文本清单：每段用一行 "###" 分隔，或每行一个独立任务
            blocks = [b for b in raw.split("\n###") if b.strip()]
            if len(blocks) > 1:
                for i, b in enumerate(blocks):
                    items.append((f"item{i+1:03d}", b.strip()))
            else:
                for i, ln in enumerate([x for x in raw.splitlines() if x.strip()]):
                    items.append((f"line{i+1:03d}", ln.strip()))
        return items

    if args.input:
        base = os.path.abspath(args.input)
        for root, _dirs, files in os.walk(base):
            for fn in sorted(files):
                if exts and not fn.lower().endswith(exts):
                    continue
                p = os.path.join(root, fn)
                rel = os.path.relpath(p, base).replace("\\", "/")
                try:
                    with open(p, "r", encoding="utf-8", errors="replace") as f:
                        items.append((rel, f.read()))
                except Exception as e:
                    print(f"[fm] 跳过 {rel}: {e}", file=sys.stderr)
        return items

    raw = sys.stdin.read().strip()
    if not raw:
        return []
    for i, ln in enumerate([x for x in raw.splitlines() if x.strip()]):
        try:
            o = json.loads(ln)
            items.append((str(o.get("id", i)), o.get("text") or o.get("content") or ""))
        except Exception:
            items.append((f"stdin{i+1:03d}", ln))
    return items


def cmd_batch(args) -> int:
    """批量跑同一套指令。-j 并行（bupt 实测可 6 路并发），断点续跑，逐条落盘。
    速率由 rate_wait 统一排队，不会撞 30 req/min 的 429。"""
    items = _iter_items(args)
    if not items:
        raise SystemExit("没有批量任务：用 -i 目录 / -f 清单 / stdin(每行 json) 提供输入")
    if args.limit:
        items = items[:args.limit]

    out_dir = os.path.abspath(args.out or os.path.join(os.getcwd(), "fm_batch_out"))
    os.makedirs(out_dir, exist_ok=True)
    prog_path = os.path.join(out_dir, "_progress.jsonl")

    tpl = args.task
    if "{text}" not in tpl:
        tpl = tpl + "\n\n{text}"

    lock = threading.Lock()
    stop = threading.Event()
    st = {"ok": 0, "skip": 0, "fail": 0, "tin": 0, "tout": 0, "done": 0}
    streak = {"n": 0}
    t0 = time.time()
    total = len(items)

    def work(pair):
        idx, (iid, text) = pair
        if stop.is_set():
            return
        safe = iid.replace("/", "_").replace("\\", "_")
        dst = os.path.join(out_dir, safe + ("" if safe.endswith(".txt") else ".txt"))
        if os.path.exists(dst) and not args.force and os.path.getsize(dst) > 0:
            with lock:
                st["skip"] += 1
                st["done"] += 1
            print(f"[{idx}/{total}] skip {iid}", file=sys.stderr)
            return
        if not (text or "").strip():
            with lock:
                st["fail"] += 1
                st["done"] += 1
            return
        prompt = tpl.replace("{text}", text) if args.raw else tpl.replace("{text}", text[:args.max_chars])
        try:
            res, meta = ask(prompt, system=args.system, model=args.model, provider=args.provider,
                            max_tokens=args.max_tokens, temperature=args.temperature,
                            use_cache=not args.no_cache)
            with open(dst, "w", encoding="utf-8") as f:
                f.write(res)
            with lock:
                st["ok"] += 1
                st["done"] += 1
                st["tin"] += meta.get("prompt_tokens", 0)
                st["tout"] += meta.get("completion_tokens", 0)
                streak["n"] = 0
                with open(prog_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"id": iid, "ok": True, "out": dst,
                                        "provider": meta["provider"], "ms": meta["ms"]},
                                       ensure_ascii=False) + "\n")
            print(f"[{idx}/{total}] ok   {iid}  ({meta['provider']} {meta['ms']}ms)", file=sys.stderr)
        except (SystemExit, Exception) as e:
            with lock:
                st["fail"] += 1
                st["done"] += 1
                streak["n"] += 1
                n_streak = streak["n"]
                with open(prog_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"id": iid, "ok": False, "err": str(e)[:200]},
                                       ensure_ascii=False) + "\n")
            print(f"[{idx}/{total}] FAIL {iid}  {e}", file=sys.stderr)
            if n_streak >= args.abort_after:
                print(f"[fm] 连续失败 {n_streak} 次，停止提交剩余任务", file=sys.stderr)
                stop.set()
        if args.sleep > 0:
            time.sleep(args.sleep)

    jobs = int(args.jobs or 0)
    if jobs <= 0:
        # 自动并行度：按链首 provider 的声明值（bupt 实测 6 路稳、16 路也行但会顶到 30/min）
        _keys = load_keys()
        _first = args.provider if args.provider else next(iter(available_providers(_keys)), "")
        jobs = int(PROVIDERS.get(_first, {}).get("concurrency") or 1)
    jobs = max(1, min(jobs, total))
    if jobs == 1:
        for p in list(enumerate(items, 1)):
            work(p)
    else:
        import concurrent.futures as cf
        with cf.ThreadPoolExecutor(max_workers=jobs) as ex:
            list(ex.map(work, list(enumerate(items, 1))))

    dur = time.time() - t0
    print(json.dumps({
        "total": total, "ok": st["ok"], "skipped": st["skip"], "failed": st["fail"],
        "jobs": jobs, "out_dir": out_dir,
        "tokens_in": st["tin"], "tokens_out": st["tout"],
        "seconds": round(dur, 1),
        "per_minute": round(st["ok"] / (dur / 60), 1) if dur > 0 else 0,
        "cost": "0 积分",
    }, ensure_ascii=False, indent=2))
    return 0 if st["fail"] == 0 else 2


def cmd_selftest(_args) -> int:
    """起一个本地假 OpenAI 服务端，验证 路由/缓存/降级/分块 全链路。"""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    hits = {"n": 0}
    state = {"fail_mock1": False}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            ln = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(ln) or b"{}")
            hits["n"] += 1
            if self.headers.get("Authorization", "").endswith("BADKEY") or (state["fail_mock1"] and body.get("model") == "mock-1"):
                self.send_response(429)
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"rate limit"}}')
                return
            out = json.dumps({
                "model": body.get("model", "mock"),
                "choices": [{"message": {"role": "assistant",
                                         "content": f"MOCK-OK len={len(json.dumps(body))}"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(out)

    srv = HTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    PROVIDERS["mock"] = {"base": f"http://127.0.0.1:{port}/v1", "models": ["mock-1", "mock-2"],
                         "env": ["FM_MOCK_KEY"], "note": "selftest", "free": True,
                         "optional_key": True}
    os.environ["FM_MOCK_KEY"] = "ok"

    ok = True

    # 1 基本调用
    t, m = ask("ping", provider="mock", use_cache=False)
    print(f"[1] 基本调用: {t}  via {m['provider']} -> {'PASS' if t.startswith('MOCK-OK') else 'FAIL'}")
    ok &= t.startswith("MOCK-OK")

    # 2 缓存
    ask("ping", provider="mock", use_cache=True)
    before = hits["n"]
    t2, m2 = ask("ping", provider="mock", use_cache=True)
    cached_ok = hits["n"] == before and m2["cached"] is True
    print(f"[2] 缓存命中: cached={m2['cached']} 未重复请求={hits['n'] == before} -> {'PASS' if cached_ok else 'FAIL'}")
    ok &= cached_ok

    # 3 降级：mock-1 返回 429，应自动切到 mock-2
    state["fail_mock1"] = True
    t3, m3 = ask("failover", provider="mock", use_cache=False)
    print(f"[3] 降级重试: {m3['provider']}:{m3['model']} failover={m3['failovers']} -> {'PASS' if m3['failovers'] >= 1 else 'FAIL'}")
    ok &= m3["failovers"] >= 1
    state["fail_mock1"] = False

    # 4 分块摘要
    long_text = ("工科数学分析 极限 连续性 一致连续 可积 级数 收敛 " * 900)
    chunks = chunk_text(long_text, 6000)
    print(f"[4] 分块: {len(long_text)} 字 -> {len(chunks)} 块 -> {'PASS' if len(chunks) > 1 else 'FAIL'}")
    ok &= len(chunks) > 1

    srv.shutdown()
    print("\n=== SELFTEST", "PASS" if ok else "FAIL", "===")
    return 0 if ok else 1


def cmd_stats(_args) -> int:
    """统计省了多少：区分真实调用与自测噪声。"""
    ensure_dirs()
    if not os.path.exists(LOG_PATH):
        print("还没有调用记录。")
        return 0
    rows = [json.loads(l) for l in open(LOG_PATH, encoding="utf-8") if l.strip()]

    def is_selftest(r):
        return r.get("provider") == "mock"

    ok = [r for r in rows if r.get("event") == "ok" and not is_selftest(r)]
    ok_self = [r for r in rows if r.get("event") == "ok" and is_selftest(r)]
    fail = [r for r in rows if r.get("event") == "fail" and not is_selftest(r)]

    pt = sum(int(r.get("pt") or 0) for r in ok)
    ct = sum(int(r.get("ct") or 0) for r in ok)
    in_chars = sum(int(r.get("in_chars") or 0) for r in ok)

    cache_files = len(os.listdir(CACHE_DIR)) if os.path.isdir(CACHE_DIR) else 0

    print("=== fm 省积分统计 ===")
    if ok:
        print(f"时间范围      {ok[0]['ts'][:10]} ~ {ok[-1]['ts'][:10]}")
    print(f"真实调用      {len(ok)} 次      （自测噪声 {len(ok_self)} 次已剔除）")
    print(f"失败/降级     {len(fail)} 次")
    print(f"输入 token    {pt}")
    print(f"输出 token    {ct}")
    print(f"合计 token    {pt + ct}")
    if in_chars:
        print(f"处理原文      {in_chars} 字（≈ {in_chars} token 量级）")
    print(f"缓存条目      {cache_files} 个（重复请求可直接命中，不再调用）")

    if ok:
        print("\n--- 明细 ---")
        cnt = {}
        for r in ok:
            k = f"{r['provider']}:{r['model']}"
            c = cnt.setdefault(k, {"n": 0, "pt": 0, "ct": 0})
            c["n"] += 1
            c["pt"] += int(r.get("pt") or 0)
            c["ct"] += int(r.get("ct") or 0)
        for k, c in sorted(cnt.items(), key=lambda x: -x[1]["n"]):
            print(f"  {k:<28} {c['n']} 次   in={c['pt']:<7} out={c['ct']}")

        print("\n--- 最近 7 天 ---")
        by_day: dict[str, dict] = {}
        for r in ok:
            d = (r.get("ts") or "")[:10]
            c = by_day.setdefault(d, {"n": 0, "pt": 0, "ct": 0})
            c["n"] += 1
            c["pt"] += int(r.get("pt") or 0)
            c["ct"] += int(r.get("ct") or 0)
        for d in sorted(by_day)[-7:]:
            c = by_day[d]
            bar = "█" * min(40, max(1, c["n"] // 2))
            print(f"  {d}  {c['n']:>4} 次  in={c['pt']:<7} {bar}")

        today = time.strftime("%Y-%m-%d")
        t = by_day.get(today)
        print(f"\n今天 {today}: {t['n'] if t else 0} 次调用，"
              f"{int(t['pt']) + int(t['ct']) if t else 0} token，全部 0 积分")

    print("\n注：token 数由各平台返回的 usage 统计，非估算。")
    print("    这些 token 全部走免费额度，0 积分；同样的量走主模型才会计费。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="fm", description="零成本模型调度器（免费模型跑杂活）")
    sub = ap.add_subparsers(dest="cmd")

    a = sub.add_parser("ask", help="单轮提问")
    a.add_argument("prompt")
    a.add_argument("-s", "--system")
    a.add_argument("-m", "--model")
    a.add_argument("-p", "--provider")
    a.add_argument("--max-tokens", type=int, default=1024)
    a.add_argument("--temperature", type=float, default=0.3)
    a.add_argument("--json", action="store_true")
    a.add_argument("--no-cache", action="store_true")
    a.set_defaults(func=cmd_ask)

    s = sub.add_parser("sum", help="长文摘要（自动分块）")
    s.add_argument("-f", "--file")
    s.add_argument("-t", "--text")
    s.add_argument("--style", default="要点式")
    s.add_argument("-m", "--model")
    s.add_argument("-p", "--provider")
    s.set_defaults(func=cmd_sum)

    d = sub.add_parser("draft", help="出初稿，交给主模型复核")
    d.add_argument("prompt")
    d.add_argument("-f", "--file")
    d.add_argument("-m", "--model")
    d.add_argument("-p", "--provider")
    d.add_argument("--max-tokens", type=int, default=2000)
    d.add_argument("--temperature", type=float, default=0.6)
    d.set_defaults(func=cmd_draft)

    t = sub.add_parser("task", help="跑一个预设任务（共 26 种，看 tasks 命令）")
    t.add_argument("name", help="任务名；list 列出全部")
    t.add_argument("-f", "--file")
    t.add_argument("-t", "--text")
    t.add_argument("-o", "--out", help="写入文件")
    t.add_argument("-m", "--model")
    t.add_argument("-p", "--provider")
    t.add_argument("--max-tokens", type=int)
    t.add_argument("--temperature", type=float)
    t.add_argument("--json", action="store_true")
    t.add_argument("--no-cache", action="store_true")
    t.set_defaults(func=cmd_task)

    b = sub.add_parser("batch", help="批量跑同一套指令（并行限速/断点续跑/逐条落盘）")
    b.add_argument("-t", "--task", required=True, help='指令模板，用 {text} 占位')
    b.add_argument("-i", "--input", help="输入目录（递归读文件）")
    b.add_argument("-f", "--file", help="清单文件：json 数组 / 每行 json / ### 分隔的文本")
    b.add_argument("-o", "--out", help="输出目录（默认 ./fm_batch_out）")
    b.add_argument("-j", "--jobs", type=int, default=0,
                   help="并行度；0=自动（bupt 6 路）。速率仍受 30/min 排队约束")
    b.add_argument("-e", "--ext", default=".txt,.md,.csv,.json,.log,.html",
                   help="目录模式下只读这些后缀，逗号分隔；传空串读全部")
    b.add_argument("-s", "--system")
    b.add_argument("-m", "--model")
    b.add_argument("-p", "--provider")
    b.add_argument("--max-tokens", type=int, default=1024)
    b.add_argument("--max-chars", type=int, default=12000, help="单条文本截断长度")
    b.add_argument("--temperature", type=float, default=0.3)
    b.add_argument("--sleep", type=float, default=0.0, help="每条之间额外间隔秒数（默认 0）")
    b.add_argument("--limit", type=int, help="只跑前 N 条，试水用")
    b.add_argument("--abort-after", type=int, default=3, help="连续失败几次后停止提交")
    b.add_argument("--raw", action="store_true", help="不截断原文")
    b.add_argument("--force", action="store_true", help="覆盖已有结果")
    b.add_argument("--no-cache", action="store_true")
    b.set_defaults(func=cmd_batch)

    c = sub.add_parser("chat", help="多轮会话（同一 -s 共享历史，跨进程续接）")
    c.add_argument("-s", "--session", default="default", help="会话名，默认 default")
    c.add_argument("-p", "--prompt", help="这一轮说的话；不给且是终端则进交互模式")
    c.add_argument("-f", "--file", help="把文件内容附在这一轮")
    c.add_argument("-t", "--task", help="用某个预设任务的 system 人设（fm.py tasks 看全表）")
    c.add_argument("--system", help="自定义 system 人设")
    c.add_argument("-m", "--model")
    c.add_argument("--provider")
    c.add_argument("--max-tokens", type=int, default=1500)
    c.add_argument("--temperature", type=float, default=0.4)
    c.add_argument("--facts", dest="show_facts", action="store_true", help="打印记忆块与最近对话")
    c.add_argument("--reset", action="store_true", help="清空该会话")
    c.add_argument("--list", action="store_true", help="列出全部会话")
    c.set_defaults(func=cmd_chat)

    sub.add_parser("tasks", help="列出全部预设任务").set_defaults(func=cmd_tasks)

    ag = sub.add_parser("agent", help="派活给免费模型，带本地工具跑多步（读/写/搜/python/网页/算数）")
    ag.add_argument("task", nargs="?", help="用自然语言说要做的事")
    ag.add_argument("-m", "--model", default="deepseek-v4.1-flash",
                    help="默认 deepseek-v4.1-flash（多步任务最稳）")
    ag.add_argument("-p", "--provider", default="bupt")
    ag.add_argument("-r", "--root", default=os.getcwd(),
                    help="沙箱根目录，所有文件操作限制在此目录内")
    ag.add_argument("-s", "--session", help="会话名，结论会并进 facts 供下次续接")
    ag.add_argument("--max-steps", type=int, default=10)
    ag.add_argument("-q", "--quiet", action="store_true", help="不打印每步 trace")
    ag.add_argument("--tools", action="store_true", help="只打印工具清单")
    ag.set_defaults(func=cmd_agent)
    sub.add_parser("route", help="看分派表 / 链路 / 限速余量").set_defaults(func=cmd_route)
    sub.add_parser("doctor", help="体检").set_defaults(func=cmd_doctor)
    sub.add_parser("stats", help="看省了多少").set_defaults(func=cmd_stats)
    sub.add_parser("models", help="列出模型").set_defaults(func=cmd_models)
    sub.add_parser("selftest", help="全链路自测").set_defaults(func=cmd_selftest)

    args = ap.parse_args()
    if not getattr(args, "func", None):
        ap.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
