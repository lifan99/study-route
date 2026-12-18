import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { Icon } from '../ui/Icon';

export function WorkspaceShell({rail, top, children}: {rail:ReactNode; top:ReactNode; children:ReactNode}) {
  const shell = useRef<HTMLDivElement>(null);
  const railRef = useRef<HTMLDialogElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const restoreFocus = useRef(false);
  const [open, setOpen] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [compact, setCompact] = useState(false);
  const [chat, setChat] = useState(false);
  const visible = compact ? open : !collapsed;
  const modalOpen = compact && open;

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

  // One native dialog serves both layouts: non-modal on the desktop rail and
  // modal on compact screens, where the browser owns top-layer focus and inertness.
  useLayoutEffect(() => {
    const dialog = railRef.current;
    if (!dialog) return;
    const previous = document.activeElement as HTMLElement | null;
    const outside = !!previous && previous !== document.body && previous.isConnected && !dialog.contains(previous);
    if (!compact) {
      if (dialog.open) dialog.close();
      dialog.show();
      // show() may move focus to the first sidebar link. The desktop rail is
      // ambient navigation and must never take focus from the page the user
      // was operating (including after a compact-to-desktop resize).
      if (outside) previous.focus({preventScroll:true});
      else if (dialog.contains(document.activeElement)) (document.activeElement as HTMLElement | null)?.blur();
    } else if (open) {
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) {
      dialog.close();
      if (outside) previous.focus({preventScroll:true});
    }
  }, [compact, open]);

  useEffect(() => {
    const closeOnNavigation = () => setOpen(false);
    window.addEventListener('hashchange', closeOnNavigation);
    return () => window.removeEventListener('hashchange', closeOnNavigation);
  }, []);

  useLayoutEffect(() => {
    if (modalOpen || !restoreFocus.current) return;
    restoreFocus.current = false;
    toggleRef.current?.focus();
  }, [modalOpen]);

  useLayoutEffect(() => {
    if (!modalOpen) return;
    const dialog = railRef.current;
    if (!dialog) return;
    const selector = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
    const items = () => Array.from(dialog.querySelectorAll<HTMLElement>(selector))
      .filter(el => !el.hasAttribute('inert') && el.getClientRects().length > 0);
    items()[0]?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        restoreFocus.current = true;
        setOpen(false);
        return;
      }
      if (event.key !== 'Tab') return;
      const all = items();
      if (!all.length) { event.preventDefault(); return; }
      const start = all[0];
      const end = all[all.length - 1];
      const current = document.activeElement as HTMLElement | null;
      if (!current || !all.includes(current)) {
        event.preventDefault();
        (event.shiftKey ? end : start).focus();
        return;
      }
      if (event.shiftKey && current === start) { event.preventDefault(); end.focus(); }
      else if (!event.shiftKey && current === end) { event.preventDefault(); start.focus(); }
    };
    const onCancel = (event: Event) => {
      event.preventDefault();
      restoreFocus.current = true;
      setOpen(false);
    };
    document.addEventListener('keydown', onKey);
    dialog.addEventListener('cancel', onCancel);
    return () => {
      document.removeEventListener('keydown', onKey);
      dialog.removeEventListener('cancel', onCancel);
    };
  }, [modalOpen]);

  function dismissModal() {
    restoreFocus.current = true;
    setOpen(false);
  }

  function toggle() {
    if (compact) {
      if (!open) {
        restoreFocus.current = false;
        window.dispatchEvent(new CustomEvent('studyroute:popover', {detail:'workspace-menu'}));
      }
      setOpen(value => !value);
    } else setCollapsed(value => !value);
  }

  return <div ref={shell} className={'workspace-shell' + (chat ? ' chat-mode' : '') + (compact ? ' rail-compact' : '') +
    (open ? ' rail-open' : '') + (collapsed ? ' rail-collapsed' : '')}>
    <dialog ref={railRef} id="workspace-rail" className="workspace-rail" aria-label="工作区导航"
      onClick={event => {
        const target = event.target as Element;
        if (modalOpen && target === event.currentTarget) {
          const rect = event.currentTarget.getBoundingClientRect();
          if (event.clientX < rect.left || event.clientX > rect.right ||
              event.clientY < rect.top || event.clientY > rect.bottom) {
            dismissModal();
            return;
          }
        }
        if (target.closest('a')) setOpen(false);
      }}>
      {rail}
      {modalOpen && <button type="button" className="workspace-rail-close" aria-label="关闭导航"
        onClick={dismissModal}><Icon name="close" size={18} /><span>关闭</span></button>}
    </dialog>
    <div className="workspace-main" inert={modalOpen}>
      <header className="workspace-top">
        <button ref={toggleRef} type="button" className="workspace-menu-toggle" aria-label="打开导航"
          aria-controls="workspace-rail" aria-expanded={visible} title="切换侧栏" onClick={toggle}>
          <Icon name="menu" size={20} />
        </button>
        <div className="workspace-top-slot">{top}</div>
      </header>
      {children}
    </div>
  </div>;
}
