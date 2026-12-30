import { isValidElement, memo } from 'react';
import Markdown, {type Components} from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import rehypeKatex from 'rehype-katex';
import 'katex/dist/katex-swap.min.css';
import { CodeBlock } from './CodeBlock';
import { publicLink } from './publicLink';
import { texDelimiters } from './texDelimiters';
import './markdown.css';

const components: Components = {
  // Untrusted content cannot request images or turn a local path into a file action.
  img: ({alt}) => <>{alt}</>,
  a({href, children}) {
    const url = href && publicLink(href);
    return url ? <a href={url} target="_blank" rel="noreferrer">{children}</a> : <>{children}</>;
  },
  table: ({children}) => <div className="markdown-table"><table>{children}</table></div>,
  pre({children}) {
    if (!isValidElement<{className?:string; children?:string}>(children) ||
        children.type !== 'code' || typeof children.props.children !== 'string') {
      return <pre>{children}</pre>;
    }
    const language = children.props.className?.match(/\blanguage-(\S+)/)?.[1] ?? '';
    // Markdown appends one newline to the code element. Keep all author whitespace.
    const source = children.props.children.replace(/\n$/, '');
    return <CodeBlock language={language} source={source} />;
  },
};

export default memo(function MarkdownContent({text}: {text:string}) {
  return <Markdown components={components} remarkPlugins={[remarkGfm, remarkMath, texDelimiters]}
    rehypePlugins={[[rehypeKatex, {trust:false, maxSize:12, maxExpand:500, strict:'ignore'}]]}>
    {text}
  </Markdown>;
});
