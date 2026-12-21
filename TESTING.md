# TESTING — 测试与验收标准

## 1. 持续集成与本地自动化单元测试

### 1.1 云端 CI（`.github/workflows/ci.yml`）
每次 `push` 与 `pull_request` 自动在 Ubuntu + Python 3.12 环境执行：
1. `find src tests -name '*.py' -print0 | xargs -0 python -m py_compile`（全量 Python 语法检查）
2. `config/*.json` 与 `state/ledger.json` 的 UTF-8 JSON 合法性校验
3. `node --check src/rendering/render_pdf.mjs` 与 `node --check deploy/cloudflare-trigger/worker.js`
4. `python -m unittest discover -s tests -v`

### 1.2 本地运行命令（Windows D 盘环境）
零额外测试框架依赖，使用 Python 标准库 `unittest`：
```powershell
Set-Location 'D:\Codex\projects\daily-ai-learning'

# 环境与依赖体检（不泄露密钥明文）
& 'D:\Codex\venvs\pdf-report\Scripts\python.exe' -m src.pipeline check-env

# 语法与单元测试
& 'D:\Codex\venvs\pdf-report\Scripts\python.exe' -m unittest discover -s tests -v
```

### 1.3 单元测试覆盖范围（`tests/test_pipeline.py`）
1. **Draft.js 与 UTF-16 提取测试**：验证 `FxTwitter` X Article JSON 的标题、H2、列表、引用、分隔线、锁定代码块、`MEDIA` 映射、含 Emoji 时的 UTF-16 行内加粗与 `LINK` 解析无损。
2. **四层去重测试**：验证同 `tweet_id`、同 `article_id`、同规范化 URL（剥离 `s=` / `utm_*` 与切换域名/handle）、同正文 SHA-256 哈希均被准确拦截，且 `ledger.json` 导出/导入往返一致。
3. **结构 Diff 校验测试**：验证漏块、代码块内容被篡改、图片缺失、超链接 URL 丢失时校验器必报错；结构一致时返回空错误列表。
4. **跨天防重投递状态机测试**：验证 `sent` 状态重跑自动跳过、`failed` 状态允许精准补发、`unknown` 超时状态阻断盲目重发。
5. **预筛与 PDF 防乱码门禁测试**：验证低质引流帖被确定性过滤、`qa_pdf.py` 必能检出 `???`、Unicode 替换符（`\ufffd`）、缺字方块与典型编码错乱特征串。

## 2. 单篇专刊 PDF 硬质检与视觉验收清单

每份专刊交付前必须通过 `src/rendering/qa_pdf.py` 硬门禁，且在排版模板变更后执行抽页 PNG 视觉复核：

- **自动硬门禁（`qa_pdf.py`）**：
  - 全页 `pdfplumber` / `pypdf` 文本提取：**0 错、0 乱码标记、0 告警**，有效汉字数达标；
  - `pypdfium2` 自动抽样渲染代表页 PNG，默认覆盖**第 1 页封面、第 2 页正文起页、中段含图页与末页**。
- **视觉验收要点（一天 1 篇瑞士编辑部专刊）**：
  - **封面（第 1 页）**：米白纸底 `#FAF7F2` + 朱红书脊 `#B91C1C` + 双线报头 + 朱红栏目分类标 + 28–32pt `Noto Serif SC` 中文主标题 + 英文副标题 + 作者/时间/阅读时长/互动数据 + 封面主图克制嵌框 + 底部版权与原文链接，无生硬的多篇编号目录。
  - **正文（第 2 页起）**：12pt `Noto Sans SC` 正文（`line-height: 1.85`）、`Noto Serif SC` 章节标题；第 2 页直接起正文不重复堆砌大号封面图；段内 `\n\n` 换行、独立加粗小标题、列表、粗斜体、锁定代码块与原图均无溢出、无截断、无裂图。
  - **收尾（末页）**：正文末尾自然衔接精炼的「原文出处与归档信息」块，无近乎空白的孤立尾页；全文**零 AI 导读、零 AI 复盘题**。

## 3. 云端上云联调验收流程
1. 在 GitHub 仓库配置好 Secrets 后，手动触发 **Actions → Daily AI Learning Digest → Run workflow（勾选 `dry_run: true`）**。
2. 确认日志中：
   - 前置环境变量检查通过（未配 `TWITTERAPI_IO_KEY` 时明确提示退回 BestBlogs）；
   - `fc-list :lang=zh` 输出包含 `Noto Sans CJK SC` 与 `Noto Serif CJK SC`；
   - `qa_report.json` 中 `"passed": true` 且 `"errors": []`；
   - 飞书 dry-run 打印出极简单篇通知卡片预览与 PDF 字节数。
3. 下载 Artifact `daily-ai-dry-run-output` 目视抽检 PNG 与 PDF 后，再取消勾选 `dry_run` 做一次实推验证，确认飞书私聊收到卡片 + PDF 附件且 `state/ledger.json` 成功回写仓库。
