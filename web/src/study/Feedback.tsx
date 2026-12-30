import { useCallback } from 'react';
import { useVisibleReceipt } from './useVisibleReceipt';
import type { RefObject } from 'react';
import { editionUrl, pageToolUrl, pdfUrl, projectUrl, request, unitViewUrl } from '../api/client';
import type { Citation, Turn } from '../api/client';
import { SourceLink } from '../materials/SourceLink';
import { Icon } from '../ui/Icon';
import { MarkdownBody } from '../ui/MarkdownBody';

export function DeliveryMark() {
  return <span data-delivery-marker="" className="delivery-mark" aria-hidden="true" />;
}

export function TeachingBody({text}: {text:string}) {
  return <div className="teaching-body">
    <DeliveryMark />
    <MarkdownBody text={text} />
    <DeliveryMark />
  </div>;
}

function QuotedSource({ citation }: { citation: Citation }) {
  if (citation.kind === 'table') {
    const [header, ...rows] = citation.quote.split('\n').map((row) => row.split('\t'));
    if (header.length > 1 && rows.length && rows.every((row) => row.length === header.length)) {
      return (
        <blockquote className="table-quote" tabIndex={0}>
          <table aria-label={citation.name + ' ' + (citation.locator?.label || ('第 ' + citation.page + ' 页')) + '引表'}>
            <thead>
              <tr>{header.map((cell, column) => (
                <th key={column} scope="col"><DeliveryMark />{cell}<DeliveryMark /></th>
              ))}</tr>
            </thead>
            <tbody>
              {rows.map(([label, ...values], row) => (
                <tr key={row}>
                  <th scope="row"><DeliveryMark />{label}<DeliveryMark /></th>
                  {values.map((cell, column) => (
                    <td key={column}><DeliveryMark />{cell}<DeliveryMark /></td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </blockquote>
      );
    }
  }
  return (
    <blockquote className="verbatim">
      <DeliveryMark />
      {citation.quote}
      <DeliveryMark />
    </blockquote>
  );
}

export function Sources({ projectId, sources, turnId, returnLabel, showOriginal }: {
  projectId: string; sources: Citation[]; turnId?: string; returnLabel?: string; showOriginal?: boolean;
}) {
  function hrefFor(path: string) {
    if (!turnId) return path;
    const url = new URL(path, window.location.origin);
    url.searchParams.set('turn_id', turnId);
    return url.pathname + url.search + url.hash;
  }
  return sources.length ? (
    <ul className="sources">
      {sources.map((c, i) => (
        <li key={i}>
          {c.citation_index !== undefined && <small>[{c.citation_index + 1}] 资料</small>}
          <QuotedSource citation={c} />
          <SourceLink returnLabel={returnLabel} title={c.name + ' · ' + (c.locator?.label || ('第 ' + c.page + ' 页'))} href={hrefFor(c.locator || turnId ? unitViewUrl(editionUrl(projectId, c), c.locator?.unit ?? c.page, c.parser_version, c.passage_id) : pdfUrl(projectId, c, c.page))}>
            <Icon name="file" size={14} />
            <span title={showOriginal && c.version ? '版本 ' + c.version : undefined}>{c.name} · {c.locator?.label || ('第 ' + c.page + ' 页')}</span>
            {showOriginal && <strong className="source-action">查看原文</strong>}<Icon name="link" size={13} />
          </SourceLink>
          {!c.locator && c.box && (
            <SourceLink returnLabel={returnLabel} title={c.name + ' · 引文区域'} className="region-link" href={hrefFor(pageToolUrl(editionUrl(projectId, c), c.page, 'region', c.box))}
               >查看引文区域</SourceLink>
          )}
        </li>
      ))}
    </ul>
  ) : null;
}

export function Feedback({
  projectId,
  turn,
  container,
  onDelivered,
}: {
  projectId: string;
  turn: Turn;
  container: RefObject<HTMLElement | null>;
  onDelivered: (id: string) => void;
}) {
  const send = useCallback(async () => {
    await request(projectUrl(projectId) + '/turns/' + encodeURIComponent(turn.id) + '/receipt', {
      method: 'POST',
    });
    onDelivered(turn.id);
  }, [onDelivered, projectId, turn.id]);
  const receipt = useVisibleReceipt(container, turn.delivery !== 'delivered', send);
  return (
    <div className="feedback">
      <h3>
        <span className="tutor-mark">
          <Icon name="book" size={14} />
        </span>
        助教回复
      </h3>
      <TeachingBody text={turn.text} />
      <Sources projectId={projectId} sources={turn.citations || []} />
      {receipt.error && (
        <p className="muted small">
          展示回执未同步。
          <button className="inline-button" onClick={receipt.retry}>
            重新同步
          </button>
        </p>
      )}
    </div>
  );
}
