import { useState, type ReactNode } from 'react';
import { MarkdownBody } from '../ui/MarkdownBody';

export type Pointer = {
  material_id: string;
  version: string;
  unit: number;
  passage_id?: string;
  parser?: string;
};
export type Page = {
  id?: string;
  revision?: number;
  title: string;
  blocks: { text: string; source?: Pointer | null }[];
};

export function NotebookPane({page, onChange, onOpen, children, busy, readOnly = false}: {
  page: Page; onChange: (value: Page) => void; onOpen: (p: Pointer) => void;
  children: ReactNode; busy: boolean; readOnly?: boolean;
}) {
  const [preview, setPreview] = useState(false);
  const sourceLink = (source: Pointer) => (
    <button type="button" className="quiet notebook-source" onClick={() => onOpen(source)}>
      笔记来源 · 第 {source.unit} 单元 · 打开原文
    </button>
  );
  const tools = <section className="notebook-tools">
    <h3>笔记页与版本</h3>
    {children}
  </section>;

  if (readOnly || preview) return (
    <fieldset className="notebook-pane notebook-read-view" aria-label="笔记本" disabled={busy}>
      {readOnly ? tools : <div className="note-preview-actions">
        <button type="button" className="quiet" onClick={() => setPreview(false)}>继续编辑</button>
        <span>笔记预览</span>
      </div>}
      {page.id || !readOnly ? (
        <article className="notebook-article" aria-label={page.title || '未命名笔记'}>
          <header>
            {readOnly && page.revision != null && <p className="note-revision">修订版本 {page.revision}</p>}
            <h2>{page.title || '未命名笔记'}</h2>
          </header>
          {page.blocks.map((block, index) => (block.text || block.source) && (
            <div className="note-passage" key={index}>
              {block.text && <MarkdownBody text={block.text} />}
              {block.source && sourceLink(block.source)}
            </div>
          ))}
        </article>
      ) : <p className="note-selection-hint">选择笔记页后，即可阅读正文并查看引用的原文。</p>}
    </fieldset>
  );

  return <fieldset className="notebook-pane" aria-label="笔记本" disabled={busy}>
    <div className="notebook-doc">
      <button type="button" className="quiet note-preview-button" onClick={() => setPreview(true)}>预览笔记</button>
      <label className="notebook-title">标题
        <input value={page.title}
          onChange={event => onChange({...page, title:event.target.value})} />
      </label>
      <div className="notebook-blocks">
        {page.blocks.map((block, index) => <div className="notebook-block" key={index}>
          <label>第 {index + 1} 块
            <textarea value={block.text} rows={4}
              onChange={event => onChange({...page, blocks:page.blocks.map((x, j) =>
                j === index ? {...x, text:event.target.value} : x)})} />
          </label>
          {block.source && sourceLink(block.source)}
        </div>)}
      </div>
    </div>
    {tools}
  </fieldset>;
}
