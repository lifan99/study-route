import { useEffect, useState } from 'react';
import { message, projectUrl, request } from '../api/client';

type Preferences = {style: string; week_start: number};
const styles = [['standard', '标准'], ['questions', '多提问'], ['examples', '多举例']] as const;

function jsonPut(body: unknown) {
  return {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)};
}

export function TeachingPreferences({project, readOnly, active}: {project: string; readOnly: boolean; active: boolean}) {
  const base = projectUrl(project) + '/organizer';
  const [saved, setSaved] = useState<Preferences | null>(null);
  const [draft, setDraft] = useState<Preferences | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  useEffect(() => {
    if (!active || saved) return;
    let live = true;
    request<{settings: Preferences}>(base).then(board => {
      if (!live) return;
      setSaved(board.settings);
      setDraft(board.settings);
    }).catch(e => { if (live) setError(message(e)); });
    return () => { live = false; };
  }, [active, base, saved]);

  async function save() {
    if (!saved || !draft || busy || readOnly) return;
    setBusy(true);
    setError('');
    setNotice('');
    // Merge the saved value of the other field when only one preference changed.
    const body: Preferences = {
      style: draft.style !== saved.style ? draft.style : saved.style,
      week_start: draft.week_start !== saved.week_start ? draft.week_start : saved.week_start,
    };
    try {
      const next = await request<{settings?: Preferences}>(base + '/settings', jsonPut(body));
      const settings = next.settings ?? body;
      setSaved(settings);
      setDraft(settings);
      setNotice('已保存');
    } catch (e) {
      setError(message(e));
      try {
        const board = await request<{settings: Preferences}>(base);
        setSaved(board.settings);
        setDraft(board.settings);
      } catch {
        // Keep the original write error visible; the next attempt re-reads again.
      }
    } finally {
      setBusy(false);
    }
  }

  if (!active) return null;
  if (!saved || !draft) return <div className="preferences-form">
    {error && <p role="alert">{error}</p>}
    {!error && <p role="status">正在读取教学偏好…</p>}
  </div>;
  const changed = draft.style !== saved.style || draft.week_start !== saved.week_start;
  return <div className="preferences-form">
    <p className="muted small">此处只影响本工作区。选择教学风格与日历的每周首日，保存后会重新读取。</p>
    {error && <p role="alert">{error}</p>}
    <fieldset disabled={readOnly || busy} className="preferences-fields" aria-label="教学偏好">
      <label>教学风格
        <select value={draft.style} onChange={e => { setNotice(''); setDraft({...draft, style:e.target.value}); }}>
          {styles.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
      <label>日历周首日
        <select value={String(draft.week_start)} onChange={e => { setNotice(''); setDraft({...draft, week_start:Number(e.target.value)}); }}>
          <option value="1">星期一</option><option value="7">星期日</option>
        </select>
      </label>
      {!readOnly && <button type="button" className="primary" disabled={!changed || busy} onClick={() => void save()}>
        保存
      </button>}
      {notice && <p role="status">{notice}</p>}
    </fieldset>
  </div>;
}
