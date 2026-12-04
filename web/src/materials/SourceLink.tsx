import { useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { Icon } from '../ui/Icon';

export function SourceLink({
  href,
  title,
  children,
  className,
}: {
  href: string;
  title: string;
  children: ReactNode;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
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
          onCancel={() => setOpen(false)}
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
              onClick={() => setOpen(false)}
            >
              <Icon name="close" />
            </button>
          </header>
          <iframe key={href} title={title} src={href} />
          <footer>
            <a href={href} target="_blank" rel="noreferrer">
              在新窗口打开 <Icon name="link" size={14} />
            </a>
          </footer>
        </dialog>
      )}
    </>
  );
}
