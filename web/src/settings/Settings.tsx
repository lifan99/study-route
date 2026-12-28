import { useEffect, useRef, useState } from 'react';
import { pilot } from '../browserSession';
import { ApiError, chatHistoryUrl, modelConfigurationText, projectUrl, request, type ModelStatus, type Project } from '../api/client';
import type { components } from '../api/generated';
import { Icon } from '../ui/Icon';
import { VisionSetting } from './VisionSetting';
import { WebSearchSetting } from './WebSearchSetting';
import { TeachingPreferences } from './TeachingPreferences';
import { SectionTabs } from '../shell/SectionTabs';
import { sectionLink } from '../learning/navigation';

type ChatStatus = { modern: boolean; can_send: boolean };
type Capability = { native_tools?: boolean; name: string; enabled: boolean; tools: string[] };

type ProjectContext = {
  project: Project;
  session: string | null;
  returnHref: string;
};

type Recipient = components['schemas']['RecipientStatus'];

export function ChatRecipient({project, writesAllowed = true, fileScope}: {
  project:string; writesAllowed?: boolean; fileScope?:string;
}) {
  const endpoint = projectUrl(project) + '/chat-recipient';
  const [status, setStatus] = useState<Recipient>();
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const controller = useRef<AbortController | null>(null);

  useEffect(() => {
    const scope = new AbortController();
    controller.current = scope;
    const {signal} = scope;
    void request<Recipient>(endpoint, {signal}).then(value => {
      if (!signal.aborted) setStatus(value);
    }).catch(() => {
      if (!signal.aborted) setNotice('无法核对本区聊天模型接收方。');
    });
    return () => scope.abort();
  }, [endpoint]);

  async function change() {
    const signal = controller.current?.signal;
    if (!signal || signal.aborted || busy || !status || (!status.enabled && !status.recipient)) return;
    if (!writesAllowed && !status.enabled) return;
    setBusy(true);
    setNotice('');
    const body: components['schemas']['RecipientChoice'] = {enabled:!status.enabled, revision:status.revision};
    try {
      const next = await request<Recipient>(endpoint, {method:'PUT', signal,
        headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
      if (!signal.aborted) setStatus(next);
    } catch (error) {
      if (signal.aborted) return;
      const latest = await request<Recipient>(endpoint, {signal}).catch(() => undefined);
      if (signal.aborted) return;
      setStatus(latest);
      setNotice(!latest ? '无法确认保存结果，请刷新后核对。'
        : error instanceof ApiError && error.status === 409 ? '设置已变更，请重新核对接收方。'
        : '未能确认保存结果，已重新读取当前设置。');
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }

  const compact = fileScope && status?.enabled && status.recipient && !notice && writesAllowed;
  const explanation = status && <div className="recipient-scope">
    {fileScope && <p>{fileScope}</p>}
    {status.task_limits && <p>默认任务额度为模型调用 {status.task_limits.max_model_calls} 次、本地搜索 {status.task_limits.max_searches} 次、
      外部调用 {status.task_limits.max_external} 次、工具行动 {status.task_limits.max_actions} 次。调整额度只影响指定任务。
      {!status.cost_limit_available && '当前接收方没有可确认的计费上界。'}</p>}
    <p>授权后，本区聊天可按需向该模型发送已授权的资料、工作区文件和记忆，以及历史消息、附件或导入内容。各来源的限制仍然有效。搜索服务、目标网站和独立视觉模型不在此授权范围内。</p>
  </div>;
  return <div className="chat-recipient" data-compact={compact || undefined}>
    {!status && fileScope && <p>{fileScope}</p>}
    {status ? <>
      <p><strong>聊天模型</strong> · {status.recipient || '尚无可核对的接收方'}</p>
      {compact ? <details className="recipient-details">
        <summary>文件名及必要片段可发给该模型 · 查看授权范围与额度</summary>
        {explanation}
      </details> : explanation}
      {!writesAllowed && <p className="model-note">实例状态尚未确认，暂不能新增或扩大授权；如已授权，可先停止发送。</p>}
      <div className="actions">
        <span role="status">{status.enabled ? '允许发送私有内容' : '未授权发送私有内容'}</span>
        {(status.enabled || status.recipient) && <button type="button" className="quiet"
          disabled={busy || (!writesAllowed && !status.enabled)}
          onClick={event => { if (event.detail < 2) void change(); }}>
          {status.enabled ? '停止发送私有内容' : '确认接收方并允许发送'}
        </button>}
      </div>
    </> : !notice && <p role="status">正在核对接收方…</p>}
    {notice && <p role="status">{notice}</p>}
  </div>;
}

export function Settings({ status, statusFailed, projectContext, waitingForProject, projectListFailed, tab, onRetryStatus, statusError }: {
  status: ModelStatus | null;
  statusFailed: boolean;
  projectContext?: ProjectContext;
  waitingForProject: boolean;
  projectListFailed: boolean;
  tab?: string | null;
  onRetryStatus?: () => void;
  statusError?: string;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  const [chatStatus, setChatStatus] = useState<string>();
  const [native, setNative] = useState<boolean>();
  const [webStatus, setWebStatus] = useState<string>();
  const projectId = projectContext?.project.id;
  const session = projectContext?.session;

  useEffect(() => { heading.current?.focus(); }, []);
  useEffect(() => {
    if (!projectId) return;
    const controller = new AbortController();
    const { signal } = controller;
    const base = projectUrl(projectId);
    void request<Capability[]>(base + '/capabilities', { signal }).then(capabilities => {
      if (signal.aborted) return;
      const chat = capabilities.find(capability => capability.name === 'chat');
      setNative(chat?.native_tools);
      const advertisedWeb = chat && Array.isArray(chat.tools) && typeof chat.enabled === 'boolean'
        ? chat.enabled && chat.tools.includes('web')
        : null;
      setWebStatus(advertisedWeb === null
        ? '未确认活动页聊天的网页检索状态'
        : advertisedWeb ? '活动页聊天的网页检索已启用（仅配置，未试连）' : '活动页聊天的网页检索未启用');
    }).catch(() => {
      if (!signal.aborted) setWebStatus('无法读取活动页聊天的网页检索状态');
    });
    if (session && !pilot) {
      // The first possible message is excluded, so we only use the chat endpoint's status fields.
      void request<ChatStatus>(chatHistoryUrl(projectId, session, {before:'1'}), { signal })
        .then(chat => {
          if (signal.aborted) return;
          setChatStatus(typeof chat.modern === 'boolean' && typeof chat.can_send === 'boolean'
            ? (chat.modern ? '新聊天' : '旧聊天') + ' · 服务器标记' + (chat.can_send ? '可发送' : '暂不可发送')
            : '未确认该项目的聊天状态');
        }).catch(() => {
          if (!signal.aborted) setChatStatus('无法读取该项目的聊天状态');
        });
    }
    return () => controller.abort();
  }, [projectId, session]);

  const configuration = (configured?: boolean) => status ? modelConfigurationText(configured)
    : statusFailed ? '无法读取模型状态' : '正在读取模型状态…';
  const projectChatStatus = projectContext
    ? session ? chatStatus ?? '正在读取聊天状态…' : '未确认该项目的聊天状态'
    : waitingForProject ? '正在查找原项目…' : projectListFailed ? '无法读取项目列表' : '未选择项目';

  const here = window.location.hash;
  const active = tab === 'net' ? 'net' : tab === 'habit' ? 'habit' : 'base';
  const permissionsKnown = !!status && !statusFailed;
  const writesAllowed = permissionsKnown && !status?.shared_demo;
  const baseHref = sectionLink(here, '');
  const netHref = sectionLink(here, 'net');
  const habitHref = sectionLink(here, 'habit');
  return (
    <div className="settings-page">
      <header className="settings-header">
        <div>
          <h1 tabIndex={-1} ref={heading}>设置</h1>
          <p>核对连接与授权范围，管理联网、视觉和教学偏好。</p>
        </div>
        <a className="settings-return" href={projectContext?.returnHref ?? '#/'}>
          <Icon name="back" size={16} />
          {projectContext ? '返回原项目' : '返回全部学习'}
        </a>
      </header>

      <SectionTabs label="设置分区" current={active === 'net' ? netHref : active === 'habit' ? habitHref : baseHref} items={[
        {label:'连接与授权', href:baseHref},
        {label:'联网与看图', href:netHref},
        {label:'教学偏好', href:habitHref},
      ]} />

      {!permissionsKnown && (
        <div className="settings-unknown" role={statusFailed ? 'alert' : 'status'}>
          <p>{statusFailed
            ? (statusError || '无法确认实例状态，已暂停新增或扩大授权。')
            : '正在核对实例状态；确认前暂不能新增或扩大授权。'}</p>
          {statusFailed && onRetryStatus && <button type="button" className="quiet" onClick={onRetryStatus}>重新读取状态</button>}
        </div>
      )}
      {status?.shared_demo && <p role="note" className="sample-notice">共享样例为只读；实例设置和授权不可修改。</p>}

      {active === 'base' && <>
      <section className="settings-panel" aria-labelledby="settings-connection">
        <h2 id="settings-connection">连接状态</h2>
        {pilot ? <p>{pilot.content === 'offline'
          ? '本机演练使用模拟回复，选中的材料只在本机处理。'
          : '本次试用由服务端提供聊天模型。'}
          你无需配置密钥。每门课程单独授权，停止发送后仍可管理已保存的资料。
          {projectContext ? ' 当前课程为「' + projectContext.project.title + '」。' : ' 从课程内打开设置可查看或撤回授权。'}
        </p> : <dl className="settings-list model-list">
          <div className="settings-row">
            <dt><Icon name="book" size={18} />教学模型</dt>
            <dd>
              <div className="settings-value" aria-live="polite">
                <span className="model-state">{configuration(status?.model_configured)}</span>
                {status?.model && <span className="settings-detail">{status.model}</span>}
              </div>
            </dd>
          </div>
          <div className="settings-row">
            <dt><Icon name="chat" size={18} />聊天模型</dt>
            <dd><div className="settings-value" aria-live="polite"><span className="model-state">{configuration(status?.chat_model_configured)}</span></div>
            </dd>
          </div>
          <div className="settings-row">
            <dt>
              项目聊天
              {projectContext && <span className="settings-detail">{projectContext.project.title}</span>}
            </dt>
            <dd>
              <div className="settings-value" aria-live="polite">{projectChatStatus}</div>
              {native === false && <p>当前模型仅支持普通聊天，不能调用工具检索资料或修改文件。</p>}
              <p>{session
                ? '只读取服务器的发送状态，不试连模型。'
                : '从已有聊天会话打开设置，才会读取该项目的发送状态。'}</p>
            </dd>
          </div>
        </dl>}
      </section>
        {projectId && !status?.shared_demo && (
          <section className="settings-panel" aria-labelledby="settings-recipient">
            <h2 id="settings-recipient">授权与项目入口</h2>
            <dl className="settings-list">
              <div className="settings-row">
                <dt><Icon name="shield" size={18} />私有内容接收方</dt>
                <dd><ChatRecipient project={projectId} key={projectId} writesAllowed={writesAllowed} /></dd>
              </div>
            </dl>
            <p className="settings-project-links">
              <a href={'#/projects/' + projectId + '/libraries'}>资料库与工作区选库</a>
              <a href={'#/projects/' + projectId + '/chat' + (session ? '?session=' + encodeURIComponent(session) + '&tab=workfiles' : '?tab=workfiles')}>本区文件</a>
            </p>
          </section>
        )}
      </>}

      {active === 'net' && (
        <section className="settings-panel" aria-labelledby="settings-tools">
          <h2 id="settings-tools">联网与看图</h2>
          {status?.shared_demo ? (
            <p>共享样例为只读；联网与独立视觉设置不可用。</p>
          ) : (
            <dl className="settings-list network-options">
              <div className="settings-row">
                <dt><Icon name="web" size={18} />网页搜索</dt>
                <dd>
                  <WebSearchSetting writesAllowed={writesAllowed} />
                  <p aria-live="polite">
                    {projectContext
                      ? webStatus ?? '正在读取活动页聊天的网页检索状态…'
                      : '从项目打开设置，可以查看活动页聊天的网页检索状态。'}
                  </p>
                </dd>
              </div>
              <div className="settings-row">
                <dt><Icon name="file" size={18} />单页看图</dt>
                <dd><VisionSetting writesAllowed={writesAllowed} /></dd>
              </div>
            </dl>
          )}
        </section>
      )}

      <section hidden={active !== 'habit'} className="settings-panel" aria-labelledby="settings-habit">
        <h2 id="settings-habit">教学偏好</h2>
        {!permissionsKnown
          ? <p>实例状态确认前，教学偏好暂不可修改。</p>
          : projectId ? <TeachingPreferences key={projectId} project={projectId} active={active === 'habit'}
              readOnly={!!status?.shared_demo} />
            : <p>从工作区打开设置，可以调整教学风格和每周首日。</p>}
      </section>
    </div>
  );
}
