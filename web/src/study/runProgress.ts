import { post, type TaskView } from '../api/client.ts';
import type { components } from '../api/generated';

export type RunPage = components['schemas']['RunPage'];
export type ChatRuntimeStatus = components['schemas']['ChatRuntimeStatus'];
export type ToolResponse = components['schemas']['ToolResponse'];
export type RunKind = RunPage['kind'];
export type RunState = RunPage['state'];
export type RunPosition = Pick<RunPage, 'cursor' | 'events'>;

export const runStates: Record<RunState, string> = {
  queued: '已排队', running: '正在执行', waiting: '等待回应', completed: '已完成',
  partial: '部分完成', failed: '执行失败', canceled: '已取消', interrupted: '执行中断',
};

export const runReasons: Record<string, string> = {
  web_search_empty: '网页检索没有找到可核对的结果', web_search_unavailable: '网页检索服务暂时不可用',
  web_search_not_allowed: '本次任务未获网页检索许可', web_search_revoked: '网页检索许可已撤销',
  waiting_model:'当前模型仅支持普通聊天。请更换支持工具调用的模型。', model_output_invalid:'模型答复未通过核验',
  budget_exhausted: '已达到本次运行的执行上限', model_unavailable: '模型暂时不可用',
  invalid_output: '生成内容未通过核对', source_gap: '报告有来源缺口', chapter_gap: '教材有未完成章节',
  unverified_evidence: '回答的引句或结论未通过原文核对',
  missing_evidence: '没有取得支撑报告正文的依据', scope_changed: '授权或材料范围已改变',
  material_changed: '请刷新后核对题目、课程和材料版本', interrupted: '执行者租约已到期', failed: '执行未能完成',
  clarification_required: '请补充说明后继续本次问答',
  conditions_unresolved: '题设条件未解决',
  external_result_unknown: '结果待核对', suggestion_invalid: '教学判读未通过核对',
  dispatch_not_started: '教学调用尚未发出', egress_denied: '教学模型外发未获准',
  worker_lost: '执行者租约已到期',
  execution_failed: '处理未能完成', confirm_proposal: '请确认成书提案', confirm_outline: '请确认目录',
};

export function runLabel(state:RunState,reason?:string | null) {
  if (reason === 'continued') return '已转入下一回合';
  if (reason === 'partial') return runStates.partial;
  return runStates[state];
}

export function taskState(task:TaskView) {
  if (task.pause_reason) {
    if (task.state === 'running') return '正在暂停';
    if (task.pause_reason === 'restart') return '等待继续';
    if (task.pause_reason === 'preempted') return '插队暂停';
    if (task.pause_reason === 'waiting_model') return '等待切换到支持工具的模型';
    if (task.pause_reason === 'authorization') return '等待核对授权';
    return '已暂停';
  }
  if (task.state === 'reconciliation_required') return '结果待核对';
  if (task.state === 'waiting_input') return task.pending?.kind === 'decision' ? '等待确认' : '等待回应';
  return runLabel(task.state as RunState,task.reason) || '待核对';
}

export function runUrl(project: string, kind: RunKind, id: string) {
  return project + '/runs/' + kind + '/' + encodeURIComponent(id);
}

export function respondToTool(base: string, runId: string, body: ToolResponse): Promise<RunPage> {
  return post<RunPage>(runUrl(base, 'activity', runId) + '/tool-response', body);
}

export function consumeEvents(position: RunPosition, incoming: RunPage['events']): RunPosition {
  const events = [...position.events, ...incoming].slice(-12).map(({seq, state}) => ({seq, state}));
  return {cursor: events.at(-1)?.seq ?? position.cursor, events};
}

export function restorePosition(raw: string | null): RunPosition {
  const empty = {cursor: 0, events: []};
  try {
    const parsed = JSON.parse(raw ?? 'null');
    if (!parsed || !Number.isSafeInteger(parsed.cursor) || parsed.cursor < 1 ||
        !Array.isArray(parsed.events) || !parsed.events.length || parsed.events.length > 12 ||
        parsed.events.length > parsed.cursor) return empty;
    const first = parsed.cursor - parsed.events.length + 1;
    if (!parsed.events.every((event: RunPage['events'][number], index: number) =>
      event && event.seq === first + index && Object.hasOwn(runStates, event.state))) return empty;
    return consumeEvents(empty, parsed.events);
  } catch {
    return empty;
  }
}

// 终态快照可能出现在第一页。调用者只有在消费完所有页后才停止观察。
export async function readRunUpdates(
  project: string, kind: RunKind, id: string, after: number, signal: AbortSignal,
  publish: (page: RunPage) => void,
  read: (url: string, signal: AbortSignal) => Promise<RunPage>,
): Promise<RunPage> {
  let cursor = after;
  for (;;) {
    signal.throwIfAborted();
    const page = await read(runUrl(project, kind, id) + '?after=' + cursor, signal);
    signal.throwIfAborted();
    if (
      page.run_id !== id || page.kind !== kind || !Object.hasOwn(runStates, page.state) ||
      !Number.isSafeInteger(page.last_seq) || !Array.isArray(page.events) || page.events.length > 100 ||
      page.events.some((event, i) => event.seq !== cursor + i + 1 || !Object.hasOwn(runStates, event.state)) ||
      page.cursor !== cursor + page.events.length || page.cursor > page.last_seq ||
      page.has_more !== (page.cursor < page.last_seq) || (page.has_more && !page.events.length)
    ) throw new Error('运行事件与上次读取的位置不一致');
    publish(page);
    if (!page.has_more) return page;
    cursor = page.cursor;
  }
}
