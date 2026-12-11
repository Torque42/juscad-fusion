import {katex} from "@mdit/plugin-katex";
import MarkdownIt, {type StateInline} from "markdown-it";

export const answerMarkdown = new MarkdownIt({html: false}).disable("image").use(katex, {
  delimiters: "all", trust: false, maxSize: 10, maxExpand: 1000,
});

type CodeSpan = {start: number; end: number};
const codeSpans = new WeakMap<StateInline, {start: number; limit: number; spans: CodeSpan[]}>();
const plainMarkdown = new MarkdownIt({html: false}).disable("image");
const ruler = plainMarkdown.inline.ruler;
// Reuse MarkdownIt's own backtick rule to account for escapes and link destinations.
const rulesWithCode = ruler.getRules("");
ruler.disable("backticks");
const otherRules = new Set(ruler.getRules(""));
const parseCode = rulesWithCode.find(rule => !otherRules.has(rule))!;
ruler.enable("backticks");
ruler.at("backticks", (state, silent) => {
  const start = state.pos;
  const count = state.tokens.length;
  const matched = parseCode(state, silent);
  if (matched && !silent && state.tokens.length > count && state.tokens.at(-1)?.type === "code_inline") {
    const {offset, spans} = state.env as {offset: number; spans: CodeSpan[]};
    spans.push({start: offset + start, end: offset + state.pos});
  }
  return matched;
});

function escaped(source: string, position: number) {
  let start = position;
  while (source[start - 1] === "\\") start--;
  return (position - start) % 2 === 1;
}

function inlineCodeSpans(state: StateInline) {
  const cached = codeSpans.get(state);
  if (cached && cached.start <= state.pos && cached.limit === state.posMax) return cached.spans;

  const spans: CodeSpan[] = [];
  const source = state.src.slice(state.pos, state.posMax);
  if (source.includes("`")) plainMarkdown.inline.parse(source, plainMarkdown, {offset: state.pos, spans}, []);
  codeSpans.set(state, {start: state.pos, limit: state.posMax, spans});
  return spans;
}

// A delimiter in prose cannot pair with a closing delimiter inside inline code.
answerMarkdown.inline.ruler.before("math_inline_bracket", "math_code_boundary", (state, silent) => {
  if (silent) return false;
  const source = state.src;
  const opener = source.startsWith("\\(", state.pos) ? "\\(" : source[state.pos];
  if (opener !== "\\(" && (opener !== "$" || source[state.pos + 1] === "$")) return false;
  const spans = inlineCodeSpans(state);
  if (!spans.length) return false;

  const marker = opener === "$" ? "$" : "\\)";
  let close = source.indexOf(marker, state.pos + opener.length);
  while (close !== -1 && close < state.posMax) {
    if (!escaped(source, close)) {
      const leftSpace = state.md.utils.isSpace(source.charCodeAt(close - 1));
      const rightSpace = close + 1 >= state.posMax || state.md.utils.isSpace(source.charCodeAt(close + 1));
      if (marker !== "$" || (!leftSpace && !/[\w$]/.test(source[close + 1] ?? ""))) break;
      if (!leftSpace || !rightSpace) return false;
    }
    close = source.indexOf(marker, close + marker.length);
  }
  if (close < 0 || close >= state.posMax) return false;

  let left = 0, right = spans.length;
  while (left < right) {
    const middle = (left + right) >>> 1;
    if (spans[middle].end <= close) left = middle + 1;
    else right = middle;
  }
  const span = spans[left];
  if (!span || span.start <= state.pos || close < span.start || span.end > state.posMax) return false;
  // TeX groups can contain literal backticks, including paired typographic quotes.
  let groupDepth = 0;
  for (let i = state.pos + opener.length; i < span.start; i++) {
    if (source[i] === "{" && !escaped(source, i)) groupDepth++;
    if (source[i] === "}" && !escaped(source, i)) groupDepth--;
  }
  if (groupDepth > 0) {
    codeSpans.delete(state);
    return false;
  }
  state.pending += opener === "$" ? "$" : "(";
  state.pos += opener.length;
  return true;
});

for (const kind of ["math_inline", "math_block"]) {
  const render = answerMarkdown.renderer.rules[kind];
  answerMarkdown.renderer.rules[kind] = (...args) => {
    try {
      return render(...args);
    } catch {
      const token = args[0][args[1]];
      const text = answerMarkdown.utils.escapeHtml(token.content);
      return token.block ? "<pre>" + text + "</pre>\n" : text;
    }
  };
}
