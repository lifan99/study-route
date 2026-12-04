import type { RunKind, RunPage } from '../../src/study/runProgress';

export function progressPage(
  kind: RunKind,
  id: string,
  history: RunPage['state'][],
  after = 0,
): RunPage {
  const state = history[history.length - 1];
  return {
    kind,
    run_id: id,
    state,
    reason: state === 'canceled' ? 'canceled' : null,
    has_checkpoint: true,
    usage: {},
    cursor: history.length,
    last_seq: history.length,
    has_more: false,
    events: history.slice(after).map((value, i) => ({ seq: after + i + 1, state: value })),
  };
}
