import type { ReasoningEffort } from './ChatReasoningChoice';

export const names: Record<string, string> = {
  chat: '资料问答',
  solve: '分步解题',
  book: '制作教材',
  research: '研究报告',
  diagram: '教学图示',
  audio: '双人音频',
};
export type Capability = { name: string; enabled: boolean; tools: string[]; reasoning_efforts?: ReasoningEffort[] };

export function ActivityCatalog({items, selected, onSelect}: {
  items: Capability[]; selected: string; onSelect: (name: string) => void;
}) {
  return <fieldset className="activity-catalog">
    <legend>选择活动</legend>
    <div className="activity-catalog-grid" role="group" aria-label="活动入口">
      {items.map(item => <button key={item.name} type="button" aria-pressed={selected === item.name}
        disabled={!item.enabled} onClick={() => onSelect(item.name)}>
        <strong>{names[item.name] || item.name}</strong>
        <small>{item.enabled ? '可用' : '未启用'}</small>
      </button>)}
    </div>
    <label>
      活动
      <select aria-label="活动" value={selected}
        onChange={event => onSelect(event.target.value)}>
        {items.map(item => <option key={item.name} value={item.name} disabled={!item.enabled}>
          {names[item.name] || item.name}{item.enabled ? '' : '（未启用）'}
        </option>)}
      </select>
    </label>
  </fieldset>;
}
