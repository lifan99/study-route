import { memo } from 'react';
import Markdown, {type Components} from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import rehypeKatex from 'rehype-katex';
import 'katex/dist/katex-swap.min.css';
import { publicLink } from './ChatWebSources';
import { texDelimiters } from './texDelimiters';

const components: Components = {
  // The answer can't request resources or turn a local path into a file action.
  img: ({alt}) => <>{alt}</>,
  a({href, children}) {
    const url = href && publicLink(href);
    return url ? <a href={url} target="_blank" rel="noreferrer">{children}</a> : <>{children}</>;
  },
  table: ({children}) => <div className="chat-table"><table>{children}</table></div>,
};

export default memo(function ChatAnswer({text}: {text:string}) {
  return <Markdown components={components} remarkPlugins={[remarkGfm, remarkMath, texDelimiters]}
    rehypePlugins={[[rehypeKatex, {trust:false, maxSize:12, maxExpand:500, strict:'ignore'}]]}>
    {text}
  </Markdown>;
});
