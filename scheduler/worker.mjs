const workflow =
  "https://api.github.com/repos/YuvrajDoshi01/job-assistant/actions/workflows/job-assistant.yml";

const SLOTS = new Map([
  [5, { minute: 2, batch: "1" }],
  [13, { minute: 10, batch: "2" }],
  [20, { minute: 17, batch: "3" }],
  [28, { minute: 25, batch: "4" }],
  [35, { minute: 32, batch: "1" }],
  [43, { minute: 40, batch: "2" }],
  [50, { minute: 47, batch: "3" }],
  [58, { minute: 55, batch: "4" }],
]);

export function resolveSlot(scheduledTime) {
  const date = new Date(scheduledTime);
  const entry = SLOTS.get(date.getUTCMinutes());
  if (!entry) return null;
  const slot = new Date(date);
  slot.setUTCMinutes(entry.minute, 0, 0);
  return { slot, inputs: { scan_mode: "full", greenhouse_batch: entry.batch } };
}

export async function dispatchIfMissing(token, scheduledTime, fetchRun = fetch) {
  if (!token) throw new Error("Missing GITHUB_WORKFLOW_TOKEN secret");

  const resolved = resolveSlot(scheduledTime);
  if (!resolved) return "Not a scheduled fallback slot";
  const { slot, inputs } = resolved;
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
    if (!SLOTS.has(new Date(controller.scheduledTime).getUTCMinutes())) return;
    console.log(await dispatchIfMissing(env.GITHUB_WORKFLOW_TOKEN, controller.scheduledTime));
  },
};
