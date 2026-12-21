# PRD — 每日 AI 研读工作流（一天 1 篇深度专刊版）

## 1. 用户目标
- 个人电脑无需开机在线，云端每天定时从 X（Twitter）发现并筛选 **1 篇**最具深度学习价值的 AI 长文（覆盖底层理论、前沿洞察与 Agent/工程实战），保留原文结构、代码块与配图精译为中文，排版成高可读性的瑞士杂志级单篇专刊 PDF，经防乱码质检后自动推送至飞书私聊。

## 2. 已确认的核心技术栈
- **云端承载与调度**：GitHub Actions（`ubuntu-latest`，预装 `fonts-noto-cjk` 并执行 `fc-list :lang=zh` 校验 + Playwright Chromium）；内置 `concurrency` 并发锁与前置 Secrets 校验；私有库可选部署免费 Cloudflare Workers（`deploy/cloudflare-trigger/`）定时触发 `workflow_dispatch`。
- **X 发现通道**：
  - 主力通道：`TwitterAPI.io`（`advanced_search` 按量付费，约 `$0.15 / 千条`，精选 30+ AI 博主池 + 全网高互动 X Articles 搜索）。
  - 免费补充与降级通道：`BestBlogs.dev` RSS + `quote_id` 原帖溯源解包；未配置 `TWITTERAPI_IO_KEY` 时自动告警并优雅退回免费 BestBlogs 发现源。
- **X 正文提取**：首选免费开源 `api.fxtwitter.com` 无损提取 Draft.js 富文本块（UTF-16 行内加粗/斜体/链接精准还原）、代码块与原图；云端失败时降级 `TwitterAPI.io get_article`；当推文仅为导语并附一手技术博客/GitHub/ArXiv 链接时自动抓取一手正文。
- **选篇与保真精译**：OpenAI API（`OPENAI_API_KEY`），包含 `gpt-4.1-mini` 证据式百分制打分与 14 天栏目轮换、`gpt-4.1` 轻量元数据/术语表预提取、块级锁定分章精译（带 HTTP 429/5xx 指数退避重试）、高风险数值/否定/断言语义复核，以及确定性结构 Diff 校验与定向修复。
- **交付渠道**：飞书自建应用 Bot 私聊（云端直连开放平台 REST API `cloud_api`，本地支持 `lark_cli`），先发极简单篇通知卡片，再发当日专刊 PDF 附件。

## 3. 产品规格（生产默认标准）
- **每日篇幅与选篇策略**：
  - 每日精选 **1 篇**深度长文专刊（`daily_article_min: 1`, `daily_article_max: 1`，质量阈值 `min_quality_score: 80`）；宁缺毋滥，若当日无达标新文则停发并发送诚实空档通知，不凑水文。
  - 结合过去 14 天已推送栏目比例，自动引导三大栏目按周轮换均衡：**原理与理论（theory）30%**、**前沿与洞察（frontier）30%**、**工程与实战（engineering）40%**。
- **零 AI 导读与零复盘题**：
  - 默认关闭 AI 编审导读与每日复盘问题（`include_executive_brief: false`, `include_daily_review_questions: false`, `review_question_count: 0`）。
  - 翻译 Step 1 仅提取中文标题 `title_zh`、栏目 `category` 与本文补充术语表 `article_glossary`，不生成多余导读文本，把阅读注意力与 Token 全部留给原文本身。
- **单篇专刊 PDF 排版规范（瑞士编辑部风格）**：
  - 视觉基调：A4 版面、温润米白纸底（`#FAF7F2`）、朱红书脊与强调色（`#B91C1C`）、双线杂志报头。
  - 字体与字号：标题使用 `Noto Serif SC`（云端匹配 `Noto Serif CJK SC`），正文使用 `Noto Sans SC`（云端匹配 `Noto Sans CJK SC`）**12pt**、行距 **1.85**，长文舒适耐读。
  - 封面（第 1 页）：单篇主视觉封面（报头 + 刊期 → 朱红栏目分类标 → 28–32pt 衬线中文主标题 + 英文副标题 → 作者/发布时间/预计阅读时长/浏览点赞收藏数据 → 精致嵌框的封面主图 → 底部版权与原文链接），不画生硬的多篇编号目录。
  - 正文（第 2 页起）：简洁衔接直接进入全文精译，不再重复堆砌大号封面图；完整保留段内 `\n\n` 换行、独立加粗小标题、列表、粗斜体、锁定代码块与原图配图；文末自然收尾一块精炼的「原文出处与归档信息」，不浪费近乎空白的独立尾页。
- **翻译保真标准**：
  - 纯中文自然流畅精译，首次出现的重要英文专业术语采用「中文（English Term）」格式；代码标识符、代码块内容哈希、数学公式、URL 与图文相对顺序 100% 锁定。
- **飞书通知文案与推送时间**：
  - 单篇通知卡片极简克制：仅展示日期、栏目、中文标题、英文原标题、作者、预计阅读时长、原文链接与附件提示（零冗余导读段落），随后发送 PDF 附件。
  - 推送时间：每天北京时间约 **07:45–08:00**（GitHub Actions `cron: "35 23 * * *"` UTC）。
- **可靠性与运维底线**：
  - 跨天四层去重 + 投递状态机 + 飞书 1 小时 `uuid` 幂等键，杜绝重复收文与状态不明盲目重发。
  - 采集/API/鉴权/质检异常发送运行告警，绝不伪装成“今日无达标内容”。
