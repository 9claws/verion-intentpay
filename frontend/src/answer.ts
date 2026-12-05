type Span = { kind: "text" | "strong" | "em" | "code"; text: string };
export type AnswerBlock = {
  kind: "paragraph" | "heading" | "ordered" | "bullets" | "code";
  rows: Span[][];
};

function spans(line: string): Span[] {
  const tokens: Span[] = [];
  let previous = 0;
  const syntax = /!?\[([^\]\n]+)\]\([^\n)]*\)|\*\*([^*\n]+)\*\*|__([^_\n]+)__|`([^`\n]+)`|\*([^*\n]+)\*|_([^_\n]+)_/g;
  for (const match of line.matchAll(syntax)) {
    if (match.index > previous) tokens.push({ kind: "text", text: line.slice(previous, match.index) });
    const [, label, bold, boldAlt, code, italic, italicAlt] = match;
    if (label) tokens.push({ kind: "text", text: label });
    else if (bold || boldAlt) tokens.push({ kind: "strong", text: bold || boldAlt });
    else if (code) tokens.push({ kind: "code", text: code });
    else tokens.push({ kind: "em", text: italic || italicAlt });
    previous = match.index + match[0].length;
  }
  if (previous < line.length) tokens.push({ kind: "text", text: line.slice(previous) });
  return tokens;
}

export function parseAnswer(message: string): AnswerBlock[] {
  const blocks: AnswerBlock[] = [];
  let active: AnswerBlock | undefined;
  let code: string[] | null = null;
  for (const input of message.split(/\r?\n/)) {
    const line = input.trim();
    if (line.startsWith("```")) {
      if (code) blocks.push({ kind: "code", rows: [[{ kind: "text", text: code.join("\n") }]] });
      code = code ? null : [];
      active = undefined;
      continue;
    }
    if (code) { code.push(input); continue; }
    if (!line) { active = undefined; continue; }
    const match = /^(#{1,6}\s+|[-*+]\s+|\d+[.)]\s+)(.*)$/.exec(line);
    const kind = !match ? "paragraph" : match[1].startsWith("#") ? "heading" :
      /^\d/.test(match[1]) ? "ordered" : "bullets";
    if (!active || active.kind !== kind || kind === "heading") {
      active = { kind, rows: [] };
      blocks.push(active);
    }
    active.rows.push(spans(match?.[2] ?? line));
  }
  if (code) blocks.push({ kind: "code", rows: [[{ kind: "text", text: code.join("\n") }]] });
  return blocks;
}
