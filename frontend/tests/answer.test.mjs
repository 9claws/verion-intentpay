import { strict as assert } from "node:assert";
import test from "node:test";
import { readFileSync } from "node:fs";
import ts from "typescript";

const { outputText } = ts.transpileModule(readFileSync(new URL("../src/answer.ts", import.meta.url), "utf8"), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
});
const { parseAnswer } = await import("data:text/javascript;base64," + Buffer.from(outputText).toString("base64"));

test("formats basic Markdown and treats HTML and links as text", () => {
  const blocks = parseAnswer("## Итог\n\n- **Цена** _в бюджете_\n- [Ссылка](javascript:alert)\n\n<img onerror=alert src=x>");
  assert.deepEqual(blocks.map(block => block.kind), ["heading", "bullets", "paragraph"]);
  assert.deepEqual(blocks[1].rows[0].map(span => span.kind), ["strong", "text", "em"]);
  assert.deepEqual(blocks[1].rows[1], [{ kind: "text", text: "Ссылка" }]);
  assert.deepEqual(blocks[2].rows[0], [{ kind: "text", text: "<img onerror=alert src=x>" }]);
});
