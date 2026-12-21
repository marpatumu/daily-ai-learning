# STATE — 当前状态与运维总览

- **当前阶段**：已正式上线 GitHub 云端（`marpatumu/daily-ai-learning`，`main` 分支）+ DeepSeek 生产模型跑通，并完成全量体检修复与云端安全运维加固。
- **线上部署现状**：
  - **代码仓库**：GitHub `marpatumu/daily-ai-learning`（默认分支 `main`，本地生产副本 `D:\Codex\projects\daily-ai-learning\`）。
  - **云端模型配置（Repository Variables）**：已接入 DeepSeek OpenAI 兼容接口负责高性价比初译与初筛（`OPENAI_BASE_URL=https://api.deepseek.com/v1`、`OPENAI_MODEL=deepseek-chat`、`OPENAI_SCREEN_MODEL=deepseek-chat`），并原生支持 **Gemini 4 Hydrogen（`GEMINI_API_KEY` + Interactions API `POST /v1/interactions`）**作为全文通顺度与去翻译腔终审主编（未配 `GEMINI_API_KEY` 时自动安全回退至主翻译模型高风险块复核）。
  - **云端密钥（Repository Secrets）**：已配齐 4 个必填 Secret（`OPENAI_API_KEY`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_OPEN_ID`）；未配可选 `TWITTERAPI_IO_KEY` 时自动静默走免费 BestBlogs.dev RSS 发现源（工作流改为 `::notice::` 提示，无告警噪音）。
  - **已实测云端出刊**：首次云端 dry-run（Run `#50772481885`）端到端打通发现、DeepSeek 翻译、Ubuntu `Noto CJK SC` + Playwright Chromium PDF 渲染与 QA 门禁，且公开调试 Artifact（`daily-ai-dry-run-output`）已在安全体检后彻底清除（线上留存 0 个）。
- **全量体检修复与加固成果**：
  - **核心流水线与容错修复（P0/P1）**：修复同日手动加餐 `edition_id` 碰撞与误记 `delivered`（支持 `run --edition-tag` 与自动短 tag 隔离输出）、`db.import_ledger()` 冲突合并与 `sent` 不可回退防线、`delivery-reset` 解锁子命令、发现源全挂与 Scorer 空评估显式告警（不伪装空日）、多源候选交错采样防饿死精选博主、以及飞书先传文件后发卡与 30MB 体积门禁。
  - **DeepSeek 翻译质感与 PDF 排版精修**：扩充 Agent/分布式工程术语表与英文原样白名单、新增图片图注 `caption -> caption_zh` 翻译与跨 Chunk 首现括注去重、去翻译腔与全角冒号排版规范、放宽导语防跨页拆分阈值与长代码块防静默裁切、以及 `qa_pdf.py` 康熙部首映射与正文页 CJK 校验。
  - **云端 GitHub Actions、安全与依赖加固**：
    - 4 个核心 Action 全线升级至原生 Node 24 最新大版本（`actions/checkout@v7`、`actions/setup-python@v7`、`actions/setup-node@v7`、`actions/upload-artifact@v7`）；
    - `checkout` 显式配置 `persist-credentials: false`，仅在最终 Persist 步骤通过临时 `GITHUB_TOKEN` header 同步；
    - `daily-ai.yml` 增补 `edition_tag` 手动输入、锁定 `playwright@1.66.1`、`dry_run` Artifact 保留期缩短至 `1` 天；
    - Persist 账本回写改用 `!cancelled() && (github.event_name == 'schedule' || inputs.dry_run != true)` + 拉取远端最新 `state/ledger.json` 按主键合并（`sent` 不可回退）+ 3 次退避重试 `git push`，杜绝 `rebase` 冲突丢账本；
    - `requirements.txt` 改为安全上下界版本锁定；`.gitignore` 补齐 `package-lock.json` 与 `*.log`；`deploy/cloudflare-trigger/` 补齐 429/5xx 3 次指数退避重试及防双触发醒目警告。
- **日常运维与可选增强**：
  1. 每日北京时间 **07:35**（`23:35 UTC`）自动触发单篇专刊生成并推送飞书，预计 07:45–08:00 送达；
  2. 如需同日手动加餐，可在 GitHub Actions → `Daily AI Learning Digest` → `Run workflow` 填写 `urls` 与可选 `edition_tag`；
  3. 如需开启 31 位精选博主池与全网高赞 X Articles 搜索，随时在仓库 Secrets 补充 `TWITTERAPI_IO_KEY` 即可自动升级发现源；
  4. 若未来将仓库切为 Private 并启用 `deploy/cloudflare-trigger/` 准点触发，部署前务必先注释 `daily-ai.yml` 中的 `schedule:` 段落以防双触发。
