import type { ReactNode } from 'react';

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

export function NotebookPane({page, onChange, onOpen, children, readOnly = false}: {
  page: Page; onChange: (value: Page) => void; onOpen: (p: Pointer) => void;
  children: ReactNode; readOnly?: boolean;
}) {
  return <section className="notebook-pane" aria-label="笔记本">
    <header className="notebook-heading">
      <h2>笔记本</h2>
      <p className="muted small">每个笔记块都能关联原文。生成课程时使用已保存的版本。</p>
    </header>
    <div className="notebook-doc">
      <label className="notebook-title">标题
        <input value={page.title} readOnly={readOnly}
          onChange={event => onChange({...page, title:event.target.value})} />
      </label>
      <div className="notebook-blocks">
        {page.blocks.map((block, index) => <div className="notebook-block" key={index}>
          <label>第 {index + 1} 块
            <textarea value={block.text} readOnly={readOnly} rows={4}
              onChange={event => onChange({...page, blocks:page.blocks.map((x, j) =>
                j === index ? {...x, text:event.target.value} : x)})} />
          </label>
          {block.source && <button type="button" className="quiet notebook-source"
            onClick={() => onOpen(block.source!)}>笔记来源 · 第 {block.source.unit} 单元 · 打开原文</button>}
        </div>)}
      </div>
    </div>
    <section className="notebook-tools">
      <h3>笔记页与版本</h3>
      {children}
    </section>
  </section>;
}
