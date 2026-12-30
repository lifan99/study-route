import { useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { Icon } from '../ui/Icon';

export function SourceLink({
  href,
  title,
  children,
  className,
  returnLabel,
  preview,
}: {
  href: string;
  title: string;
  children: ReactNode;
  className?: string;
  returnLabel?: string;
  preview?: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const trigger = useRef<HTMLAnchorElement>(null);
  const close = () => {
    setOpen(false);
    requestAnimationFrame(() => trigger.current?.focus());
  };
  useEffect(() => {
    if (!open || !dialog.current) return;
    const panel = dialog.current;
    panel.showModal();
    return () => {
      panel.close();
    };
  }, [open]);
  return (
    <>
      <a
        ref={trigger}
        href={href}
        target="_blank"
        rel="noreferrer"
        className={className}
        onClick={(event) => {
          if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
          setOpen(true);
        }}
      >
        {children}
      </a>
      {open && (
        <dialog
          ref={dialog}
          className="source-drawer"
          aria-label="原文预览"
          onCancel={event => { event.preventDefault(); close(); }}
          onClose={() => trigger.current?.focus()}
        >
          <header>
            <div>
              <small>原文预览</small>
              <h2>{title}</h2>
            </div>
            <button
              className="quiet"
              autoFocus
              aria-label="关闭原文预览"
              onClick={close}
            >
              <Icon name="close" />
            </button>
          </header>
          {preview ?? <iframe key={href} title={title} src={href} onLoad={event => {
            // Standalone previews and historical version labels keep their full heading.
            const heading = event.currentTarget.contentDocument?.querySelector<HTMLElement>('h1[data-unit-name]');
            const name = heading?.textContent;
            if (heading && name && (title === name || title.startsWith(name + ' · '))) heading.hidden = true;
          }} />}
          <footer>
            <div className="source-drawer-actions">
              {returnLabel && <button type="button" className="quiet chat-source-return" onClick={close}>{returnLabel}</button>}
              <a href={href} target="_blank" rel="noreferrer">
                在新窗口打开 <Icon name="link" size={14} />
              </a>
            </div>
          </footer>
        </dialog>
      )}
    </>
  );
}
