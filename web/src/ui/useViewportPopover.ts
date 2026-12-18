import { useLayoutEffect, useState } from 'react';
import type { CSSProperties, RefObject } from 'react';

type Mode = 'anchored' | 'viewport';
type Placement = {mode: Mode; style: CSSProperties};

const GAP = 10;
const EDGE = 8;
const MIN_ANCHORED_HEIGHT = 220;
const MAX_ANCHORED_HEIGHT = 520;
const EMPTY: Placement = {mode: 'anchored', style: {}};
const STYLE_KEYS = ['position', 'left', 'top', 'right', 'bottom', 'width', 'maxHeight'] as const;

function samePlacement(a: Placement, b: Placement) {
  return a.mode === b.mode && STYLE_KEYS.every(key => a.style[key] === b.style[key]);
}

/**
 * Keeps a composer popover inside the usable viewport. It normally floats above
 * the composer as before; when that space is too short it becomes a fixed panel
 * between the top bar and the bottom edge, with internal scrolling.
 */
export function useViewportPopover<T extends HTMLElement>(
  open: boolean, panelRef: RefObject<T | null>, align: 'left' | 'right',
): Placement {
  const [placement, setPlacement] = useState<Placement>(EMPTY);

  useLayoutEffect(() => {
    if (!open) {
      setPlacement(previous => previous.mode === 'anchored' && Object.keys(previous.style).length === 0
        ? previous : EMPTY);
      return;
    }
    const panel = panelRef.current;
    if (!panel) return;
    let frame = 0;

    const compute = () => {
      frame = 0;
      if (!panel.isConnected) return;
      const composer = panel.closest<HTMLElement>('.chat-composer');
      const topbar = document.querySelector<HTMLElement>('.workspace-top');
      if (!composer || !topbar) return;
      const composerBox = composer.getBoundingClientRect();
      const topbarBox = topbar.getBoundingClientRect();
      const viewportWidth = window.innerWidth;
      const viewportHeight = window.innerHeight;
      const available = composerBox.top - GAP - topbarBox.bottom - EDGE;
      if (available >= MIN_ANCHORED_HEIGHT) {
        const maxHeight = Math.min(MAX_ANCHORED_HEIGHT, Math.max(0, Math.floor(available)));
        const next: Placement = {mode: 'anchored', style: {maxHeight: `${maxHeight}px`}};
        setPlacement(previous => samePlacement(previous, next) ? previous : next);
        return;
      }
      const box = panel.getBoundingClientRect();
      const width = Math.min(Math.max(200, Math.round(box.width || 360)), viewportWidth - EDGE * 2);
      const top = Math.min(Math.max(EDGE, topbarBox.bottom + EDGE), Math.max(EDGE, viewportHeight - 160));
      const maxHeight = Math.max(120, viewportHeight - top - EDGE);
      const preferredLeft = align === 'left' ? composerBox.left : composerBox.right - width;
      const left = Math.max(EDGE, Math.min(preferredLeft, viewportWidth - width - EDGE));
      const next: Placement = {mode: 'viewport', style: {
        position: 'fixed', left: `${Math.round(left)}px`, top: `${Math.round(top)}px`,
        right: 'auto', bottom: 'auto', width: `${width}px`, maxHeight: `${Math.round(maxHeight)}px`,
      }};
      setPlacement(previous => samePlacement(previous, next) ? previous : next);
    };

    const schedule = () => { if (!frame) frame = requestAnimationFrame(compute); };
    compute();
    const observer = new ResizeObserver(schedule);
    observer.observe(panel);
    const composer = panel.closest<HTMLElement>('.chat-composer');
    const topbar = document.querySelector<HTMLElement>('.workspace-top');
    if (composer) observer.observe(composer);
    if (topbar) observer.observe(topbar);
    window.addEventListener('resize', schedule);
    window.addEventListener('orientationchange', schedule);
    return () => {
      if (frame) cancelAnimationFrame(frame);
      observer.disconnect();
      window.removeEventListener('resize', schedule);
      window.removeEventListener('orientationchange', schedule);
    };
  }, [align, open, panelRef]);

  return placement;
}
