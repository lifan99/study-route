import { useEffect, useState } from 'react';
import { checkedResponse, message } from '../api/client';
import { MarkdownBody } from '../ui/MarkdownBody';

export function isMarkdownFile(path: string) {
  return /\.md$/i.test(path);
}

// A saved-file receipt has no body. Fetch only the approved version when opened.
export function MarkdownFile({url}: {url:string}) {
  const [text, setText] = useState<string>();
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    const {signal} = controller;
    checkedResponse(url, {signal}).then(response => response.text())
      .then(value => { if (!signal.aborted) setText(value); })
      .catch(reason => { if (!signal.aborted) setError(message(reason)); });
    return () => controller.abort();
  }, [url]);
  return <article className="saved-markdown">
    {error ? <p role="alert">{error}</p> : text === undefined
      ? <p role="status">正在读取文件…</p> : <MarkdownBody text={text} />}
  </article>;
}
