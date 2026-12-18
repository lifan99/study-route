import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { Icon } from '../ui/Icon';

export function WorkspaceShell({rail, top, children}: {rail:ReactNode; top:ReactNode; children:ReactNode}) {
  const shell = useRef<HTMLDivElement>(null);
  const railRef = useRef<HTMLElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [compact, setCompact] = useState(false);
  const [chat, setChat] = useState(false);
  const visible = compact ? open : !collapsed;

  useLayoutEffect(() => {
    const isChat = !!shell.current?.querySelector('.chat-home');
    if (isChat !== chat) setChat(isChat);
  }, [children, chat]);

  useEffect(() => {
    const chatQuery = window.matchMedia('(max-width: 850px)');
    const pageQuery = window.matchMedia('(max-width: 1120px)');
    const update = () => {
      const next = chat ? chatQuery.matches : pageQuery.matches;
      setCompact(next);
      if (!next) setOpen(false);
    };
    update();
    chatQuery.addEventListener('change', update);
    pageQuery.addEventListener('change', update);
    return () => {
      chatQuery.removeEventListener('change', update);
      pageQuery.removeEventListener('change', update);
    };
  }, [chat]);

  function close(returnFocus = false) {
    setOpen(false);
    if (returnFocus) toggleRef.current?.focus();
  }

  useEffect(() => {
    const closeOnNavigation = () => setOpen(false);
    window.addEventListener('hashchange', closeOnNavigation);
    return () => window.removeEventListener('hashchange', closeOnNavigation);
  }, []);

  useEffect(() => {
    if (!open || !compact) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      close(true);
    };
    document.addEventListener('keydown', onKey);
    const first = railRef.current?.querySelector<HTMLElement>('a[href], button:not(:disabled)');
    first?.focus();
    return () => document.removeEventListener('keydown', onKey);
  }, [open, compact]);

  function toggle() {
    if (compact) setOpen(value => !value);
    else setCollapsed(value => !value);
  }

  return <div ref={shell} className={'workspace-shell' + (chat ? ' chat-mode' : '') + (compact ? ' rail-compact' : '') +
    (open ? ' rail-open' : '') + (collapsed ? ' rail-collapsed' : '')}>
    <aside ref={railRef} id="workspace-rail" className="workspace-rail" aria-label="工作区导航"
      onClick={event => {
        const target = event.target as Element;
        if (target.closest('a')) setOpen(false);
      }}>
      {rail}
    </aside>
    {compact && open && <button type="button" className="workspace-shade" aria-label="关闭项目菜单"
      onClick={() => close(true)} />}
    <div className="workspace-main">
      <header className="workspace-top">
        <button ref={toggleRef} type="button" className="workspace-menu-toggle" aria-label="项目菜单"
          aria-controls="workspace-rail" aria-expanded={visible} title="切换侧栏" onClick={toggle}>
          <Icon name="menu" size={20} />
        </button>
        <div className="workspace-top-slot">{top}</div>
      </header>
      {children}
    </div>
  </div>;
}
