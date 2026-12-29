import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { ApiError, request } from '../api/client';
import type { paths } from '../api/generated';
import { settingsLink } from '../learning/navigation';
import { pilot } from '../browserSession';
import { Icon } from '../ui/Icon';

export const chatSettingsEndpoint = '/api/chat-settings';

export type ChatSettings = paths['/api/chat-settings']['get']['responses'][200]['content']['application/json'];
type Mode = ChatSettings['web_mode'];
export type SavedWebSettings = { saved: ChatSettings; mode: Mode; draft: Mode };
export type WebSettingsState = 'loading' | 'unsupported' | 'unreadable' | SavedWebSettings;

export function savedSettings(settings: ChatSettings): SavedWebSettings {
  if (typeof settings.web_search_enabled !== 'boolean' ||
      typeof settings.web_search_configured !== 'boolean' ||
      typeof settings.web_search_available !== 'boolean' ||
      !Number.isSafeInteger(settings.revision) || settings.revision < 0) {
    throw new Error('无法识别网页搜索设置。');
  }
  // Older servers only know the boolean grant. It never authorizes page reads.
  const mode = settings.web_mode === undefined
    ? settings.web_search_enabled ? 'summary' : 'off'
    : settings.web_mode;
  if (!['off', 'summary', 'public'].includes(mode) ||
      settings.web_search_enabled !== (mode !== 'off') ||
      (settings.web_mode !== undefined && typeof settings.web_fetch_available !== 'boolean')) {
    throw new Error('无法识别联网范围。');
  }
  return { saved: settings, mode, draft: mode };
}

export async function readSettings(signal: AbortSignal): Promise<'unsupported' | 'unreadable' | SavedWebSettings> {
  try {
    return savedSettings(await request<ChatSettings>(chatSettingsEndpoint, {signal,cache:'no-store'}));
  } catch (error) {
    return error instanceof ApiError && error.status === 404 ? 'unsupported' : 'unreadable';
  }
}

export function searchUnavailable(settings: ChatSettings) {
  if (pilot) return '此受邀空间暂未开放网页搜索';
  return settings.web_search_configured ? '服务器尚未为普通聊天开放网页搜索' : '服务器尚未配置网页搜索';
}

function availableMode(state: WebSettingsState) {
  if (typeof state === 'string') return 'off';
  if (state.mode === 'summary') return state.saved.web_search_available ? 'summary' : 'off';
  return state.saved.web_fetch_available ? state.mode : 'off';
}

export function useWebAccess(active: boolean) {
  const [state, setState] = useState<WebSettingsState>('loading');
  const [notice, setNotice] = useState('');
  const generation = useRef(0);
  const refresh = useCallback(async (signal: AbortSignal) => {
    const ticket = ++generation.current;
    const latest = await readSettings(signal);
    if (signal.aborted || ticket !== generation.current) return null;
    setState(latest);
    return availableMode(latest);
  }, []);

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    const visible = () => {
      if (document.visibilityState === 'visible') void refresh(controller.signal);
    };
    void refresh(controller.signal);
    document.addEventListener('visibilitychange', visible);
    return () => {
      controller.abort();
      document.removeEventListener('visibilitychange', visible);
    };
  }, [active, refresh]);

  async function check(signal: AbortSignal) {
    const shown = availableMode(state);
    const next = await refresh(signal);
    if (!next || signal.aborted) return null;
    // Do not send under a wider grant than the badge shown at click time.
    if (next !== shown && (next === 'public' || shown === 'off')) {
      setNotice('联网范围已扩大。请核对联网设置后再发送，草稿已保留。');
      return null;
    }
    setNotice('');
    return next;
  }
  return {state, check, notice};
}

export function WebAccess({ returnHref, state, materialsOnly }: {
  returnHref: string; state: WebSettingsState; materialsOnly?: boolean;
}) {
  const detailId = useId();

  let suffix = '';
  let detail = '正在读取联网设置';
  let active = false;
  if (materialsOnly) {
    suffix = '关闭';
    detail = '本轮仅依据资料，不联网';
  } else if (state === 'loading') {
    suffix = '…';
  } else if (state === 'unsupported') {
    suffix = '未接入';
    detail = '普通聊天尚未接入网页搜索';
  } else if (state === 'unreadable') {
    suffix = '待核对';
    detail = '联网权限状态未知，请到设置核对';
  } else if (availableMode(state) === 'public') {
    active = true;
    detail = '当前允许搜索并阅读公开网页';
  } else if (availableMode(state) === 'summary') {
    active = true;
    suffix = '摘要';
    detail = '当前仅搜索摘要';
  } else if (state.mode !== 'off' || (!state.saved.web_search_available && !state.saved.web_fetch_available)) {
    suffix = pilot || state.saved.web_search_configured ? '未开放' : '未配置';
    detail = state.saved.web_search_available ? '请到设置改选仅搜索摘要' : searchUnavailable(state.saved);
  } else {
    suffix = '关闭';
    detail = '联网已关闭';
  }

  return <a className={'chat-tool chat-web-access' + (active ? ' is-active' : '')}
    href={settingsLink({href: returnHref}, 'net')} aria-label="联网" aria-describedby={detailId} title={`${detail}。前往设置查看实例授权。`}>
    <Icon name="web" size={16} /><span>{suffix === '未配置' ? '网页搜索' : '联网'}</span>
    {suffix && <span className="chat-tool-suffix" aria-hidden="true">{suffix}</span>}
    <span id={detailId} className="chat-visually-hidden">{detail}</span>
  </a>;
}
