import { useEffect, useRef, useState } from 'react';
import { modelConfigurationText, projectUrl, request, type ModelStatus, type Project } from '../api/client';
import { Icon } from '../ui/Icon';
import { VisionSetting } from './VisionSetting';
import { WebSearchSetting } from './WebSearchSetting';

type ChatStatus = { modern: boolean; can_send: boolean };
type Capability = { name: string; enabled: boolean; tools: string[] };

type ProjectContext = {
  project: Project;
  session: string | null;
  returnHref: string;
};

export function Settings({ status, statusFailed, projectContext, waitingForProject, projectListFailed }: {
  status: ModelStatus | null;
  statusFailed: boolean;
  projectContext?: ProjectContext;
  waitingForProject: boolean;
  projectListFailed: boolean;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  const [chatStatus, setChatStatus] = useState<string>();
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
      const advertisedWeb = chat && Array.isArray(chat.tools) && typeof chat.enabled === 'boolean'
        ? chat.enabled && chat.tools.includes('web')
        : null;
      setWebStatus(advertisedWeb === null
        ? '未确认活动页聊天的网页检索状态'
        : advertisedWeb ? '活动页聊天的网页检索已启用（仅配置，未试连）' : '活动页聊天的网页检索未启用');
    }).catch(() => {
      if (!signal.aborted) setWebStatus('无法读取活动页聊天的网页检索状态');
    });
    if (session) {
      // The first possible message is excluded, so we only use the chat endpoint's status fields.
      void request<ChatStatus>(base + '/chats/' + encodeURIComponent(session) + '?before=1', { signal })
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

  return (
    <div className="settings-page">
      <header className="settings-header">
        <div>
          <h1 tabIndex={-1} ref={heading}>设置</h1>
          <p>查看模型配置和聊天工具状态。</p>
        </div>
        <a className="settings-return" href={projectContext?.returnHref ?? '#/'}>
          <Icon name="back" size={16} />
          {projectContext ? '返回原项目' : '返回全部学习'}
        </a>
      </header>

      <section className="settings-panel" aria-labelledby="settings-connection">
        <h2 id="settings-connection">连接状态</h2>
        <dl className="settings-list">
          <div className="settings-row">
            <dt>教学模型</dt>
            <dd>
              <div className="settings-value" aria-live="polite">
                <span>{configuration(status?.model_configured)}</span>
                {status?.model && <span className="settings-detail">{status.model}</span>}
              </div>
            </dd>
          </div>
          <div className="settings-row">
            <dt>聊天模型</dt>
            <dd><div className="settings-value" aria-live="polite">{configuration(status?.chat_model_configured)}</div>
            </dd>
          </div>
          <div className="settings-row">
            <dt>
              项目聊天
              {projectContext && <span className="settings-detail">{projectContext.project.title}</span>}
            </dt>
            <dd>
              <div className="settings-value" aria-live="polite">{projectChatStatus}</div>
              <p>{session
                ? '只读取服务器的发送状态，不试连模型。'
                : '从已有聊天会话打开设置，才会读取该项目的发送状态。'}</p>
            </dd>
          </div>
        </dl>
      </section>

      <section className="settings-panel" aria-labelledby="settings-tools">
        <h2 id="settings-tools">聊天工具</h2>
        <dl className="settings-list">
          <div className="settings-row">
            <dt>单页看图</dt>
            <dd><VisionSetting /></dd>
          </div>
          <div className="settings-row">
            <dt>网页搜索</dt>
            <dd>
              <WebSearchSetting />
              <p aria-live="polite">
                {projectContext
                  ? webStatus ?? '正在读取活动页聊天的网页检索状态…'
                  : '从项目打开设置，可以查看活动页聊天的网页检索状态。'}
              </p>
            </dd>
          </div>
        </dl>
      </section>
    </div>
  );
}
