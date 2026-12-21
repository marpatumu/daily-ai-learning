# 每日 AI 研读工作流（一天 1 篇深度专刊 · 全云端版）

每天自动从 X（Twitter）发现并甄选 **1 篇**高质量 AI 深度长文（按 14 天历史轮换平衡理论 / 前沿 / 实战），以 `TwitterAPI.io` 为主力发现源（辅免费 `BestBlogs.dev` RSS 溯源；未配 Key 时优雅退回 BestBlogs），通过免费 `FxTwitter` 无损提取 Draft.js 结构、代码块与原图，由 **OpenAI API** 完成术语统一与块级锁定全文精译，再经 **Playwright + Chromium** 渲染为**零 AI 导读、12pt `Noto Sans SC` 正文 + `Noto Serif SC` 标题的瑞士编辑部风格单篇专刊 PDF**，通过 `pdfplumber` 防乱码门禁验收后自动推送至**飞书 Bot 私聊**。

---

## 5 分钟上云 Checklist

按以下 5 步操作，即可彻底脱离本地电脑，实现每天北京时间约 **07:45–08:00** 全自动送达飞书：

### 第 1 步：创建 GitHub 仓库
- 登录 GitHub 新建仓库，建议命名为 `daily-ai-learning`。
- **公开仓库（Public，推荐最简）**：免费无限 Actions 分钟数 + 原生 `cron` 定时；仓库仅保存代码、配置与不含任何正文/密钥的轻量去重账本 `state/ledger.json`（PDF 成品直推飞书不入库）。
- **私有仓库（Private）**：免费个人账号私有库每月有 Actions 额度，且原生 `cron` 可能受限；可按文末附录用免费 **Cloudflare Workers** 准点触发 `workflow_dispatch`。

### 第 2 步：推送本地 `D:\Codex\projects\daily-ai-learning`
> `.gitignore` 已自动排除 `.env`、`data/`、`output/`、`runtime/`、`logs/`、`*.pdf`、`*.sqlite`，不会误传本地密钥、缓存或版权正文。

```powershell
Set-Location 'D:\Codex\projects\daily-ai-learning'

# 如尚未初始化或关联远程，请依次执行（将 <你的GitHub用户名> 替换为实际账号）
git init -b main
git status --short
git add .
git commit -m "feat: initialize daily-ai-learning cloud monograph workflow"
git remote add origin https://github.com/<你的GitHub用户名>/daily-ai-learning.git
git push -u origin main
```

### 第 3 步：填写 5 个 GitHub Actions Secrets
进入 GitHub 仓库 → **Settings → Secrets and variables → Actions → New repository secret**，添加以下 5 个配置：

