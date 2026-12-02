import { runTick } from "./tick.js";

export async function schedulerTick(deps: Parameters<typeof runTick>[0]): Promise<void> {
  await runTick(deps);
}
