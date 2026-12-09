import { availableParallelism } from "node:os";
import { expect, test } from "vitest";
import type { VitestPluginContext } from "vitest/node";
import config, { capTestWorkers, testWorkers } from "../vite.config";

// Never above vitest's own default (all CPUs but one when it runs once, half
// of them when it watches), never above 8.
test.each([
  [1, false, 1],
  [2, false, 1],
  [3, false, 2],
  [9, false, 8],
  [124, false, 8],
  [1, true, 1],
  [2, true, 1],
  [4, true, 2],
  [9, true, 4],
  [124, true, 8],
])("on %i CPUs, watching: %s, vitest runs %i workers", (cpus, watch, workers) => {
  expect(testWorkers(cpus, { watch })).toBe(workers);
});

test.each([
  [false, 0, testWorkers(availableParallelism(), { watch: false })],
  [true, 0, testWorkers(availableParallelism(), { watch: true })],
  [true, 3, 3],
])("watching: %s, given %i workers, the plugin leaves %i", (watch, given, workers) => {
  const vitest = { config: { watch, maxWorkers: given } };

  capTestWorkers().configureVitest?.({ vitest } as unknown as VitestPluginContext);

  expect(vitest.config.maxWorkers).toBe(workers);
});

test("the config caps its workers with the plugin", () => {
  expect(config.plugins?.flat()).toContainEqual(
    expect.objectContaining({ name: capTestWorkers().name }),
  );
  expect(config.test?.maxWorkers).toBeUndefined();
});
