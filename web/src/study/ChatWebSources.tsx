export type ChatWebSource = {
  title: string;
  url: string;
  quote: string;
  version: string;
  provider: string;
};

function publicLink(value: string): string | undefined {
  try {
    const url = new URL(value);
    if (url.protocol === 'https:' || url.protocol === 'http:') return url.href;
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
              {href ? <a href={href} target="_blank" rel="noreferrer">{source.title}</a> : source.title}
              <blockquote className="verbatim">{source.quote}</blockquote>
              <small>检索服务 {source.provider} · 快照版本 <code>{source.version}</code></small>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
