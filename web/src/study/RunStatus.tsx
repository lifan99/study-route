import { runLabel, runReasons, type RunPage } from './runProgress';

export function RunStatus({page, events, error, reasonText, stateText}: {
  page: RunPage | null;
  events: RunPage['events'];
  error: string;
  reasonText?: string;
  stateText?: string;
}) {
  const reason = page?.reason && (reasonText ?? runReasons[page.reason]);
  const runtime = page?.chat_runtime;
  const compact = !page?.has_more && !!(runtime?.plan || runtime?.pending || runtime?.effects?.length);
  const details = page && <>
    已读事件 {page.cursor}/{page.last_seq}
    {page.has_checkpoint && ' · 有已保存记录'}
    {!compact && reason && ' · ' + reason}
    {page.usage.total_tokens !== undefined
      ? ' · 已报告 ' + page.usage.total_tokens + ' token'
      : Object.keys(page.usage).length === 0 && ' · 暂无用量回执'}
    {page.usage.total_tokens === undefined && page.usage.prompt_tokens !== undefined && ' · 输入 ' + page.usage.prompt_tokens + ' token'}
    {page.usage.total_tokens === undefined && page.usage.completion_tokens !== undefined && ' · 输出 ' + page.usage.completion_tokens + ' token'}
  </>;
  return <>
    {page && <p role="status">
      {stateText ?? runLabel(page.state,page.reason)}
      {compact ? reason && ' · ' + reason : <> · {details}</>}
    </p>}
    {(events.length > 0 || compact) && <details>
      <summary>最近状态变化</summary>
      {compact && <p>{details}</p>}
      {events.length > 0 && <ol start={events[0].seq}>{events.map(event => <li key={event.seq}>{runLabel(event.state,event.seq === page?.last_seq ? page.reason : null)}</li>)}</ol>}
    </details>}
    {error && <p role="alert">{error}</p>}
  </>;
}
