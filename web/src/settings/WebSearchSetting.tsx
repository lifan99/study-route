import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError, request } from '../api/client';
import type { paths } from '../api/generated';

const endpoint = '/api/chat-settings';

type ChatSettings = paths['/api/chat-settings']['get']['responses'][200]['content']['application/json'];
type ChatSettingsUpdate = paths['/api/chat-settings']['put']['requestBody']['content']['application/json'];
type Mode = ChatSettings['web_mode'];
type State = 'loading' | 'unsupported' | 'unreadable' | { saved: ChatSettings; mode: Mode; draft: Mode };

function savedSettings(settings: ChatSettings): State {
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
  return { saved: settings, mode, draft:mode };
}

async function readSettings(signal: AbortSignal): Promise<State> {
  try {
    return savedSettings(await request<ChatSettings>(endpoint, { signal }));
  } catch (error) {
    return error instanceof ApiError && error.status === 404 ? 'unsupported' : 'unreadable';
  }
}

export function WebSearchSetting() {
  const [state, setState] = useState<State>('loading');
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState<string>();
  const scope = useRef<AbortController | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    scope.current = controller;
    void readSettings(controller.signal).then(loaded => {
      if (!controller.signal.aborted) setState(loaded);
    });
    return () => controller.abort();
  }, []);

  async function recheck(notice?: string) {
    const signal = scope.current?.signal;
    if (!signal || signal.aborted) return;
    setState('loading');
    setFeedback(undefined);
    const latest = await readSettings(signal);
    if (signal.aborted) return;
    setState(typeof latest === 'string' ? 'unreadable' : latest);
    setFeedback(notice);
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const signal = scope.current?.signal;
    if (!signal || signal.aborted || saving || typeof state === 'string' ||
        state.draft === state.mode ||
        (state.draft === 'summary' && !state.saved.web_search_available) ||
        (state.draft === 'public' && !state.saved.web_fetch_available)) return;

    setSaving(true);
    setFeedback(undefined);
    try {
      const revision = state.saved.revision;
      const update: ChatSettingsUpdate = state.saved.web_mode === undefined
        ? {web_search_enabled:state.draft === 'summary', revision}
        : {web_mode:state.draft, revision};
      const next = savedSettings(await request<ChatSettings>(endpoint, {
        signal,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(update),
      }));
      if (signal.aborted) return;
      setState(next);
      setFeedback('已保存');
    } catch (error) {
      if (signal.aborted) return;
      // A lost receipt may follow a committed PUT. Only a fresh GET may restore the controls.
      await recheck(error instanceof ApiError && error.status === 409
        ? '设置已在别处更改，已读取最新设置。请确认后再保存。'
        : '未能确认保存结果，已重新读取当前联网设置。');
    } finally {
      if (!signal.aborted) setSaving(false);
    }
  }

  if (state === 'loading') {
    return <div className="settings-value" role="status">正在读取网页搜索设置…</div>;
  }
  if (state === 'unsupported') {
    return <div className="settings-value">新聊天尚未接入网页搜索</div>;
  }

  if (state === 'unreadable') {
    return <div className="settings-web-search">
      <p role="alert" className="error">联网权限状态未知。请重新读取后核对。</p>
      <button type="button" className="quiet" onClick={() => void recheck()}>重新读取联网设置</button>
    </div>;
  }

  const unavailable = state.saved.web_search_configured
    ? '服务器尚未为普通聊天开放网页搜索。'
    : '服务器尚未配置网页搜索。';

  return (
    <div className="settings-web-search">
      {!state.saved.web_search_available && !state.saved.web_fetch_available && state.mode === 'off' ? (
        <div className="settings-value">{unavailable}</div>
      ) : (
        <form onSubmit={save}>
          <p className="settings-value">当前{state.mode === 'public' ? '允许搜索并阅读公开网页'
            : state.mode === 'summary' ? '仅搜索摘要' : '已关闭联网'}</p>
          {(state.saved.web_fetch_available || state.mode === 'public') && (
            <label className="settings-checkbox">
              <input type="checkbox" checked={state.draft === 'public'} aria-describedby="web-search-detail"
                disabled={saving || (!state.saved.web_fetch_available && state.draft !== 'public')}
                onChange={event => {
                  setState({...state, draft:event.target.checked ? 'public' : 'off'});
                  setFeedback(undefined);
                }} />
              允许搜索并阅读公开网页
            </label>
          )}
          {(state.saved.web_search_available || state.mode === 'summary') && (
            <label className="settings-checkbox">
              <input type="checkbox" checked={state.draft === 'summary'} aria-describedby="web-search-detail"
                disabled={saving || (!state.saved.web_search_available && state.draft !== 'summary')}
                onChange={event => {
                  setState({...state, draft:event.target.checked ? 'summary' : 'off'});
                  setFeedback(undefined);
                }} />
              {state.saved.web_mode === undefined ? '允许网页搜索' : '仅搜索摘要'}
            </label>
          )}
          {!state.saved.web_search_available && (
            <p>{unavailable}{state.saved.web_fetch_available
              ? '目前只能阅读你提供的公开链接和网页中的相关链接。'
              : '你仍可关闭已保存的开关。'}</p>
          )}
          {state.mode === 'public' && !state.saved.web_fetch_available && <p>当前无法阅读网页正文。</p>}
          <div id="web-search-detail">
            {state.saved.web_fetch_available && <p>允许阅读后，可在同一轮查阅所选资料和公开网页。搜索服务会收到公开搜索词，目标网站会收到访问请求。不会将教材、文件、记忆或聊天记录作为搜索词或链接参数发送。</p>}
            <p>仅搜索摘要时，搜索服务会收到从本条消息选出的简短搜索词，不会收到所选资料或聊天记录。请不要在要联网的消息里写入密码、密钥等敏感信息。</p>
            <p>普通聊天沿用此设置，活动页聊天还需逐轮勾选。关闭后，尚未发出的搜索不会开始，也不会继续访问网页。未发布的联网结果不再用于回答或写入文件。已发出的请求无法撤回，已保存的引用不变。</p>
          </div>
          <button className="primary" disabled={saving || state.draft === state.mode}>
            {saving ? '保存中…' : '保存'}
          </button>
        </form>
      )}
      {feedback && <p className="settings-feedback" role="status">{feedback}</p>}
    </div>
  );
}
