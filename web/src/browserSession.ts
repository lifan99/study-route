// A page keeps the tag from its original HTML even if the HttpOnly login changes.
// The tag binds requests to that login. It never identifies or authorizes a user.
const tag = typeof document === 'undefined' ? undefined
  : document.querySelector<HTMLMetaElement>('meta[name="study-route-session"]')?.content;
export const privatePage = tag !== undefined;
export const pilot = privatePage
  ? document.querySelector<HTMLMetaElement>('meta[name="study-route-pilot"]') : null;
const lifetime = new AbortController();
const header = 'X-Study-Session';

function memoryStorage(): Storage {
  const entries = new Map<string, string>();
  return {
    get length() { return entries.size; },
    key: i => [...entries.keys()][i] ?? null,
    getItem: key => entries.get(key) ?? null,
    setItem(key, value) { if (!lifetime.signal.aborted) entries.set(key, String(value)); },
    removeItem(key) { entries.delete(key); },
    clear() { entries.clear(); },
  };
}

// Private drafts last through navigation within the page. After a reload only
// the server's own queue can restore tasks, including pending approvals.
export const browserStore = privatePage ? {tab:memoryStorage(), local:memoryStorage()} : {
  get tab() { return globalThis.sessionStorage; },
  get local() { return globalThis.localStorage; },
};

export async function pageFetch(url: string, options?: RequestInit) {
  if (tag === undefined) return fetch(url, options);
  const headers = new Headers(options?.headers);
  headers.set(header, tag);
  const signal = options?.signal ? AbortSignal.any([options.signal, lifetime.signal]) : lifetime.signal;
  const response = await fetch(url, {...options, headers, signal, cache:'no-store', mode:'same-origin'});
  if (response.headers.get(header) === 'stale') lifetime.abort();
  lifetime.signal.throwIfAborted();
  return response;
}

export function guardPrivatePage(root: HTMLElement, unmount: () => void) {
  if (!privatePage) return;
  const {signal} = lifetime;
  let generation = 0;
  let timer: number;
  const channel = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel('study-route-session');
  function hide() {
    ++generation;
    window.clearTimeout(timer);
    root.style.display = 'none';
  }
  signal.addEventListener('abort', () => {
    hide();
    channel?.close();
    unmount();
    browserStore.tab.clear();
    browserStore.local.clear();
    const link = document.createElement('a');
    link.href = '/';
    link.textContent = '重新进入';
    root.replaceChildren('无法确认当前登录状态，工作区已关闭。', link);
    root.style.display = '';
    history.replaceState(null, '', location.pathname);
  });

  // A check started before pagehide must never reveal the page on return.
  async function check() {
    const ticket = ++generation;
    try {
      const response = await pageFetch('/_space/session', {signal:AbortSignal.timeout(5000)});
      if (ticket !== generation) return;
      if (response.status !== 204) return lifetime.abort();
      root.style.display = '';
      timer = window.setTimeout(check, 2000);
    } catch {
      if (ticket === generation) lifetime.abort();
    }
  }
  function resume() {
    hide();
    if (!document.hidden) void check();
  }
  window.addEventListener('pagehide', hide, {signal});
  window.addEventListener('pageshow', resume, {signal});
  window.addEventListener('focus', resume, {signal});
  document.addEventListener('visibilitychange', resume, {signal});
  // A newly opened private page may belong to a different login. Send no data.
  channel?.addEventListener('message', resume, {signal});
  channel?.postMessage(null);
  resume();
}
