import { SourceLink } from './SourceLink';
import { useEffect, useState } from 'react';
import { Icon } from '../ui/Icon';
import { ImageRegion } from './ImageRegion';
import { MaterialQuality } from './MaterialQuality';
import { editionUrl, message, pdfUrl, projectUrl, request, unitViewUrl } from '../api/client';
import type { Material, MaterialFormats } from '../api/client';

export function MaterialPane({
  projectId,
  materials,
  selected,
  change,
  uploaded,
  locked,
}: {
  projectId: string;
  materials: Material[];
  selected: string[];
  change: (ids: string[]) => void;
  uploaded: (mat: Material) => Promise<void>;
  locked: boolean;
}) {
  const [policy, setPolicy] = useState<MaterialFormats | null>(null);
  const extensions = policy?.extensions ?? [];
  const [policyError, setPolicyError] = useState('');
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const abort = new AbortController();
    request<MaterialFormats>('/api/material-formats', { signal: abort.signal }).then((policy) => {
      if (abort.signal.aborted) return;
      if (!Array.isArray(policy.extensions) || !policy.extensions.length || !policy.previews) throw Error('可导入格式暂不可用。');
      setPolicy(policy);
      setPolicyError('');
    }).catch(err => { if (!abort.signal.aborted) setPolicyError(message(err)); });
    return () => abort.abort();
  }, [retry]);
  const [importing, setImporting] = useState(false);
  const [error, setError] = useState('');
  const [importCounts, setImportCounts] = useState<Record<string, number>>({});
  async function upload(file?: File) {
    if (!file || importing) return;
    setImporting(true);
    setError('');
    try {
      const data = new FormData();
      data.append('file', file);
      const mat = await request<Material>(projectUrl(projectId) + '/materials', {
        method: 'POST',
        body: data,
      });
      await uploaded(mat);
      // Re-importing the same bytes can replace an older parser's quality report.
      setImportCounts((counts) => ({ ...counts, [mat.id]: (counts[mat.id] ?? 0) + 1 }));
    } catch (e) {
      setError(message(e));
    } finally {
      setImporting(false);
    }
  }
  return (
    <aside className="card materials">
      <div className="card-heading">
        <h2>
          <Icon name="stack" />
          学习材料
        </h2>
        <span className="count">{materials.length}</span>
      </div>
      <p className="muted small">勾选本轮允许助教查阅的材料。</p>
      {materials.length > 0 && (
        <ul className="material-list">
          {materials.map((m) => {
            const edition = editionUrl(projectId, { material_id: m.id, version: m.version });
            const preview = policy?.previews[m.format || 'pdf'];
            return (
              <li key={m.id + ':' + m.version}>
                <label className="material-choice">
                  <input
                    type="checkbox"
                    checked={selected.includes(m.id)}
                    disabled={locked}
                    onChange={(e) =>
                      change(
                        e.target.checked ? [...selected, m.id] : selected.filter((id) => id !== m.id),
                      )
                    }
                  />
                  <span>{m.name}</span>
                </label>
                <a
                  className="material-open"
                  href={preview === 'pdf' ? pdfUrl(projectId, { material_id: m.id, version: m.version }, 1) : edition + '/original'}
                  target="_blank"
                  rel="noreferrer"
                >
                  {preview === 'pdf' ? m.pages + ' 页 · 打开原件' : '下载原件'}
                  <Icon name="link" size={13} />
                </a>
                {preview === 'structure' && <SourceLink title={m.name} className="material-open" href={unitViewUrl(edition, 1)}>
                  阅读材料结构 <Icon name="link" size={13} />
                </SourceLink>}
                {preview === 'image' && <ImageRegion edition={edition} name={m.name}/>}
                <MaterialQuality
                  key={importCounts[m.id] ?? 0}
                  edition={edition} preview={preview}
                />
              </li>
            );
          })}
        </ul>
      )}
      <label className={'upload-control' + (importing || locked || !extensions.length ? ' disabled' : '')}>
        <Icon name="upload" />
        {importing ? '导入中…' : '导入学习材料'}
        <input
          type="file"
          aria-label="导入学习材料"
          accept={extensions.join(',')}
          disabled={importing || locked || !extensions.length}
          onChange={(e) => {
            void upload(e.target.files?.[0]);
            e.target.value = '';
          }}
        />
      </label>
      {extensions.length > 0 && <p className="muted small formats-note">支持 {extensions.join('、')}</p>}
      {policyError && <p className="muted small">{policyError} <button className="inline-button" onClick={() => { setPolicyError(''); setRetry(n => n + 1); }}>重新获取格式</button></p>}
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
    </aside>
  );
}