| Secret 名称 | 是否必填 | 说明 |
| :--- | :---: | :--- |
| `OPENAI_API_KEY` | **必填** | OpenAI API Key，用于候选打分、术语预提取、块级锁定精译与高风险语义复核 |
| `TWITTERAPI_IO_KEY` | 推荐填写 | [twitterapi.io](https://twitterapi.io) 按量 Key（约 `$0.15 / 千条`），用于精选博主池 + 全网高赞 X Articles 搜索及提取兜底；**留空则自动告警并退回免费 BestBlogs.dev RSS 发现源** |
| `FEISHU_APP_ID` | **必填** | 飞书自建应用 App ID（形如 `cli_xxxxxxxxxxxxxxxx`，需开通机器人与 `im:message` / `im:resource` 权限） |
| `FEISHU_APP_SECRET` | **必填** | 飞书自建应用 App Secret（在飞书开放平台应用凭证页查看） |
| `FEISHU_OPEN_ID` | **必填** | 接收推送的个人飞书 `open_id`（形如 `ou_xxxxxxxxxxxxxxxx`） |

> 可选进阶覆盖（同样可在 Actions Secrets 或 Variables 中配置）：`OPENAI_BASE_URL`（默认 `https://api.openai.com/v1`）、`OPENAI_MODEL`（默认 `gpt-4.1`）、`OPENAI_SCREEN_MODEL`（默认 `gpt-4.1-mini`）。

### 第 4 步：手动 `Run workflow` 试跑验收
1. 进入仓库 **Actions → Daily AI Learning Digest → Run workflow**。
2. 首次试跑建议勾选 **`dry_run = true`**（也可在 `urls` 填入 1 条 X Article 链接做定点联调，或在 `date` 指定 `YYYY-MM-DD` 刊期）。
3. 观察前置环境校验、`fc-list :lang=zh` 中文字体验证与流水线执行全绿后，在本次运行页底部的 **Artifacts** 下载 `daily-ai-dry-run-output`，抽查生成的专刊 PDF、`qa_report.json` 与 `qa_previews/*.png`。
4. 验收满意后，再次点击 **Run workflow** 并保持 **`dry_run = false`**，确认飞书私聊正常收到极简通知卡片 + 专刊 PDF 附件，且仓库自动产生一条 `chore(ledger): sync daily dedup & delivery state [skip ci]` 提交。

### 第 5 步：正式每日自动推送
- 无需额外操作：`.github/workflows/daily-ai.yml` 已配置每日 `cron: "35 23 * * *"`（UTC 23:35 = 北京时间 07:35，预留云端队列抖动与渲染耗时，约 **07:45–08:00** 送达飞书）。
- 内置 `concurrency` 并发锁，防止手动触发与定时任务重叠导致重复推送或 `state/ledger.json` 冲突。
- 每次推送后使用内置 `GITHUB_TOKEN` 自动同步非敏感 `state/ledger.json`（仅记录去重指纹与投递状态，不含正文），跨天防重复、断点防重发。

---

### 附录：私有仓库免费 Cloudflare Workers 定时触发（可选）

如果将仓库设为 Private 且担心 GitHub 免费账号私有库 `cron` 停跑或漂移，可用 [deploy/cloudflare-trigger/wrangler.toml](deploy/cloudflare-trigger/wrangler.toml) 与 [deploy/cloudflare-trigger/worker.js](deploy/cloudflare-trigger/worker.js) 在 Cloudflare 免费套餐部署 30 行 Cron 触发器（已预设 `crons = ["35 23 * * *"]`）：

```powershell
Set-Location 'D:\Codex\projects\daily-ai-learning\deploy\cloudflare-trigger'
npx wrangler login
npx wrangler secret put GH_REPO   # 输入 "<你的GitHub用户名>/daily-ai-learning"
npx wrangler secret put GH_PAT    # 输入仅授予目标仓库 Actions (Read & write) 权限的 Fine-grained PAT
npx wrangler deploy
```

> 如需避免重复触发，启用 Cloudflare 触发器后可注释掉 `.github/workflows/daily-ai.yml` 中的 `schedule:` 段，仅保留 `workflow_dispatch:`。

---

## 核心特性一览

- **一天 1 篇深度专刊（Monograph）**：聚焦最高分 1 篇非重复深文（`daily_article_min: 1`, `daily_article_max: 1`），宁缺毋滥；结合近 14 天已推栏目自动轮换理论（30%）/ 前沿（30%）/ 实战（40%）。
- **零 AI 导读、零水词复盘**：全流程默认关闭 AI 导读摘要与每日复盘题（`include_executive_brief: false`, `include_daily_review_questions: false`），不额外浪费 OpenAI Token，直入作者原文精译。
- **瑞士编辑部杂志排版**：温润米白纸底 `#FAF7F2`、朱红书脊 `#B91C1C`、双线报头、`Noto Serif SC` 28–32pt 单篇主视觉封面 + `Noto Sans SC` 12pt 正文（行距 `1.85`），第 2 页直接起正文不重复堆封面图，文末自然衔接出处归档块无孤立空白页；自动适配云端 Ubuntu (`Noto Sans/Serif CJK SC`) 与本地 Windows 字体。
- **高保真翻译与硬质检门禁**：术语预提取 + 块级锁定分章翻译（保留段内 `\n\n` 换行、加粗小标题、列表、粗斜体、代码块哈希与全部超链接）+ 429/5xx 指数退避重试 + 高风险数值/否定复核 + 确定性结构 Diff 校验 + `pdfplumber`/`pypdf`/`pypdfium2` 零乱码门禁。
- **极简飞书交付与双保险防重**：单篇极简通知卡片（日期、栏目、中英标题、作者、阅读时长、原文链接 + 附件提示）+ PDF 附件；本地/云端共享发送状态机 + 飞书 1 小时 `uuid` 幂等键，异常告警与无新文通知严格分离。

---

## 本地调试命令（Windows D 盘环境）

先复制 `.env.example` 为 `.env` 并填入密钥，然后执行：

```powershell
Set-Location 'D:\Codex\projects\daily-ai-learning'

# 1) 环境、密钥存在性与依赖体检（绝不打印密钥明文）
& 'D:\Codex\venvs\pdf-report\Scripts\python.exe' -m src.pipeline check-env

# 2) 运行全套自动化单元测试
& 'D:\Codex\venvs\pdf-report\Scripts\python.exe' -m unittest discover -s tests -v

# 3) 提取指定 X 文章为结构化 Canonical IR + 本地原图
& 'D:\Codex\venvs\pdf-report\Scripts\python.exe' -m src.pipeline extract --urls https://x.com/thedelost/status/2130631025994629299

# 4) 由已翻译的 translated_doc.json 渲染单篇专刊 PDF 并过防乱码与抽页质检
& 'D:\Codex\venvs\pdf-report\Scripts\python.exe' -m src.pipeline render-edition --date 2026-12-21 --article-dirs data/articles/2026-12-21/2133821323004760171

# 5) 幂等推送至飞书（先 --dry-run 确认卡片文案与附件路径）
& 'D:\Codex\venvs\pdf-report\Scripts\python.exe' -m src.pipeline push --edition-dir output/2026-12/2026-12-21 --dry-run

# 6) 完整端到端试跑（自动发现 -> 选 1 篇 -> 精译 -> PDF 质检，不实推飞书）
& 'D:\Codex\venvs\pdf-report\Scripts\python.exe' -m src.pipeline run --dry-run
```

## 项目文档

- [PRD.md](PRD.md) — 产品需求与单篇专刊规格说明
- [ARCHITECTURE.md](ARCHITECTURE.md) — 四段式架构、Canonical IR 与云端运维设计
- [TESTING.md](TESTING.md) — CI 自动化测试、PDF 硬质检与视觉验收清单
- [AGENTS.md](AGENTS.md) — 工程规范、D 盘隔离约束与开发环境说明
