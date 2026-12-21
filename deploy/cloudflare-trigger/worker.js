/**
 * 可选：当 GitHub 仓库设为 Private（免费个人账号私有库原生 cron 可能受限或延迟）时，
 * 可用免费 Cloudflare Workers 配合同目录 wrangler.toml（crons = ["35 23 * * *"]），
 * 每天准点调用 GitHub REST API 触发 daily-ai.yml 的 workflow_dispatch。
 *
 * 所需 Worker Secrets（通过 `wrangler secret put` 注入，严禁写入代码或 wrangler.toml）：
 *   - GH_PAT:  仅授予目标仓库 Actions: Read and write 权限的 Fine-grained PAT
 *   - GH_REPO: 目标仓库全名，格式为 "你的GitHub用户名/daily-ai-learning"
 *
 * 可选非敏感 Vars（已在 wrangler.toml [vars] 提供默认值）：
 *   - GH_REF:      触发分支，默认 "main"
 *   - GH_WORKFLOW: 工作流文件名，默认 "daily-ai.yml"
 */

async function triggerGithubWorkflow(env) {
  const pat = (env.GH_PAT || "").trim();
  const repo = (env.GH_REPO || "").trim();
  const ref = (env.GH_REF || "main").trim();
  const workflow = (env.GH_WORKFLOW || "daily-ai.yml").trim();

  if (!pat || !repo) {
    throw new Error("Missing required Worker secrets: GH_PAT and/or GH_REPO.");
  }

  const url = `https://api.github.com/repos/${repo}/actions/workflows/${workflow}/dispatches`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${pat}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "daily-ai-cf-trigger/1.0",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      ref,
      inputs: {
        dry_run: "false",
      },
    }),
  });

  if (!res.ok) {
    const errBody = await res.text().catch(() => "");
    throw new Error(
      `GitHub workflow_dispatch failed (${res.status} ${res.statusText}): ${errBody.slice(0, 300)}`
    );
  }

  console.log(`Dispatched ${repo}/${workflow}@${ref} successfully (HTTP ${res.status}).`);
}

export default {
  async scheduled(_event, env, ctx) {
    ctx.waitUntil(triggerGithubWorkflow(env));
  },

  async fetch() {
    return new Response(
      "daily-ai-cf-trigger is active (scheduled cron only; HTTP trigger disabled).\n",
      {
        status: 200,
        headers: { "Content-Type": "text/plain; charset=utf-8" },
      }
    );
  },
};
