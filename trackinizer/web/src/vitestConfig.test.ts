import { availableParallelism } from "node:os";
import { expect, test } from "vitest";
import config, { testWorkers } from "../vite.config";

// Never above vitest's own default (a fork per CPU but one), never above 8.
test.each([
  [1, 1],
  [2, 1],
  [3, 2],
  [9, 8],
  [124, 8],
])("on %i CPUs vitest runs %i workers", (cpus, workers) => {
  expect(testWorkers(cpus)).toBe(workers);
});

test("the config runs the workers this host's CPUs allow", () => {
  expect(config.test?.maxWorkers).toBe(testWorkers(availableParallelism()));
});
