const workflow =
  "https://api.github.com/repos/YuvrajDoshi01/job-assistant/actions/workflows/job-assistant.yml";

export async function dispatchIfMissing(token, scheduledTime, fetchRun = fetch) {
  if (!token) throw new Error("Missing GITHUB_WORKFLOW_TOKEN secret");

  const slot = new Date(scheduledTime);
  slot.setUTCMinutes(7, 0, 0);
  const hour = slot.getUTCHours();
  const inputs = hour % 6 === 0
    ? { scan_mode: "full", greenhouse_batch: String(hour / 6 + 1) }
    : { scan_mode: "quick" };
  const headers = {
    Accept: "application/vnd.github+json",
    Authorization: `Bearer ${token}`,
    "User-Agent": "job-assistant-cron",
  };
  const runs = await fetchRun(`${workflow}/runs?branch=main&per_page=1`, {
    headers, redirect: "manual",
  });
  if (!runs.ok) throw new Error(`GitHub run history returned HTTP ${runs.status}`);

  const { workflow_runs: history } = await runs.json();
  if (history.some((run) => Date.parse(run.created_at) >= slot.getTime())) {
    return "A GitHub run already exists for this slot";
  }

  const dispatch = await fetchRun(`${workflow}/dispatches`, {
    method: "POST",
    headers: { ...headers, "Content-Type": "application/json" },
    redirect: "manual",
    body: JSON.stringify({ ref: "main", inputs }),
  });
  if (!dispatch.ok) throw new Error(`GitHub dispatch returned HTTP ${dispatch.status}`);
  return "GitHub accepted a new workflow run";
}

export default {
  async scheduled(controller, env) {
    if (new Date(controller.scheduledTime).getUTCMinutes() !== 12) return;
    console.log(await dispatchIfMissing(env.GITHUB_WORKFLOW_TOKEN, controller.scheduledTime));
  },
};
