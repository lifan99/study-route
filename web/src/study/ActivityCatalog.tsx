import { Icon } from '../ui/Icon';
import type { ReasoningEffort } from './ChatReasoningChoice';

export const names: Record<string, string> = {
  chat: '资料问答',
  solve: '分步解题',
  book: '制作教材',
  research: '研究报告',
  diagram: '教学图示',
  audio: '双人音频',
};
const activities = {
  chat: ['chat', '结合所选资料提问'],
  solve: ['route', '逐步梳理解题思路'],
  book: ['book', '从目录开始制作教材'],
  research: ['notes', '从研究提案整理报告'],
  diagram: ['diagram', '用图示梳理知识关系'],
  audio: ['audio', '用双人对谈讲解材料'],
} as const;

const order = Object.keys(activities);
function rank(kind: string) {
  const index = order.indexOf(kind);
  return index === -1 ? order.length : index;
}

function activityInfo(kind: string) {
  return Object.hasOwn(activities, kind) ? activities[kind as keyof typeof activities] : undefined;
}

export function ActivityGlyph({kind}: {kind: string}) {
  return <span className="activity-glyph" data-kind={kind}>
    <Icon name={activityInfo(kind)?.[0] ?? 'file'} size={23} />
  </span>;
}

export type Capability = { name: string; enabled: boolean; tools: string[]; reasoning_efforts?: ReasoningEffort[] };

export function ActivityCatalog({items, selected, onSelect}: {
  items: Capability[]; selected: string; onSelect: (name: string) => void;
}) {
  const catalog = [...items].sort((a, b) => rank(a.name) - rank(b.name));
  const current = catalog.find(item => item.name === selected);
  const unavailable = catalog.filter(item => !item.enabled);
  return <fieldset className="activity-catalog">
    <div className="activity-picker">
      <ActivityGlyph kind={selected} />
      <label>
        <select aria-label="活动" value={selected} onChange={event => onSelect(event.target.value)}>
          {!current && <option value={selected} disabled>选择活动</option>}
          {catalog.map(item => <option key={item.name} value={item.name} disabled={!item.enabled}>
            {names[item.name] || item.name}{item.enabled ? '' : '（未启用）'}
          </option>)}
        </select>
        {current?.enabled && <small>{activityInfo(selected)?.[1]}</small>}
      </label>
    </div>
    {!!unavailable.length && <details className="activity-unavailable">
      <summary>未启用的活动 · {unavailable.length}</summary>
      <ul>{unavailable.map(item => <li key={item.name}>
        <ActivityGlyph kind={item.name} />
        <span>{names[item.name] || item.name}<small>{activityInfo(item.name)?.[1]}</small></span>
      </li>)}</ul>
    </details>}
  </fieldset>;
}
