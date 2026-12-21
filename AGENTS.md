# Daily AI Learning Workflow — 项目工作规范 (AGENTS.md)

## 1. 项目目标
构建「一天 1 篇深度专刊 · 全云端落地」的每日 AI 研读自动化工作流：
- 每天北京时间约 07:45–08:00 由云端 **GitHub Actions**（私有库可选免费 **Cloudflare Workers** 定时触发）自动从 X（Twitter）发现高质量 AI 深度长文（`TwitterAPI.io` 为主，免费 `BestBlogs.dev` RSS 溯源补充与降级）；
- 通过免费 `FxTwitter`（兜底 `TwitterAPI.io get_article`）无损提取 Draft.js 结构、代码块与配图；
- 经四层去重、14 天栏目轮换均衡与 **OpenAI API** 证据式打分精选 **Top 1** 深文，执行**零 AI 导读、零复盘题**的术语统一 + 块级锁定全文精译与结构 Diff / 语义复核；
- 使用 Playwright + Chromium 渲染为 **12pt `Noto Sans SC` 正文 + `Noto Serif SC` 标题的瑞士编辑部风格单篇专刊 PDF**，通过防乱码硬质检门禁后，自动推送极简通知卡片与 PDF 附件至**飞书 Bot 私聊**。

## 2. 硬性工程约束
- **严格 D 盘存储（本地 Windows）**：所有本地开发、缓存、临时文件、浏览器 profile 与输出均收口在 `D:\Codex\projects\daily-ai-learning\`（子进程通过 `src/config.py:child_env()` 重定向 `TEMP`/`TMP` 至 `runtime/temp/`，严禁向 C 盘写入临时产物或额外安装依赖）。
- **零密钥入库**：`OPENAI_API_KEY`、`TWITTERAPI_IO_KEY`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_OPEN_ID` 以及 Cloudflare 触发器的 `GH_PAT` 仅通过环境变量、GitHub Secrets 或 Wrangler Secrets 注入，严禁写入代码、配置文件、文档示例或日志输出。
- **零版权正文入仓库**：云端运行后仅通过 `GITHUB_TOKEN` 将轻量去重与投递账本 `state/ledger.json`（仅含 ID / URL / 正文哈希 / 标题 / 状态，不含正文与译文）写回仓库；PDF 成品直推飞书（仅 `dry_run` 调试时短暂保存为 7 天 Actions Artifact）。
- **发布前硬质检**：任何 PDF 交付前必须通过 `src/translation/validator.py` 结构 Diff 校验与 `src/rendering/qa_pdf.py` 硬门禁（`pdfplumber`/`pypdf` 全页零乱码校验 + `pypdfium2` 抽页渲染）。
- **跨天防重复推送**：依赖 SQLite/`state/ledger.json` 发送状态机 + 飞书 1 小时 `uuid` 幂等键双重保护，配合 `daily-ai.yml` 并发锁 `concurrency`；发送状态为 `unknown` 时阻断盲目重发。
- **异常与空档严格分离**：网络/API/鉴权/质检失败必须发送运行告警并阻断推送，绝不伪装成“今日无达标内容”。
- **UTF-8 与 CI 护栏**：所有源码、配置、YAML/TOML/Markdown 均严格使用 UTF-8（无 BOM）编码；修改后须通过 `py_compile` 与 `python -m unittest discover -s tests -v`（与 `.github/workflows/ci.yml` 保持一致）。

## 3. 运行环境对照
- **本地 Windows 开发环境**：
  - Python：`D:\Codex\venvs\pdf-report\Scripts\python.exe`（Python 3.12，内置 `sqlite3` / `pdfplumber` / `pypdf` / `pypdfium2` / `PIL`）
  - Node.js：`D:\Codex\nodejs\current\node.exe` + `D:\Codex\npm-global\node_modules\playwright` + 系统 Chrome（本地字体 `Noto Sans SC` / `Noto Serif SC`）
  - 本地飞书验证：`D:\Codex\lark-cli\v1.0.80\lark-cli.exe`（`FEISHU_DELIVERY_MODE=lark_cli` 或配齐密钥走 `cloud_api`）
- **云端 GitHub Actions 环境**：
  - `ubuntu-latest` + Python 3.12 + Node.js 22 + Playwright Chromium + `fonts-noto-cjk`（通过 `fc-list :lang=zh` 校验 `Noto Sans CJK SC` / `Noto Serif CJK SC` 就绪）
  - 推送模式固定 `FEISHU_DELIVERY_MODE=cloud_api`（直连飞书开放平台 REST API，零 CLI 依赖）。

## 4. 关键目录与文件索引
- `.github/workflows/daily-ai.yml` — 每日定时（`35 23 * * *` UTC）与手动触发生产流水线
- `.github/workflows/ci.yml` — push / PR 自动语法与单元测试 CI
- `deploy/cloudflare-trigger/` — 私有仓库免费 Cloudflare Workers 定时触发器（`worker.js` + `wrangler.toml`）
- `config/` — 偏好配置（`preferences.json`，默认每日 1 篇、零导读）、信源池（`sources.json`）、基础术语表（`glossary.json`）
- `src/` — 解耦流水线实现（`discovery/`、`extraction/`、`ranking/`、`translation/`、`rendering/`、`delivery/`、`storage/`、`pipeline.py`）
- `state/ledger.json` — 非敏感去重与投递状态账本
- `tests/test_pipeline.py` — 自动化单元与集成测试套件
