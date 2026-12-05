export const sectionResource: Partial<Record<string, "overview" | "intents" | "catalog" | "orders">> = {
  overview: "overview", intents: "intents", catalog: "catalog", orders: "orders",
};

type PollEnvironment = {
  now: () => number;
  hidden: () => boolean;
  later: (callback: () => void, delay: number) => ReturnType<typeof setTimeout>;
  clear: (timer: ReturnType<typeof setTimeout>) => void;
  onVisibility: (callback: () => void) => () => void;
};

const browser: PollEnvironment = {
  now: Date.now,
  hidden: () => document.hidden,
  later: (callback, delay) => setTimeout(callback, delay),
  clear: timer => clearTimeout(timer),
  onVisibility: callback => {
    document.addEventListener("visibilitychange", callback);
    return () => document.removeEventListener("visibilitychange", callback);
  },
};

export function pollWhileVisible(task: () => Promise<void>, delay: number, env = browser) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let stopped = false;
  let running = false;
  let due = env.now() + delay;

  function schedule() {
    if (timer !== undefined) env.clear(timer);
    timer = undefined;
    if (stopped || running || env.hidden()) return;
    timer = env.later(tick, Math.max(0, due - env.now()));
  }

  async function tick() {
    timer = undefined;
    if (stopped || running || env.hidden()) return;
    running = true;
    try {
      await task();
    } finally {
      running = false;
      due = env.now() + delay;
      schedule();
    }
  }

  const detach = env.onVisibility(schedule);
  schedule();
  return () => {
    stopped = true;
    if (timer !== undefined) env.clear(timer);
    detach();
  };
}
