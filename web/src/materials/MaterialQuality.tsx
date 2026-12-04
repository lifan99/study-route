import { useState } from 'react';
import { message, pageToolUrl, request, unitViewUrl } from '../api/client';
import type { MaterialPreview, OcrPreview, PageIssue, QualityReport } from '../api/client';

const labels: Record<PageIssue['kind'], string> = {
  needs_ocr: '扫描页，请对照原图核对文字。',
  image: '图片内容待核对。',
  reading_order: '分栏或段落的阅读顺序待核对。',
  table: '请核对表格的行、列和单位。',
  formula: '请核对公式的符号、上下标和排版。',
  drawing: '图形中的关系待核对。',
  encoding: '文字编码异常，请核对原字。',
  unsupported_layout: '当前解析器无法确认这处版面。',
  legacy: '旧版导入，版面尚未评估。重新导入原件可检查。',
  blank: '空白页。',
};

function IssueRow({ edition, issue, preview }: { edition: string; issue: PageIssue; preview?: MaterialPreview }) {
  const { page, box, kind } = issue;
  const [busy, setBusy] = useState(false);
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState('');
  async function recognize() {
    setBusy(true);
    setError('');
    try {
      const result = await request<OcrPreview>(pageToolUrl(edition, page, 'ocr', box), { method: 'POST' });
      setText(result.text);
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(false);
    }
  }
  return (
    <li>
      <span>{labels[kind]}</span>
      <div className="quality-actions">
        {(preview === 'structure' || preview === 'image') && <a href={preview === 'image' ? edition + '/image'
          : unitViewUrl(edition, page, undefined, undefined, issue.anchor)} target="_blank" rel="noreferrer">
          {issue.locator?.label || '查看原位置'}
        </a>}
        {preview === 'pdf' && <a href={edition + '/pdf#page=' + page} target="_blank" rel="noreferrer">第 {page} 页原页</a>}
        {preview === 'pdf' && box && <a href={pageToolUrl(edition, page, 'region', box)} target="_blank" rel="noreferrer">
          第 {page} 页区域
        </a>}
        {preview === 'pdf' && (['image', 'needs_ocr', 'unsupported_layout', 'encoding'].includes(kind)) && text === null && (
          <button type="button" className="inline-button" disabled={busy} onClick={recognize}>
            {busy ? '正在本机识别…' : '识别第 ' + page + ' 页' + (box ? '区域' : '') + '文字'}
          </button>
        )}
      </div>
      {error && <p role="alert" className="error">{error}</p>}
      {text !== null && <div className="ocr-preview" role="status">
        <strong>待核对文字</strong>
        <p className="verbatim">{text || '未识别出文字，请查看原页。'}</p>
      </div>}
    </li>
  );
}

export function MaterialQuality({ edition, preview }: { edition: string; preview?: MaterialPreview }) {
  const [open, setOpen] = useState(false);
  const [report, setReport] = useState<QualityReport | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  async function load() {
    setLoading(true);
    setError('');
    const offset = report?.issues.length ?? 0;
    try {
      const next = await request<QualityReport>(edition + '/quality?offset=' + offset + '&limit=20');
      setReport({ issues: [...(report?.issues || []), ...next.issues], total: next.total });
    } catch (err) {
      setError(message(err));
    } finally {
      setLoading(false);
    }
  }
  return (
    <div className="material-quality">
      <button type="button" className="inline-button" aria-expanded={open} onClick={() => {
        setOpen(!open);
        if (!open && !report && !loading) void load();
      }}>{open ? '收起解析情况' : '查看解析情况'}</button>
      {open && (
        <div>
          {loading && <p role="status">正在读取解析记录…</p>}
          {error && <p role="alert" className="error">{error}
            <button className="inline-button" onClick={load} disabled={loading}>重试</button></p>}
          {report && (report.total === 0
            ? <p>本版本未记录到需要核对的版面。</p>
            : <>
                <ul className="quality-list">
                  {report.issues.map((issue, i) => <IssueRow key={i} edition={edition} issue={issue} preview={preview} />)}
                </ul>
                {report.total > report.issues.length && !error && (
                  <button className="inline-button" onClick={load} disabled={loading}>显示更多</button>
                )}
              </>)}
        </div>
      )}
    </div>
  );
}
