# FreeMind (fm) — 零成本 AI 模型调度器

> 把"不需要主模型脑力"的机械活（摘要、改写、格式转换、分类、抽取、初稿、翻译）甩给免费模型，主模型只做审校和决策，从而少烧积分。

**纯标准库 · 零依赖 · Python 3.8+ 直接跑**

## 核心特性

- **21 个 Provider 自动降级**：智谱 / OpenRouter / Groq / 魔搭 / 硅基流动 / 火山方舟 / 阿里百炼 / 腾讯混元 / 讯飞星火 / DeepSeek / Gemini / Cerebras / GitHub / NVIDIA / 校内 BUPT / 本地 Ollama 等 21 家，按优先级自动挑第一个通的，撞限流自动排队重试
- **33 个预设任务**：摘要、翻译、润色、去 AI 味、JSON/CSV 转换、正则草稿、代码解释、日志根因初判、术语表、出题等，一条命令出料
- **批量并行**：`batch` 子命令对目录批量处理，限速自动排队，并发可调
- **Agent 工具链**：`fm_agent.py` 提供带工具的 agent（读/写/搜/python/网页/算数），支持多步任务与会话记忆
- **长文本自动分块**：超长文档递归分块 + 摘要合并，不截断
- **本地缓存**：同样的活儿不重复调用
- **调用留痕**：`~/.freemind/log.jsonl` 记录每次调用，`stats` 子命令看省了多少 token
- **无 Key 自检**：`selftest` 起本地假服务端跑通全链路，没 Key 也能验证

## 架构

```
fm.py (CLI 入口, 2000+ 行)
├── fm_gateway.py      # 多 Provider 网关（降级/限流/重试/缓存）
├── bupt_gateway.py    # 校内 BUPT 网关（19 万 token 上下文）
└── fm_agent.py        # Agent 工具链（多步任务 + 会话记忆）
```

## 快速开始

```bash
# 体检：谁可用、谁能连
python fm.py doctor

# 单轮提问
python fm.py ask "把这句话改得更简洁：xxx"

# 长文摘要（自动分块）
python fm.py sum 长文.md

# 批量并行处理目录
python fm.py batch -t "指令 {text}" -i 目录 -j 6

# 带工具的 agent（多步任务）
python fm.py agent "统计本目录 .py 行数 Top5 写成 report.md"

# 看省了多少 token
python fm.py stats

# 全链路自测（无需 Key）
python fm.py selftest
```

## 配置

API key 放 `~/.freemind/keys.json`（已 gitignore，不会泄露）：

```json
{
  "FM_ZHIPU_KEY": "your-zhipu-key",
  "FM_BUPT_KEY": "your-bupt-key"
}
```

## 设计原则

**免费模型出料，主模型验收。** 错一眼能看出来的全外包，错一个字就完蛋的自己扛。

## License

MIT
