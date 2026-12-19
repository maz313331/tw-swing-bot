/**
 * Cloudflare Worker 備案：
 * 1. Cron Trigger（週一至週五台灣時間 16:40）準時觸發 GitHub Actions，避免 GitHub 排程延遲。
 * 2. 輕量 Webhook 入口（可選擇用於轉發 Telegram 指令）。
 *
 * 所需環境變數（Secrets，於 Cloudflare Dashboard 或 wrangler secret put 設定）：
 * - GITHUB_TOKEN: 具 repo / workflow 權限的 GitHub Fine-grained PAT
 * - GITHUB_OWNER: GitHub 帳號或組織名稱
 * - GITHUB_REPO: Repository 名稱（例如 tw-swing-bot）
 * - GITHUB_WORKFLOW: Workflow 檔名（預設 daily_schedule.yml）
 * - GITHUB_REF: 分支名稱（預設 main）
 * - TELEGRAM_BOT_TOKEN: （選填）若啟用 Webhook 時用於回覆訊息
 */

async function triggerGithubWorkflow(env) {
  const workflow = env.GITHUB_WORKFLOW || "daily_schedule.yml";
  const ref = env.GITHUB_REF || "main";
  const url = `https://api.github.com/repos/${env.GITHUB_OWNER}/${env.GITHUB_REPO}/actions/workflows/${workflow}/dispatches`;

  const resp = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "tw-swing-bot-cf-worker",
      "X-GitHub-Api-Version": "2022-11-28",
    },
    body: JSON.stringify({ ref }),
  });

  if (!resp.ok) {
    const errText = await resp.text();
    throw new Error(`GitHub dispatch failed (${resp.status}): ${errText}`);
  }
  return true;
}

export default {
  // 週一至週五 UTC 08:40 = 台灣時間 16:40 準時觸發
  async scheduled(_event, env, ctx) {
    ctx.waitUntil(triggerGithubWorkflow(env));
  },

  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return new Response(JSON.stringify({ status: "ok", mode: "cloudflare-backup" }), {
        headers: { "Content-Type": "application/json; charset=utf-8" },
      });
    }

    // 手動測試觸發：POST /trigger?token=<WORKER_SECRET>
    if (url.pathname === "/trigger" && request.method === "POST") {
      const token = url.searchParams.get("token") || "";
      if (!env.WORKER_SECRET || token !== env.WORKER_SECRET) {
        return new Response(JSON.stringify({ status: "forbidden" }), { status: 403 });
      }
      await triggerGithubWorkflow(env);
      return new Response(JSON.stringify({ status: "dispatched" }), { status: 202 });
    }

    return new Response("TW-Swing-Bot Cloudflare Backup Worker", { status: 200 });
  },
};
