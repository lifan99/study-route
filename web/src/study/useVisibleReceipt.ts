import { useEffect, useState } from 'react';
import type { RefObject } from 'react';

export function useVisibleReceipt(
  container: RefObject<HTMLElement | null>,
  active: boolean,
  send: () => Promise<void>,
) {
  const [error, setError] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!active || !container.current) return;
    const unseen = new Set(container.current.querySelectorAll('[data-delivery-marker]'));
    if (!unseen.size) return;
    const intersecting = new Set<Element>();
    let live = true,
      sent = false,
      frame = 0;
    function account() {
      if (sent || document.visibilityState !== 'visible') return;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        if (!live || document.visibilityState !== 'visible' || sent) return;
        for (const mark of intersecting) unseen.delete(mark);
        if (unseen.size) return;
        sent = true;
        send()
          .then(() => {
            if (live) setError(false);
          })
          .catch(() => {
            if (live) setError(true);
          });
      });
    }
    const observer = new IntersectionObserver((entries) => {
      for (const e of entries) {
        if (e.isIntersecting) intersecting.add(e.target);
        else intersecting.delete(e.target);
      }
      account();
    });
    for (const mark of unseen) observer.observe(mark);
    document.addEventListener('visibilitychange', account);
    return () => {
      live = false;
      cancelAnimationFrame(frame);
      observer.disconnect();
      document.removeEventListener('visibilitychange', account);
    };
  }, [container, active, send, attempt]);
  return {
    error,
    retry: () => {
      setError(false);
      setAttempt((n) => n + 1);
    },
  };
}
