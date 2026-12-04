import { useRef, useState, type PointerEvent } from 'react';
import { imageToolUrl, message, request, type OcrPreview, type Citation } from '../api/client';

type Box = NonNullable<Citation['box']>;
const all: Box = [0, 0, 100, 100];
const labels = ['左边界（%）', '上边界（%）', '右边界（%）', '下边界（%）'];

export function ImageRegion({ edition, name }: { edition: string; name: string }) {
  const [open, setOpen] = useState(false);
  const [bounds, setBounds] = useState<Box>(all);
  const [draft, setDraft] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const start = useRef<[number, number] | null>(null);
  const [left, top, right, bottom] = bounds;
  const valid = bounds.every(v => Number.isFinite(v) && v >= 0 && v <= 100) && left < right && top < bottom;
  const box: Box = [left / 100, top / 100, right / 100, bottom / 100];
  function update(next: Box) {
    setBounds(next);
    setDraft(null);
    setError('');
  }
  function position(event: PointerEvent<HTMLDivElement>): [number, number] {
    const rect = event.currentTarget.getBoundingClientRect();
    const percent = (value: number) => Math.round(Math.max(0, Math.min(100, value)));
    return [percent((event.clientX - rect.left) * 100 / rect.width),
            percent((event.clientY - rect.top) * 100 / rect.height)];
  }
  function drag(event: PointerEvent<HTMLDivElement>) {
    if (!start.current || busy) return;
    const [x, y] = position(event);
    const [x0, y0] = start.current;
    update([Math.min(x, x0), Math.min(y, y0), Math.max(x, x0), Math.max(y, y0)]);
  }
  async function recognize() {
    if (!valid || busy) return;
    setBusy(true); setDraft(null); setError('');
    try {
      const result = await request<OcrPreview>(imageToolUrl(edition, 'ocr', box), { method: 'POST' });
      setDraft(result.text);
    } catch (e) { setError(message(e)); }
    finally { setBusy(false); }
  }
  return <div className="image-region">
    <button className="inline-button" aria-expanded={open} onClick={() => setOpen(!open)}>
      {open ? '收起图片区域' : '选择图片区域'}
    </button>
    {open && <div>
      <p className="muted small">在图上拖选，或输入相对边界。默认选择整张图。</p>
      <div className="region-canvas" onPointerDown={e => {
        if (busy || e.button !== 0) return;
        e.currentTarget.setPointerCapture(e.pointerId);
        start.current = position(e);
      }} onPointerMove={drag} onPointerUp={e => {
        if (start.current && position(e).some((n, i) => n !== start.current![i])) drag(e);
        start.current = null;
      }} onPointerCancel={() => { start.current = null; }}>
        <img src={edition + '/image'} draggable={false} alt={name}/>
        {valid && <span aria-hidden="true" style={{left:left+'%',top:top+'%',width:(right-left)+'%',height:(bottom-top)+'%'}}/>}
      </div>
      <fieldset disabled={busy}><legend>识别范围</legend>{labels.map((label, i) =>
        <label key={label}>{label}<input type="number" min="0" max="100" step="1"
          value={Number.isNaN(bounds[i]) ? '' : bounds[i]} onChange={e => {
            const next: Box = [...bounds];
            next[i] = e.target.valueAsNumber;
            update(next);
          }}/></label>)}</fieldset>
      {!valid && <p className="error">请选择有宽度和高度的范围，边界须在 0 到 100 之间。</p>}
      <div className="quality-actions">
        <button className="inline-button" disabled={busy || !valid} onClick={recognize}>
          {busy ? '正在本机识别…' : '识别所选区域文字'}</button>
        <button className="inline-button" disabled={busy} onClick={() => update(all)}>恢复整图</button>
        {valid && <a href={imageToolUrl(edition, 'view', box)} target="_blank" rel="noreferrer">打开选区</a>}
      </div>
      {draft !== null && <div role="status"><strong>待核对文字</strong><p className="verbatim">{draft || '未识别出文字。'}</p></div>}
      {error && <p role="alert" className="error">{error}</p>}
    </div>}
  </div>;
}
