import { SourceLink } from '../materials/SourceLink';
import { workspaceFileUrl } from '../api/client';

export type ChatWebSource = {
  title: string;
  url: string;
  quote: string;
  version: string;
  provider: string;
  kind?: 'page' | 'summary';
  web_id?: string;
  citation_index?: number;
  date?: string;
  truncated?: boolean;
};

export type ChatFileSource = {
  file_id: string; path: string; version: number; offset: number; quote: string; citation_index: number;
};

export function publicLink(value: string): string | undefined {
  try {
    const url = new URL(value);
    if (!url.username && !url.password && (url.protocol === 'https:' || url.protocol === 'http:')) return url.href;
  } catch {
    // Keep the saved quote readable when a historical URL is incomplete.
  }
}

export function ChatWebSources({sources}: {sources?: ChatWebSource[]}) {
  if (!sources?.length) return null;
  return (
    <section className="chat-web-snapshot" aria-label="本轮网页来源快照">
      <h4>本轮网页来源快照</h4>
      <ul className="sources">
        {sources.map((source, index) => {
          const href = publicLink(source.url);
          return (
            <li key={index}>
              {source.citation_index !== undefined && <small>[{source.citation_index + 1}] </small>}
              {href ? <a href={href} target="_blank" rel="noreferrer">{source.title}</a> : source.title}
              <small> · {source.kind === 'page' ? '已读正文' : '仅摘要'}
                {source.truncated && '（已截断）'}{source.date && ' · ' + source.date}</small>
              <blockquote className="verbatim">{source.quote}</blockquote>
              <details>
                <summary>快照详情</summary>
                <small>检索服务 {source.provider} · 快照版本 <code>{source.version}</code></small>
              </details>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

export function ChatFileSources({base, sources, returnLabel}: {base: string; sources?: ChatFileSource[]; returnLabel?: string}) {
  if (!sources?.length) return null;
  return <section aria-label="本轮工作区文件来源">
    <h4>工作区文件</h4>
    <ul className="sources">
      {sources.map(ref => <li key={ref.citation_index}>
        <small>[{ref.citation_index + 1}] </small>
        <SourceLink returnLabel={returnLabel} title={ref.path} href={workspaceFileUrl(base, ref.file_id, ref.version)}>
          {ref.path} · 版本 {ref.version} · 字符 {ref.offset}
        </SourceLink>
        <blockquote className="verbatim">{ref.quote}</blockquote>
      </li>)}
    </ul>
  </section>;
}
