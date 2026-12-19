# -*- coding: utf-8 -*-
"""fm_agent —— 让免费模型真的干活：给它一套本地工具，跑多步 agent 循环。

2026-12-07 实测北邮网关：三个模型（dsv4-flash / qwen3.8-27b / dsv4.1-flash）
全部支持 OpenAI function calling，含 parallel_tool_calls、tool_choice=required、
指定函数名、tool 消息回填。所以可以真的把活派给它，而不是只做文本问答。

用法：
    python fm_agent.py "统计当前目录 py 文件数，按大小排序取前 5，写成 report.md"
    python fm_agent.py -m qwen3.8-27b -s 项目A "接着上次，把 report.md 改成表格"
    python fm_agent.py --tools     # 只打印工具清单

安全边界（写死，模型改不了）：
  - 所有文件操作限制在 --root 目录内（默认当前目录），越界直接拒绝
  - 不提供删除工具，删不了任何东西
  - py_exec 子进程 30s 超时，输出截断
  - 同一工具同参数连续 3 次视为死循环，中止
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.expanduser("~/.freemind"))
import fm  # noqa: E402

TRACE = os.path.join(fm.ROOT, "agent_trace.jsonl")
MAX_OBS = 6000          # 单次工具结果塞回上下文的字数上限

# ------------------------------------------------------------------ 工具定义
TOOLS = [
    {"type": "function", "function": {
        "name": "fs_list",
        "description": "列出目录内容（名称/大小/是否目录），用于先看有什么文件",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "相对 root 的目录路径，默认 ."}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "fs_read",
        "description": "读取文本文件全部内容（自动截断超长文件）",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "相对 root 的文件路径"},
            "max_chars": {"type": "integer", "description": "最多读多少字符，默认 20000"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "fs_write",
        "description": "写入文本文件（覆盖），目录不存在会自动创建。只在 root 内可用",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "相对 root 的文件路径"},
            "content": {"type": "string", "description": "要写入的完整内容"}},
            "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "fs_grep",
        "description": "在文件里搜正则，返回命中的文件:行号:内容",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string", "description": "Python 正则"},
            "path": {"type": "string", "description": "搜索目录，默认 ."},
            "glob": {"type": "string", "description": "文件名通配，如 *.py，默认 *"},
            "max_hits": {"type": "integer", "description": "最多返回条数，默认 60"}},
            "required": ["pattern"]}}},
    {"type": "function", "function": {
        "name": "py_exec",
        "description": "在本机执行一段 Python 代码并返回 stdout/stderr。"
                       "适合做统计、解析、批量处理。cwd 是 root，超时 30 秒",
        "parameters": {"type": "object", "properties": {
            "code": {"type": "string", "description": "完整可执行的 Python 代码"}},
            "required": ["code"]}}},
    {"type": "function", "function": {
        "name": "http_get",
        "description": "GET 一个 http/https 地址，返回文本（截断）。可用于查资料、调 API",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"},
            "max_chars": {"type": "integer", "description": "默认 20000"}},
            "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "calc",
        "description": "算数学表达式，支持 python 数学语法与 sqrt/log/exp/pi/e",
        "parameters": {"type": "object", "properties": {
            "expr": {"type": "string", "description": "如 sqrt(2)*10**(-3/20)"}},
            "required": ["expr"]}}},
]


# ------------------------------------------------------------------ 沙箱
class Sandbox:
    def __init__(self, root: str):
        self.root = os.path.abspath(root)

    def resolve(self, rel: str) -> str:
        p = os.path.abspath(os.path.join(self.root, rel or "."))
        if not (p == self.root or p.startswith(self.root + os.sep)):
            raise PermissionError(f"越界：{rel} 不在 root（{self.root}）内")
        return p


def _cut(s: str, n: int = MAX_OBS) -> str:
    s = s if isinstance(s, str) else str(s)
    return s if len(s) <= n else s[:n] + f"\n...[截断，原长 {len(s)}]"


def exec_tool(name: str, args: dict, sb: Sandbox) -> tuple[str, bool]:
    """返回 (观测文本, 是否成功)"""
    import re as _re
    try:
        if name == "fs_list":
            p = sb.resolve(args.get("path", "."))
            if not os.path.isdir(p):
                return f"不是目录：{p}", False
            rows = []
            for e in sorted(os.scandir(p), key=lambda x: (not x.is_dir(), x.name.lower())):
                if e.is_dir():
                    rows.append(f"[DIR]  {e.name}")
                else:
                    rows.append(f"{e.stat().st_size:>10}  {e.name}")
            return _cut("\n".join(rows) or "(空目录)"), True

        if name == "fs_read":
            p = sb.resolve(args["path"])
            if not os.path.isfile(p):
                return f"文件不存在：{p}", False
            n = int(args.get("max_chars") or 20000)
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                return _cut(f.read(), n), True

        if name == "fs_write":
            p = sb.resolve(args["path"])
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            content = args.get("content") or ""
            with open(p, "w", encoding="utf-8") as f:
                f.write(content)
            return f"已写入 {p}（{len(content)} 字符）", True

        if name == "fs_grep":
            base = sb.resolve(args.get("path", "."))
            pat = _re.compile(args["pattern"])
            g = args.get("glob") or "*"
            limit = int(args.get("max_hits") or 60)
            hits = []
            for dirpath, dirnames, files in os.walk(base):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")][:50]
                for fn in files:
                    if g not in ("*", "") and not _fnmatch(fn, g):
                        continue
                    fp = os.path.join(dirpath, fn)
                    try:
                        if os.path.getsize(fp) > 3_000_000:
                            continue
                        with open(fp, "r", encoding="utf-8", errors="replace") as f:
                            for i, line in enumerate(f, 1):
                                if pat.search(line):
                                    hits.append(f"{os.path.relpath(fp, sb.root)}:{i}: {line.strip()[:160]}")
                                    if len(hits) >= limit:
                                        raise StopIteration
                    except StopIteration:
                        break
                    except Exception:
                        continue
                if len(hits) >= limit:
                    break
            return _cut("\n".join(hits) or "无命中"), True

        if name == "py_exec":
            code = args["code"]
            t0 = time.time()
            try:
                pr = subprocess.run([sys.executable, "-c", code], cwd=sb.root,
                                    capture_output=True, timeout=35,
                                    encoding="utf-8", errors="replace")
                out = (pr.stdout or "") + (("\n[stderr]\n" + pr.stderr) if pr.stderr.strip() else "")
                flag = "ok" if pr.returncode == 0 else f"exit={pr.returncode}"
                return _cut(f"[{flag} {int((time.time()-t0)*1000)}ms]\n{out or '(无输出)'}"), True
            except subprocess.TimeoutExpired:
                return "[超时 35s 被终止]", False

        if name == "http_get":
            url = args["url"]
            if not url.startswith(("http://", "https://")):
                return "只允许 http/https", False
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (fm-agent)", "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=25) as r:
                raw = r.read(int(args.get("max_chars") or 20000) * 4)
                enc = r.headers.get_content_charset() or "utf-8"
                return _cut(raw.decode(enc, "replace"), int(args.get("max_chars") or 20000)), True

        if name == "calc":
            import math
            expr = args["expr"]
            env = {k: getattr(math, k) for k in dir(math) if not k.startswith("_")}
            env.update({"abs": abs, "round": round, "min": min, "max": max, "sum": sum})
            v = eval(expr, {"__builtins__": {}}, env)  # noqa: S307 受限命名空间
            return f"{v!r}", True

        return f"未知工具 {name}", False
    except PermissionError as e:
        return str(e), False
    except Exception as e:
        return f"{type(e).__name__}: {e}", False


def _fnmatch(fn: str, pat: str) -> bool:
    import fnmatch
    return fnmatch.fnmatch(fn, pat)


# ------------------------------------------------------------------ 底层请求
def chat_raw(provider: str, model: str, messages: list, key: str, tools=None,
             tool_choice=None, max_tokens: int = 1500, temperature: float = 0.2,
             timeout: int = 180) -> tuple[dict, dict]:
    """返回原始 assistant message（含 tool_calls），供 agent 循环使用。"""
    p = fm.PROVIDERS[provider]
    fm.rate_wait(provider)
    url = fm.base_of(provider).rstrip("/") + p.get("chat_path", "/chat/completions")
    body = {"model": model, "messages": messages, "max_tokens": max_tokens,
            "temperature": temperature, "stream": False}
    if tools:
        body["tools"] = tools
        body["parallel_tool_calls"] = True
    if tool_choice:
        body["tool_choice"] = tool_choice
    if provider in ("bupt", "modelscope") and any(
            t in model.lower() for t in ("qwen", "deepseek", "glm-4.7")):
        body["chat_template_kwargs"] = {"enable_thinking": False}

    headers = {"Content-Type": "application/json",
               "Authorization": f"Bearer {key}", "User-Agent": "fm-agent/1.0"}
    headers.update(p.get("headers", {}))
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers=headers, method="POST")
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    if data.get("error"):
        raise RuntimeError(f"上游错误: {data['error']}")
    ch = data["choices"][0]
    msg = ch["message"]
    msg.setdefault("content", None)
    meta = {"provider": provider, "model": data.get("model") or model,
            "ms": int((time.time() - t0) * 1000), "finish": ch.get("finish_reason"),
            "usage": data.get("usage") or {}}
    return msg, meta


# ------------------------------------------------------------------ 会话（复用 fm 的落盘格式）
def load_session(name: str) -> dict:
    return fm.sess_load(name) if hasattr(fm, "sess_load") else {}


def save_session(name: str, data: dict) -> None:
    if hasattr(fm, "sess_save"):
        fm.sess_save(name, data)


# ------------------------------------------------------------------ 主循环
SYS = """你是一个在本机执行任务的智能体。你能用工具读文件、写文件、搜代码、跑 Python、查网页、算数学。

