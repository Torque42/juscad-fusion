import assert from "node:assert/strict";
import test from "node:test";
import {answerMarkdown} from "../src/answer-markdown.ts";

test("renders volume equations once the delimiter closes", () => {
  const partial = String.raw`The volume is \(V = \pi(4.4\,\text{mm})^2(16\,\text{mm})`;
  assert.doesNotMatch(answerMarkdown.render(partial), /class="katex"/);
  assert.match(answerMarkdown.render(partial + String.raw`\).`), /class="katex"/);
  assert.match(answerMarkdown.render(String.raw`\[\frac{1}{2}\]`), /class="katex-display"/);
  assert.match(answerMarkdown.render("$a^2$."), /class="katex"/);
  assert.match(answerMarkdown.render("$$a^2$$"), /class="katex-display"/);
});

test("math delimiters respect Markdown code spans and TeX quotes", () => {
  const currency = "The estimate is $5. Use `grep 'foo$'`.";
  assert.match(answerMarkdown.render(currency), /\$5\. Use <code>grep 'foo\$'<\/code>/);
  const bracket = "Literal \\( before `literal \\)`.";
  assert.match(answerMarkdown.render(bracket), /\( before <code>literal \\\)<\/code>/);
  const escapedOpener = "The estimate is $5. Use " + String.fromCharCode(92) + "``grep 'foo$'`.";
  assert.match(answerMarkdown.render(escapedOpener), /\$5\. Use `<code>grep 'foo\$'<\/code>/);
  assert.match(answerMarkdown.render("[Example](/foo`bar) " + currency), /\$5\. Use <code>grep 'foo\$'<\/code>/);
  for (const content of ["back`tick", "``beam''", "use `x` literally"]) {
    assert.match(answerMarkdown.render(String.raw`\(\text{${content}}\)`), /class="katex"/);
  }
  const quotes = "$\\text{``beam''}$ and $\\text{``plate''}$";
  assert.equal((answerMarkdown.render(quotes).match(/class="katex"/g) ?? []).length, 2);
  const mixed = "\\(\\text{back`tick}\\). " + currency;
  assert.match(answerMarkdown.render(mixed), /class="katex".*<code>grep 'foo\$'<\/code>/s);
});

test("an excessive equation falls back safely without affecting adjacent math", () => {
  const longEquation = "\\(" + "e^{".repeat(2500) + "<math-check>" + "}".repeat(2500) + "\\)";
  const rendered = answerMarkdown.render(longEquation + " and $x^2$.");
  assert.doesNotMatch(rendered, /<math-check>/);
  assert.match(rendered, /&lt;math-check&gt;/);
  assert.equal((rendered.match(/class="katex"/g) ?? []).length, 1);
});
