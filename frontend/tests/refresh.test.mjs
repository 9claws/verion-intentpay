import { strict as assert } from "node:assert";
import test from "node:test";
import { readFileSync } from "node:fs";
import ts from "typescript";

const input = readFileSync(new URL("../src/refresh.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(input, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
});
const { pollWhileVisible, sectionResource } = await import(
  "data:text/javascript;base64," + Buffer.from(outputText).toString("base64")
);

test("the assistant and integrations make no section GETs, every other section loads one resource", () => {
  assert.equal(sectionResource.agent, undefined);
  assert.equal(sectionResource.integrations, undefined);
  assert.deepEqual(Object.values(sectionResource), ["overview", "intents", "catalog", "orders"]);
});

test("periodic refresh waits, pauses when hidden, avoids overlaps, and cleans up", async () => {
  let now = 0;
  let hidden = false;
  let scheduled;
  let visibility;
  let finish;
  let calls = 0;
  const timer = setTimeout(() => {}, 0);
  clearTimeout(timer);
  const stop = pollWhileVisible(() => {
    calls++;
    return new Promise(resolve => { finish = resolve; });
  }, 30, {
    now: () => now,
    hidden: () => hidden,
    later: callback => { scheduled = callback; return timer; },
    clear: () => { scheduled = undefined; },
    onVisibility: callback => { visibility = callback; return () => { visibility = undefined; }; },
  });
  assert.equal(calls, 0);
  hidden = true;
  visibility?.();
  assert.equal(scheduled, undefined);
  now = 70;
  hidden = false;
  visibility?.();
  const fire = scheduled;
  scheduled = undefined;
  fire?.();
  assert.equal(calls, 1);
  visibility?.();
  assert.equal(scheduled, undefined);
  finish?.();
  await Promise.resolve();
  assert.ok(scheduled);
  stop();
  assert.equal(scheduled, undefined);
  assert.equal(visibility, undefined);
});
