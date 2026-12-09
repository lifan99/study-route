import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError, request } from '../api/client';
import type { paths } from '../api/generated';

const endpoint = '/api/chat-settings';

type ChatSettings = paths['/api/chat-settings']['get']['responses'][200]['content']['application/json'];
type ChatSettingsUpdate = paths['/api/chat-settings']['put']['requestBody']['content']['application/json'];
type State = 'loading' | 'unsupported' | 'unreadable' | { saved: ChatSettings; draft: boolean };
type Feedback = { message: string; error?: boolean };

function savedSettings(settings: ChatSettings): State {
  if (typeof settings.web_search_enabled !== 'boolean' ||
      typeof settings.web_search_configured !== 'boolean' ||
      typeof settings.web_search_available !== 'boolean' ||
      !Number.isSafeInteger(settings.revision) || settings.revision < 0) {
    throw new Error('无法识别网页搜索设置。');
  }
  return { saved: settings, draft: settings.web_search_enabled };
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
  const [feedback, setFeedback] = useState<Feedback>();
  const scope = useRef<AbortController | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    scope.current = controller;
    void readSettings(controller.signal).then(loaded => {
      if (!controller.signal.aborted) setState(loaded);
    });
    return () => controller.abort();
  }, []);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const signal = scope.current?.signal;
    if (!signal || signal.aborted || saving || typeof state === 'string' ||
        state.draft === state.saved.web_search_enabled ||
        (state.draft && !state.saved.web_search_available)) return;

    setSaving(true);
    setFeedback(undefined);
    try {
      const next = savedSettings(await request<ChatSettings>(endpoint, {
        signal,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ web_search_enabled: state.draft, revision: state.saved.revision } satisfies ChatSettingsUpdate),
      }));
      if (signal.aborted) return;
      setState(next);
      setFeedback({ message: '已保存' });
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof ApiError && error.status === 409) {
        const latest = await readSettings(signal);
        if (signal.aborted) return;
        setState(latest);
        setFeedback(typeof latest === 'string'
          ? { message: '设置已在别处更改，暂时无法读取最新设置。请刷新后核对。', error: true }
          : { message: '设置已在别处更改，已读取最新设置。请确认后再保存。' });
      } else {
        setFeedback({ message: '未能确认保存结果。请刷新设置后核对。', error: true });
      }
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

  const saved = typeof state === 'string' ? null : state.saved;
  const unavailable = saved?.web_search_configured
    ? '服务器尚未为普通聊天开放网页搜索。'
    : '服务器尚未配置网页搜索。';

  return (
    <div className="settings-web-search">
      {typeof state === 'string' ? (
        <div className="settings-value">无法读取网页搜索设置。</div>
      ) : !state.saved.web_search_available && !state.saved.web_search_enabled ? (
        <div className="settings-value">{unavailable}</div>
      ) : (
        <form onSubmit={save}>
          <label className="settings-checkbox">
            <input type="checkbox" checked={state.draft} disabled={saving}
              aria-describedby="web-search-detail"
              onChange={event => {
                setState({ ...state, draft: event.target.checked });
                setFeedback(undefined);
              }} />
            允许网页搜索
          </label>
          {!state.saved.web_search_available && (
            <p>{unavailable}你仍可关闭已保存的开关。</p>
          )}
          <div id="web-search-detail">
            <p>开启后，知步只在需要时搜索。搜索服务会收到从本条消息选出的简短搜索词，不会收到所选资料或聊天记录。选了资料时不会搜索网页。请不要在要联网的消息里写入密码、密钥等敏感信息。</p>
            <p>开启只影响之后发送的新版普通聊天，不改变研究和旧学习活动。关闭后，尚未发出的搜索不会开始，未发布的网页结果也不会用于回答。已发给搜索服务的请求无法撤回；已保存的引用不变。</p>
          </div>
          <button className="primary" disabled={saving || state.draft === state.saved.web_search_enabled}>
            {saving ? '保存中…' : '保存'}
          </button>
        </form>
      )}
      {feedback && (
        <p className={feedback.error ? 'settings-feedback error' : 'settings-feedback'}
          role={feedback.error ? 'alert' : 'status'}>{feedback.message}</p>
      )}
    </div>
  );
}
