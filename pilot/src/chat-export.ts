import MarkdownIt from "markdown-it";
import type {Turn} from "./chat";

const answerParser = new MarkdownIt({html: true});
// Detect images even when a different Markdown viewer allows other URL schemes.
answerParser.validateLink = () => true;

function markdownLabel(text: string) {
  return text.replace(/[\r\n]+/g, " ").trim().replace(/[\\`*_\[\]<>#~!|&+-]/g, "\\$&")
    .replace(/^(\d{1,9})([.)])(?=\s|$)/, "$1\\$2");
}

function literalBlock(text: string) {
  let length = 3;
  for (const match of text.matchAll(/~+/g)) length = Math.max(length, match[0].length + 1);
  const fence = "~".repeat(length);
  return fence + "\n" + text + (text.endsWith("\n") ? "" : "\n") + fence;
}

function answerBlock(source: string) {
  const environment: Parameters<typeof answerParser.parse>[1] = {};
  const tokens = answerParser.parse(source, environment);
  // Keep document-wide link references and markup Pilot disables local to the answer's source text.
  if (environment.references || tokens.some(token => token.type === "html_block" ||
    token.children?.some(child => child.type === "image" || child.type === "html_inline"))) {
    return literalBlock(source);
  }
  // A blockquote keeps an unfinished fence from absorbing later turns.
  return source.split(/\r\n?|\n/).map(line => "> " + line).join("\n");
}

export function chatMarkdown(title: string, turns: readonly Turn[]) {
  const sections = ["# " + markdownLabel(title)];
  for (const turn of turns) {
    sections.push("## You", literalBlock(turn.prompt));
    if (turn.images?.length) {
      sections.push("### Attachments", turn.images.map(image => "- " + markdownLabel(image.name)).join("\n"));
    }
    for (const steer of turn.steering ?? []) {
      sections.push(steer.model_step === null ? "### Run instruction (undelivered)" : "### Run instruction",
                    literalBlock(steer.prompt));
    }
    if (turn.tool_calls.length || turn.answer || turn.status !== "completed") sections.push("## JusCAD");
    if (turn.tool_calls.length) {
      const tools = turn.tool_calls.map(call => {
        const outcome = call.status === "unknown" ? "outcome unknown" : call.status.replaceAll("_", " ");
        return `- ${markdownLabel(call.name)} · ${markdownLabel(outcome)}`;
      });
      sections.push("### Tool calls", tools.join("\n"));
      for (const call of turn.tool_calls) {
        if (call.name !== "ask_user" || !call.arguments.question) continue;
        sections.push("### Clarification", literalBlock(call.arguments.question));
        const result = call.result as {answer?: string} | null;
        if (result?.answer) sections.push("**Your answer**", literalBlock(result.answer));
      }
    }
    if (turn.answer) sections.push(answerBlock(turn.answer));
    if (turn.status !== "completed") {
      sections.push("**Run status** · " + markdownLabel(turn.status.replaceAll("_", " ")));
    }
  }
  return sections.join("\n\n") + "\n";
}

export function chatMarkdownFilename(title: string) {
  const safe = title.replace(/[\u0000-\u001f\u007f<>:"/\\|?*]/g, " ").replace(/\s+/g, " ").trim();
  const short = Array.from(safe).slice(0, 60).join("").trimEnd();
  return `JusCAD - ${short || "chat"}.md`;
}
