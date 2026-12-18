import { useEffect, useState } from 'react';
import { message, request } from '../api/client';
import { putJson } from '../materials/libraries';

const endpoint = '/api/settings/vision';
type State = { revision: string; main_can_see: boolean; configured: boolean; enabled: boolean; recipient: string | null };

export function VisionSetting({writesAllowed = true}: {writesAllowed?: boolean}) {
  const [settings, setSettings] = useState<State>();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    request<State>(endpoint, { signal: controller.signal }).then(setSettings)
      .catch(e => { if (!controller.signal.aborted) setError(message(e)); });
    return () => controller.abort();
  }, []);

  async function save(enabled: boolean) {
    if (!writesAllowed && enabled && !settings?.enabled) return;
    setSaving(true);
    setError('');
    try { setSettings(await putJson<State>(endpoint, { enabled, revision: settings?.revision })); }
    catch (e) {
      setError(message(e));
      setSettings(await request<State>(endpoint).catch(() => undefined));
    }
    finally { setSaving(false); }
  }
  return <>
    {settings?.main_can_see && <p>优先使用聊天模型查看所选资料的指定页。</p>}
    {settings?.configured ? <>
      <p>聊天模型不能看图时，可将问题和单页图像发送给 {settings.recipient}，可能产生额外费用。</p>
      {!writesAllowed && <p className="model-note">实例状态尚未确认，暂不能开启或扩大独立视觉授权；可关闭已开启的授权。</p>}
      <label><input type="checkbox" checked={settings.enabled} disabled={saving || (!writesAllowed && !settings.enabled)}
        onChange={e => void save(e.target.checked)} />允许使用独立视觉模型</label>
    </> : settings && !settings.main_can_see && <p>尚未配置视觉模型，只能读取可提取的文字。</p>}
    {error && <p role="alert" className="error">{error}</p>}
  </>;
}
