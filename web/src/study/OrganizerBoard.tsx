import { useState } from 'react';
import type { Board } from './Organizer';

const entryKinds: Record<string, string> = {task:'任务', favorite:'收藏', log:'学习交接'};

const states = [
  ['todo', '待办'], ['active', '进行中'], ['done', '已完成'], ['archived', '已归档'],
] as const;

export function OrganizerBoard({board, calendar, onState, onOpen, readOnly = false, busy = false}: {
  board: Board; calendar: boolean; onState: (id: string, state: string) => void;
  onOpen: (entry: Board['entries'][number]) => void; readOnly?: boolean; busy?: boolean;
}) {
  const [month, setMonth] = useState(() => new Date().toISOString().slice(0, 7));
  const [selected, setSelected] = useState('');
  if (!calendar) {
    return <div className="organizer-board" aria-label="学习看板">
      {states.map(([state, label]) => <section className="organizer-column" key={state} aria-label={label}>
        <h3>{label} <span className="count">{board.entries.filter(e => e.state === state).length}</span></h3>
        {board.entries.filter(e => e.state === state).map(e => <article className="organizer-entry" key={e.id}>
          <span className="entry-kind">{entryKinds[e.kind] || e.kind}</span>
          <strong>{e.title}</strong>
          {e.day && <small>{e.day}</small>}
          {e.note && <p>{e.note}</p>}
          <div className="organizer-entry-actions">
            {e.activity_id && <button type="button" onClick={() => onOpen(e)}>
              打开{e.revision ? `第 ${e.revision} 版` : ''}产物
            </button>}
            {!e.activity_id && e.url && <a href={e.url} target="_blank" rel="noreferrer">打开原版本</a>}
            <label>状态
              <select aria-label={'状态 ' + e.title} value={e.state} disabled={readOnly || busy}
                onChange={event => onState(e.id, event.target.value)}>
                {states.map(([value, text]) => <option key={value} value={value}>{text}</option>)}
              </select>
            </label>
          </div>
        </article>)}
        {!board.entries.some(e => e.state === state) && <p className="empty">这里还没有事项。</p>}
      </section>)}
    </div>;
  }
  const first = new Date(month + '-01T12:00:00');
  const days = new Date(first.getFullYear(), first.getMonth() + 1, 0).getDate();
  const weekStart = board.settings.week_start === 7 ? 7 : 1;
  const offset = (first.getDay() - weekStart + 7) % 7;
  const byDay = new Map<string, Board['entries']>();
  for (const entry of board.entries) if (entry.day) {
    const list = byDay.get(entry.day) || [];
    list.push(entry);
    byDay.set(entry.day, list);
  }
  const chosen = selected ? byDay.get(selected) || [] : [];
  return <div className="organizer-calendar">
    <div className="organizer-calendar-controls">
      <label>显示月份<input type="month" value={month}
        onChange={event => { if (event.target.value) { setMonth(event.target.value); setSelected(''); } }} /></label>
      <p className="muted small">按事项日期查看；无日期事项保留在学习看板。</p>
    </div>
    <div className="calendar-grid" role="grid" aria-label={month + ' 学习日历'}>
      {Array.from({length: 7}, (_, i) => <strong role="columnheader" key={'weekday' + i}>
        {'日一二三四五六'[(weekStart + i) % 7]}
      </strong>)}
      {Array.from({length: offset}, (_, i) => <span className="calendar-blank" key={'space' + i} />)}
      {Array.from({length: days}, (_, i) => {
        const date = month + '-' + String(i + 1).padStart(2, '0');
        const entries = byDay.get(date) || [];
        return <button type="button" key={date} aria-label={date} aria-pressed={selected === date}
          className={selected === date ? 'selected' : ''} onClick={() => setSelected(date)}>
          <span>{i + 1}</span>{entries.length > 0 && <small>{entries.length} 项</small>}
          {entries.slice(0, 2).map(entry => <span key={entry.id} className="calendar-title">{entry.title}</span>)}
        </button>;
      })}
      {Array.from({length: (7 - (days + offset) % 7) % 7}, (_, i) => <span className="calendar-blank" key={'end' + i} />)}
    </div>
    <section className="organizer-day" aria-label="所选日期事项">
      {selected ? <>
        <h3>{selected}</h3>
        {chosen.length ? chosen.map(e => <article className="organizer-entry" key={e.id}>
          <strong>{e.title}</strong>
          {e.note && <p>{e.note}</p>}
          {e.activity_id && <button type="button" onClick={() => onOpen(e)}>
            打开{e.revision ? `第 ${e.revision} 版` : ''}产物
          </button>}
          {!e.activity_id && e.url && <a href={e.url} target="_blank" rel="noreferrer">打开原版本</a>}
        </article>) : <p className="empty">这一天没有安排事项。</p>}
      </> : <p className="muted small">选择一个日期查看当天事项。</p>}
    </section>
  </div>;
}
