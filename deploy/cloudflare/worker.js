// Cloudflare cron Worker: starts the daily job-agent run on GitHub every day.
// GitHub's own `schedule:` trigger does not fire reliably for private repos on a free account,
// so this presses the "Run workflow" button through the GitHub API instead.
//
// Setup (Cloudflare dashboard, free plan), see docs/DAILY_CLOUD_RUN.md:
//   1. Workers & Pages -> Create -> Worker -> paste this file -> Deploy
//   2. Settings -> Variables and Secrets -> add Secret  GITHUB_TOKEN  (fine-grained token:
//      only the job-agent-runner repo, permission "Actions: Read and write")
//   3. Settings -> Triggers -> Cron Triggers -> add  15 10 * * *   (10:15 UTC = 15:45 IST)
//
// The Worker has no public endpoint: visiting its URL does nothing.

const REPO = "debasish218/job-agent-runner";
const WORKFLOW = "daily.yml";

async function startRun(env) {
  if (!env.GITHUB_TOKEN) throw new Error("GITHUB_TOKEN secret is not set");
  const res = await fetch(`https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "job-agent-cron",
    },
    body: JSON.stringify({ ref: "main" }),
  });
  if (res.status !== 204) {
    throw new Error(`GitHub answered ${res.status}: ${(await res.text()).slice(0, 300)}`);
  }
}

export default {
  async scheduled(event, env, ctx) {
    await startRun(env);              // a thrown error shows up in the Worker's logs / cron history
    console.log(`Daily run requested (${event.cron})`);
  },
  async fetch() {
    return new Response("Not found", { status: 404 });
  },
};
