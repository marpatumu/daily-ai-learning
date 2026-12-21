# ARCHITECTURE — 系统架构设计

## 1. 四段式解耦流水线（一天 1 篇深度专刊 · 全云端）

```text
[1. 发现与无损提取]
  TwitterAPI.io advanced_search (精选 30+ 博主池 + 高赞 X Articles)
  + BestBlogs.dev RSS (quote_id 溯源解包；未配 TWITTERAPI_IO_KEY 时自动优雅退回)
        │
        ▼
  FxTwitter Draft.js 无损提取 (UTF-16 行内样式/链接/代码块/媒体映射)
  (兜底: TwitterAPI.io get_article 健壮解析)
  + 短导语推文一手外链提取 (技术博客 / GitHub / ArXiv HTML)
  + 原图与封面图下载到本地 assets/
        │
        ▼
[2. 四层去重、Top-1 轮换选篇与保真精译]
  SQLite 四层去重 (Tweet ID / Article ID / 规范 URL / 正文 SHA-256)
  → 确定性规则预筛 (剔除引流帖、过短内容)
  → OpenAI (gpt-4.1-mini) 证据式百分制打分 + 14 天栏目轮换引导 → 精选 Top 1 深文
  → OpenAI (gpt-4.1) 三步精译 (带 429/5xx 指数退避重试):
      Step 1: 轻量元数据 + 术语表预提取 (零 AI 导读、零复盘题，省 Token)
      Step 2: 块级锁定分章精译 (保 \n\n 换行 / 小标题 / 列表 / 粗斜体 / 全链接)
      Step 3: 高风险数值/否定/断言语义复核 + 确定性结构 Diff 校验与定向修复
        │
        ▼
[3. 瑞士杂志单篇专刊排版与硬质检]
  build_html.py (单篇 Monograph 主视觉封面 + 第 2 页起直接入正文 + 文末紧凑出处块;
                 #FAF7F2 米白底 + #B91C1C 朱红书脊 + Noto Serif/Sans SC 12pt;
                 兼容 Ubuntu Noto CJK SC 与 Windows Noto SC，并向下兼容多篇模式)
  → render_pdf.mjs (Playwright + Chromium/Chrome, A4 + outline 书签 + tagged PDF)
  → qa_pdf.py (pdfplumber/pypdf 零乱码门禁 + pypdfium2 封面/正文首/中段/末页抽样 PNG)
        │
        ▼
[4. 飞书极简交付与轻量状态持久化]
  SQLite / JSON 投递状态机 (pending → sending → sent / failed / unknown)
  + 飞书 1 小时 uuid 幂等键
  → 云端直连飞书 Open Platform REST API (cloud_api; 本地可选 lark_cli)
  → 先发极简单篇通知卡片（零冗余导读），再传专刊 PDF 附件
  → 异常发告警卡片，无达标新文发诚实空档通知，严格隔离
```

## 2. Canonical IR (`doc.json`) 契约
每篇抓取的文章均先归一化为稳定的块级中间表示（Intermediate Representation），彻底解耦上游数据源、翻译模型与下游排版模板：
- `meta`：`tweet_id`、`article_id`、`source_type`（`x_article` / `note_tweet` / `thread` / `external_article`）、`url`、`canonical_url`、`title`、`title_zh`、`author_name`、`author_handle`、`published_at`、`category`（`theory` / `frontier` / `engineering`）、`metrics`、`cover_image_url`、`cover_image_path`、`word_count`、`reading_minutes`、`content_hash`、`external_urls`。
- `blocks[]`：每块具备唯一 `id`（`b0001`…）、`type`（`h1`/`h2`/`h3`/`p`/`quote`/`ul`/`ol`/`code`/`divider`/`image`/`embed`）、`text`、`text_zh`、`plain_text`、`links`、`code_lang`、`image_path`、`locked`、`sha256`（对不可变代码块锁定校验）。
- 确定性校验器（`src/translation/validator.py`）在渲染前逐块比对 `doc.json` 与 `translated_doc.json`，确保块序列、代码块哈希、图片路径与全部超链接 URL 100% 完整对齐。

## 3. 云端运维与状态同步架构

### 3.1 GitHub Actions 工作流
- **每日生产流水线（`.github/workflows/daily-ai.yml`）**：
  - 触发方式：每日 `cron: "35 23 * * *"`（UTC，对应北京时间 07:35 启跑，约 07:45–08:00 送达）+ 手动 `workflow_dispatch`（支持 `urls`、`date`、`dry_run` 输入）。
  - 并发控制：`concurrency` 组 `daily-ai-learning-${{ github.ref }}`（`cancel-in-progress: false`），串行化排队防止重复推送或账本冲突。
  - 快速失败前置体检：在安装 Playwright 与调用 OpenAI 前校验 `OPENAI_API_KEY` 及飞书三元组（`FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_OPEN_ID`），缺失即报错终止避免空耗额度；`TWITTERAPI_IO_KEY` 缺失则输出清晰告警并退回免费 BestBlogs。
  - 云端中文字体保障：安装 `fontconfig` 与 `fonts-noto-cjk`，刷新缓存并执行 `fc-list :lang=zh` 断言存在 Noto CJK 字体，确保无方块/乱码。
  - 账本回写：非 `dry_run` 模式下，通过内置 `GITHUB_TOKEN` 将更新后的 `state/ledger.json`（含 `git pull --rebase` 防冲突与 `[skip ci]` 防死循环）推送回仓库。`dry_run` 模式下自动上传 `output/`（含 PDF、`qa_report.json` 与 `qa_previews/`）作为 7 天保留调试 Artifact。
- **持续集成质检（`.github/workflows/ci.yml`）**：
  - 在 `push` 与 `pull_request` 时自动运行 `py_compile` 全量语法检查、JSON 配置解析验证、`node --check` 脚本检查与 `python -m unittest discover -s tests -v`。

### 3.2 私有仓库外部定时触发（可选）
- `deploy/cloudflare-trigger/worker.js` + `wrangler.toml` 提供零成本 Cloudflare Workers Cron 方案（`crons = ["35 23 * * *"]`），通过最小权限 Fine-grained PAT（仅 `actions:write`）定时调用 GitHub REST API 触发 `daily-ai.yml` 的 `workflow_dispatch`，规避 GitHub 免费账号私有库原生 `cron` 可能受限的问题。

### 3.3 本地与云端状态同步
- 本地开发运行使用 `data/daily-ai.sqlite`（已加入 `.gitignore`），临时文件隔离在 `runtime/temp/`。
- 云端每次运行开始时将 `state/ledger.json` 导入临时 SQLite，结束后导出更新后的 `state/ledger.json`。账本仅包含 `tweet_id`、`article_id`、规范 URL、正文哈希、标题、栏目、日期与投递状态，**绝不包含任何文章正文、译文或密钥**。
