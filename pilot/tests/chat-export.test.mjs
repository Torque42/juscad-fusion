import assert from "node:assert/strict";
import test from "node:test";
import MarkdownIt from "markdown-it";
import {chatMarkdown, chatMarkdownFilename} from "../src/chat-export.ts";

const renderer = new MarkdownIt({html: true});
renderer.validateLink = () => true;
const turn = (prompt, answer, fields = {}) => ({prompt, answer, status: "completed", tool_calls: [], ...fields});

test("keeps unfinished Markdown fences inside their own messages", () => {
  const transcript = chatMarkdown("Gear review", [
    turn("## Literal prompt\n~~~~", "An example\r```js\rconst incomplete = true;"),
    turn("Next question", "**Next answer**"),
  ]);
  const html = renderer.render(transcript);
  assert.match(html, /<code>## Literal prompt\n~~~~/);
  assert.equal(html.match(/<h2>You<\/h2>/g)?.length, 2);
  assert.match(html, /<strong>Next answer<\/strong>/);
});

test("preserves literal attachment labels and isolates reference links and remote markup", () => {
  const transcript = chatMarkdown("Gear review", [
    turn("Check the drawing", "[Drawing][1]\n\n[1]: https://example.com/front", {
      images: [{name: "- front  view.png"}, {name: "1. &copy;.png"}],
      tool_calls: [{name: "save_design", status: "unknown"}],
    }),
    turn("And the back?", "[Drawing][1]\n\n[1]: https://example.com/back"),
    turn("What changed?", "![Preview](file:///tmp/view.png)"),
    turn("Any other views?", '<img src="https://example.com/other.png">'),
  ]);
  const html = renderer.render(transcript);
  assert.match(html, /<li>- front  view\.png<\/li>/);
  assert.match(html, /<li>1\. &amp;copy;\.png<\/li>/);
  assert.match(html, /<li>save_design · outcome unknown<\/li>/);
  assert.doesNotMatch(html, /<(?:img|a)\b/);
  assert.ok(transcript.includes("https://example.com/front") && transcript.includes("https://example.com/back"));
  assert.equal(chatMarkdownFilename("Gear / check: α"), "JusCAD - Gear check α.md");
});

test("includes the clarification and its accepted answer as literal text", () => {
  const transcript = chatMarkdown("Housing review", [
    turn("Make a plan", "Planned.", {
      tool_calls: [{
        name: "ask_user", status: "completed", arguments: {question: "Which housing?"}, result: {answer: "<Front> ~~~"},
      }],
    }),
  ]);
  const html = renderer.render(transcript);
  assert.match(html, /<code>Which housing\?\n<\/code>/);
  assert.match(html, /<code>&lt;Front&gt; ~~~\n<\/code>/);
  assert.match(html, /<blockquote>\s*<p>Planned\.<\/p>/);
});
