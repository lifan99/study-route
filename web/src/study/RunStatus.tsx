import { runReasons, runStates, type RunPage } from './runProgress';

export function RunStatus({page, events, error, reasonText, stateText}: {
  page: RunPage | null;
  events: RunPage['events'];
  error: string;
  reasonText?: string;
  stateText?: string;
}) {
  const reason = page?.reason && (reasonText ?? runReasons[page.reason]);
  return <>
    {page && <p role="status">
      {stateText ?? runStates[page.state]} · 已读事件 {page.cursor}/{page.last_seq}
      {page.has_checkpoint && ' · 有已保存记录'}
      {reason && ' · ' + reason}
      {page.usage.total_tokens !== undefined
        ? ' · 已报告 ' + page.usage.total_tokens + ' token'
        : Object.keys(page.usage).length === 0 && ' · 暂无用量回执'}
      {page.usage.total_tokens === undefined && page.usage.prompt_tokens !== undefined && ' · 输入 ' + page.usage.prompt_tokens + ' token'}
      {page.usage.total_tokens === undefined && page.usage.completion_tokens !== undefined && ' · 输出 ' + page.usage.completion_tokens + ' token'}
    </p>}
    {events.length > 0 && <details>
      <summary>最近状态变化</summary>
      <ol start={events[0].seq}>{events.map(event => <li key={event.seq}>{runStates[event.state]}</li>)}</ol>
    </details>}
    {error && <p role="alert">{error}</p>}
  </>;
}
