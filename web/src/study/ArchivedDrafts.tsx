import type { ArchivedDraft } from './draft';

export function ArchivedDrafts({
  items,
  protectedAttempt,
}: {
  items: ArchivedDraft[];
  protectedAttempt: boolean;
}) {
  if (!items.length) return null;
  if (protectedAttempt)
    return (
      <aside className="archived-draft">
        <strong>已保留旧问题的草稿</strong>
        <p className="small">请为本题独立写一份解释。目标完成后可打开旧草稿供复制。</p>
      </aside>
    );
  return (
    <details className="archived-draft">
      <summary>已保留旧问题的草稿</summary>
      {items.map((item, i) => (
        <div key={i}>
          <h3>{item.question.prompt}</h3>
          <p className="verbatim">{item.answer}</p>
        </div>
      ))}
    </details>
  );
}
