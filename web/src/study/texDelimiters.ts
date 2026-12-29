import type {} from 'micromark-extension-math';
import type {} from 'remark-parse';
import type {Root} from 'mdast';
import type {Construct, State} from 'micromark-util-types';
import {markdownLineEnding} from 'micromark-util-character';
import type {Plugin} from 'unified';
import {visit} from 'unist-util-visit';

// Recognize TeX delimiters before Markdown consumes the backslash as an escape.
// A text construct runs outside code spans and fences. An unmatched opener falls
// back to normal Markdown. Keep the delimiters until we know the display mode.
const backslash = 92;
const tex: Construct = {
  tokenize(effects, ok, nok) {
    let closing: number;
    let escaped = false;
    const body: State = code => {
      if (code === null) return nok(code);
      // Micromark stitches paragraphs back together one physical line at
      // a time, including inside display math. Each break needs its own token.
      if (markdownLineEnding(code)) {
        effects.exit('mathTextData');
        effects.enter('lineEnding');
        effects.consume(code);
        effects.exit('lineEnding');
        escaped = false;
        return next => {
          effects.enter('mathTextData');
          return body(next);
        };
      }
      effects.consume(code);
      if (escaped && code === closing) {
        effects.exit('mathTextData');
        effects.exit('mathText');
        return ok;
      }
      escaped = !escaped && code === backslash;
      return body;
    };
    return code => {
      effects.enter('mathText');
      effects.enter('mathTextData');
      effects.consume(code);
      return open => {
        if (open !== 40 && open !== 91) return nok(open); // ( or [
        closing = open === 40 ? 41 : 93;
        effects.consume(open);
        return body;
      };
    };
  },
};

export const texDelimiters: Plugin<[], Root> = function () {
  const data = this.data();
  (data.micromarkExtensions ??= []).push({text: {[backslash]: tex}});
  return (tree, file) => {
    const source = String(file);
    visit(tree, 'inlineMath', node => {
      const start = node.position?.start.offset;
      if (start === undefined || !node.data) return;
      const open = source.slice(start, start + 2);
      if (open === '\\(' || open === '\\[') {
        node.value = node.value.slice(2, -2).trim();
        node.data.hChildren = [{type:'text', value:node.value}];
      }
      if (open === '\\[' || open === '$$') {
        node.data.hProperties = {className:['math-display']};
      }
    });
  };
};
