# FreeMind (fm) — 把"机械活"外包给免费模型的命令行调度器

> 不需要主模型脑力的活（摘要、改写、格式转换、分类、抽取、初稿、翻译）交给免费模型去跑，主模型只做审校和决策。纯 Python 标准库，零依赖，Python 3.8+ 直接跑。

个人项目 · 作者 [@CX7799SR](https://github.com/CX7799SR) · License: MIT

---

## 为什么做这个

日常用大模型时，很多活其实"一眼就能验收"——摘要、翻译、改写、抽字段、转 JSON、出初稿。这些活每次都要消耗主模型的额度/积分，并不划算。

FreeMind 的做法是：把这类活按任务模板派给配置好的免费/低价模型 Provider；一家不通就自动换下一家，主模型只在最后做验收。同时把调用记录在本地，方便看自己到底把多少活外包出去了。

## 它能做什么

- **多 Provider 网关**：内置 21 家 Provider 适配（智谱 / OpenRouter / Groq / 魔搭 / 硅基流动 / 火山方舟 / 阿里百炼 / 腾讯混元 / 讯飞星火 / DeepSeek / Gemini / Cerebras / GitHub / NVIDIA / 校内 BUPT 网关 / 本地 Ollama 等），按优先级依次尝试，遇到限流或超时自动切换并排队重试。
  - 实际可用的家数取决于你配置了哪些 Key、以及各家当时的免费额度；跑一下 `python fm.py doctor` 看到的就是当下真实可用的列表。
- **33 个预设任务**：摘要、翻译、润色、去 AI 味、JSON/CSV 转换、正则草稿、代码解释、日志根因初判、术语表、出题等。
- **批量并行**：`batch` 子命令对目录批量处理，可调并发，限速自动排队。
- **Agent 工具链**：`fm_agent.py` 提供带工具的 agent（读/写/搜索/执行 Python/网页/算数），支持多步任务与会话记忆。
- **长文本自动分块**：超长文档递归分块后摘要合并，不截断。
- **本地缓存**：相同输入不重复调用。
- **调用留痕**：`~/.freemind/log.jsonl` 记录每次调用，`stats` 子命令统计省下的调用量。
- **无 Key 自检**：`selftest` 会起一个本地假服务端，把整条链路跑通。

## 快速开始

环境要求：Python 3.8+，无需安装任何第三方依赖。

```bash
git clone https://github.com/CX7799SR/free-mind
cd free-mind

# 体检：看当前哪些 Provider 可用、网络是否通
python fm.py doctor

# 单轮提问
python fm.py ask "把这句话改得更简洁：xxx"

# 长文摘要（自动分块）
python fm.py sum 长文.md

# 批量并行处理目录
python fm.py batch -t "指令 {text}" -i 目录 -j 6

# 带工具的 agent（多步任务）
python fm.py agent "统计本目录 .py 行数 Top5 写成 report.md"

# 查看调用统计
python fm.py stats

# 全链路自测（不需要任何 Key）
python fm.py selftest
```

## 配置

API Key 放在 `~/.freemind/keys.json`（已在 `.gitignore` 中）：

```json
{
  "FM_ZHIPU_KEY": "your-zhipu-key",
  "FM_BUPT_KEY": "your-bupt-key"
}
```

各 Provider 的 Key 变量名可对照 `python fm.py doctor` 的提示；没配 Key 的 Provider 会被自动跳过。

## 目录结构

```
free-mind/
├── fm.py            # CLI 入口（子命令解析、预设任务、批量、缓存、统计）
├── fm_gateway.py    # 多 Provider 网关（优先级、降级、限流重试、缓存）
├── bupt_gateway.py  # 校内 BUPT 网关适配（OpenAI 兼容接口）
├── fm_agent.py      # 带工具的 Agent（多步任务 + 会话记忆）
├── README.md
└── .gitignore
```

## 已知限制

- 各家的免费额度和接口策略由平台决定，随时可能变化；"谁能用"以 `python fm.py doctor` 的实时结果为准。
- 校内 BUPT 网关依赖校内网络环境和对应账号，校外环境不一定可用。
- `fm.py selftest` 只用本地假服务端验证流程，**不代表**所有真实 Provider 都能连上。
- 这是一个个人自用为主的项目：接口和配置项可能调整，文档与测试仍在补充中。

## 设计原则

**免费模型出料，主模型验收。** 错一眼能看出来的全外包，错一个字就完蛋的自己扛。

## License

MIT