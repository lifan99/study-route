import { lazy, Suspense, useEffect, useRef, useState, type ComponentType } from 'react';
import { Icon } from './Icon';

type Snippet = {language:string; source:string};
// Large pasted files should remain readable and copyable without tokenizing them.
const maxHighlightLength = 32 * 1024;
const HighlightedCode = lazy<ComponentType<Snippet>>(() => import('./HighlightedCode').catch(() => ({
  default: ({source}: Snippet) => <>{source}</>,
})));

export function CodeBlock({language, source}: Snippet) {
  const code = useRef<HTMLElement>(null);
  const [notice, setNotice] = useState('');
  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(''), 2500);
    return () => window.clearTimeout(timer);
  }, [notice]);

  async function copy() {
    try {
      await navigator.clipboard.writeText(source);
      setNotice('已复制');
    } catch {
      if (code.current) window.getSelection()?.selectAllChildren(code.current);
      setNotice('请手动复制');
    }
  }

  return <div className="code-block">
    <div className="code-tools">
      <span>{language || '代码'}</span>
      <button type="button" className="copy-code" onClick={copy} aria-live="polite">
        <Icon name={notice === '已复制' ? 'check' : 'copy'} size={15} />
        {notice || '复制代码'}
      </button>
    </div>
    <pre tabIndex={0}><code ref={code}>
      {language && source.length <= maxHighlightLength
        ? <Suspense fallback={source}><HighlightedCode language={language} source={source} /></Suspense>
        : source}
    </code></pre>
  </div>;
}
