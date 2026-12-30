import { memo } from 'react';
import { Fragment, jsx, jsxs } from 'react/jsx-runtime';
import { toJsxRuntime } from 'hast-util-to-jsx-runtime';
import { common, createLowlight } from 'lowlight';

const highlighter = createLowlight(common);

export default memo(function HighlightedCode({language, source}: {language:string; source:string}) {
  if (!highlighter.registered(language)) return source;
  try {
    // Render the token tree as React nodes. Never parse the student's code as HTML.
    return toJsxRuntime(highlighter.highlight(language, source), {Fragment, jsx, jsxs});
  } catch {
    return source;
  }
});