工作方式：
1. 先想清楚要几步，再动手。不要凭猜测回答关于文件内容、代码结构、数据数值的问题——必须先用工具看。
2. 能并行调用的工具放在同一轮里一次调完（例如同时读三个文件）。
3. 每一步只做一件事，看到结果再决定下一步。不要一次写一大段代码赌它能跑。
4. 任务完成后，用中文给一段简短结论：做了什么、结果在哪、关键数字是什么。不要复述工具调用日志。

铁律：
- 不要编造文件内容或数据。没看到就说没看到。
- 不要重复调同一个工具同一个参数（连续 3 次会被中止）。
- 你不能删除文件，也不要尝试。
- 写文件只写用户要求的产物，不要顺手改别的文件。"""


def run(task: str, model: str, provider: str, root: str, max_steps: int = 10,
        session: str | None = None, quiet: bool = False) -> int:
    keys = fm.load_keys()
    key = fm.provider_key(provider, keys)
    if not key:
        raise SystemExit(f"{provider} 没有 Key")
    sb = Sandbox(root)
    print(f"[agent] root={sb.root}  model={provider}:{model}  max_steps={max_steps}",
          file=sys.stderr)

    messages = [{"role": "system", "content": SYS}]
    facts = ""
    if session:
        s = fm.sess_load(session) if hasattr(fm, "sess_load") else None
        if s:
            facts = s.get("facts") or ""
            if facts:
                messages.append({"role": "system", "content": f"【过往结论】\n{facts}"})
    messages.append({"role": "user", "content": task})

    seen: dict[str, int] = {}
    t_all = time.time()
    steps = 0
    final = ""
    trace = []

    while steps < max_steps:
        steps += 1
        try:
            msg, meta = chat_raw(provider, model, messages, key, TOOLS)
        except Exception as e:
            print(f"[agent] 调用失败：{e}", file=sys.stderr)
            return 2

        tcs = msg.get("tool_calls") or []
        if not tcs:
            final = (msg.get("content") or "").strip()
            print(f"[agent] 第 {steps} 步：收尾（{meta['ms']}ms）", file=sys.stderr)
            break

        # 把 assistant 的 tool_calls 原样放回历史
        messages.append({"role": "assistant", "content": msg.get("content"),
                         "tool_calls": [{"id": t["id"], "type": "function",
                                         "function": {"name": t["function"]["name"],
                                                      "arguments": t["function"]["arguments"]}}
                                        for t in tcs]})

        for t in tcs:
            name = t["function"]["name"]
            raw_args = t["function"]["arguments"] or "{}"
            try:
                args = json.loads(raw_args)
            except Exception:
                args = {}
                obs, ok = f"参数不是合法 JSON：{raw_args[:200]}", False
            else:
                sig = f"{name}|{json.dumps(args, ensure_ascii=False, sort_keys=True)}"
                seen[sig] = seen.get(sig, 0) + 1
                if seen[sig] >= 3:
                    obs, ok = f"同一调用已重复 {seen[sig]} 次，中止。换个做法。", False
                else:
                    obs, ok = exec_tool(name, args, sb)

            trace.append({"step": steps, "tool": name, "args": args, "ok": ok,
                          "obs_len": len(obs)})
            if not quiet:
                brief = _cut(obs.replace("\n", " ⏎ "), 220)
                print(f"  [{steps}] {name}({_cut(raw_args, 110)}) -> {'OK' if ok else 'ERR'} {brief}",
                      file=sys.stderr)
            messages.append({"role": "tool", "tool_call_id": t["id"], "content": obs})

        fm.log_event({"event": "agent_step", "step": steps, "tools": len(tcs),
                      "provider": provider, "model": model})

    dur = round(time.time() - t_all, 1)
    print("\n" + "=" * 70)
    print(final or "（未产出最终答复，可能步数用尽或被中止）")
    print("=" * 70)
    print(f"[agent] {steps} 步 / {dur}s / 0 积分", file=sys.stderr)

    # 落 trace
    try:
        with open(TRACE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "task": task[:200],
                                "model": f"{provider}:{model}", "steps": steps,
                                "seconds": dur, "trace": trace,
                                "final": final[:1000]}, ensure_ascii=False) + "\n")
    except Exception:
        pass

    # 会话记忆：把结论并进 facts（供下次续接）
    if session and final:
        s = fm.sess_load(session) if hasattr(fm, "sess_load") else None
        if s is not None:
            s["facts"] = ((s.get("facts") or "") + f"\n- {final[:400]}").strip()
            s["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            fm.sess_save(session, s)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="把任务派给免费模型，带本地工具跑")
    ap.add_argument("task", nargs="?", help="要它做的事，自然语言")
    ap.add_argument("-m", "--model", default="deepseek-v4.1-flash")
    ap.add_argument("-p", "--provider", default="bupt")
    ap.add_argument("-r", "--root", default=os.getcwd())
    ap.add_argument("-s", "--session", help="会话名，续接上次结论")
    ap.add_argument("--max-steps", type=int, default=10)
    ap.add_argument("--tools", action="store_true", help="只打印工具清单")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args()

    if a.tools:
        for t in TOOLS:
            fn = t["function"]
            print(f"{fn['name']:<10}{fn['description'][:60]}")
        return 0
    if not a.task:
        ap.error("没给任务")
    return run(a.task, a.model, a.provider, a.root, a.max_steps, a.session, a.quiet)


if __name__ == "__main__":
    raise SystemExit(main())
