import { useCallback, useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { message, modelConfigurationText, post, request } from './api/client';
import type { ModelStatus, Project } from './api/client';
import { Overview } from './learning/Overview';
import { useLearningRoute, projectLink, settingsLink, chatLink, studyLink, type ChatOrigin } from './learning/navigation';
import { Settings } from './settings/Settings';
import { StudyHome } from './study/StudyHome';
import { ChatHome } from './study/ChatHome';
import { Workspace } from './study/Workspace';
import { LibraryPage } from './materials/LibraryPage';
import { Icon } from './ui/Icon';

function NewProject({
  onCreate,
  onCancel,
}: {
  onCreate: (p: Project) => void;
  onCancel?: () => void;
}) {
  const [title, setTitle] = useState('');
  const [goal, setGoal] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function create(event: FormEvent) {
    event.preventDefault();
    if (busy || !title.trim() || !goal.trim()) return;
    setBusy(true);
    setError('');
    try {
      onCreate(await post<Project>('/api/projects', { title: title.trim(), goal: goal.trim() }));
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="new-project">
      <span className="section-icon">
        <Icon name="folder" size={24} />
      </span>
      <h1>新建学习项目</h1>
      <p>围绕一个想弄懂的问题，把教材、自己的解释和助教反馈放在一起。</p>
      <form onSubmit={create}>
        <label htmlFor="title">项目名称</label>
        <input
          id="title"
          required
          maxLength={120}
          placeholder="例如：运动与速度"
          value={title}
          onChange={(e) => setTitle(e.target.value)}
        />
        <label htmlFor="goal">学习目标</label>
        <textarea
          id="goal"
          rows={3}
          required
          maxLength={1500}
          placeholder="这一章学完，你想能自己解释什么？"
          value={goal}
          onChange={(e) => setGoal(e.target.value)}
        />
        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}
        <div className="actions">
          <button className="primary" disabled={busy}>
            {busy ? '创建中…' : '创建项目'}
            <Icon name="arrow" />
          </button>
          {onCancel && (
            <button type="button" className="quiet" onClick={onCancel}>
              返回全部学习
            </button>
          )}
        </div>
      </form>
    </section>
  );
}

export function App() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState('');
  const [status, setStatus] = useState<ModelStatus | null>(null);
  const [statusFailed, setStatusFailed] = useState(false);
  const [projectsLoaded, setProjectsLoaded] = useState(false);
  const [menu, setMenu] = useState(false);
  const [chatPosition, setChatPosition] = useState<ChatOrigin>();
  const route = useLearningRoute();
  const project = 'id' in route ? projects.find((p) => p.id === route.id) : undefined;
  const returnTo = route.view === 'settings' ? route.returnTo : undefined;
  const settingsProject = projects.find((p) => p.id === returnTo?.id);
  const load = useCallback(async () => {
    setError('');
    setStatusFailed(false);
    const [list, config, home] = await Promise.allSettled([
      request<Project[]>('/api/projects'),
      request<ModelStatus>('/api/status'),
      window.location.hash ? null : request<{project_id:string}>('/api/workspace-default'),
    ]);
    if (list.status === 'fulfilled') {
      setProjects(list.value);
      if (!window.location.hash && home.status === 'fulfilled' && home.value &&
          list.value.some(p => p.id === home.value?.project_id)) {
        window.location.hash = projectLink(home.value.project_id);
      }
      setProjectsLoaded(true);
    }
    if (config.status === 'fulfilled') setStatus(config.value);
    else {
      setStatus(null);
      setStatusFailed(true);
    }
    if (list.status === 'rejected') setError(message(list.reason));
    else if (config.status === 'rejected') setError(message(config.reason));
    else setReady(true);
  }, []);
  useEffect(() => {
    void load();
  }, [load]);
  const pageName = {
    home: '全部学习',
    settings: '设置',
    new: '新建学习活动',
    chat: '普通聊天',
    learn: '引导学习',
    path: '掌握路径',
    study: '学习对话',
    records: '学习记录',
    practice: '练习',
    libraries:'资料库',library:'阅读与笔记',activities:'学习活动',organizer:'学习组织',
    missing: '页面未找到',
  }[route.view];
  const create = route.view === 'new';
  const projectParams = 'id' in route ? route.params : undefined;
  const session = projectParams?.get('session') || '';
  const origin = 'id' in route ? route.origin : undefined;
  const chatHere = project && route.view === 'chat' && session
    ? (chatPosition?.project === project.id && chatPosition.session === session ? chatPosition :
      {project: project.id, session, message: route.params.get('message') || undefined}) : origin;
  return (
    <div className="app-shell">
      <aside className={'rail' + (menu ? ' expanded' : '')}>
        <header className="brand">
          <a href="#/" onClick={() => setMenu(false)}>
            <Icon name="book" size={21} />
            <strong>StudyRoute 工作区</strong>
          </a>
          <button
            className="menu-toggle"
            aria-label="项目菜单"
            aria-expanded={menu}
            onClick={() => setMenu(!menu)}
          >
            <Icon name="stack" />
          </button>
        </header>
        <div
          className="rail-content"
          onClick={(event) => {
            if ((event.target as Element).closest('a')) setMenu(false);
          }}
        >
          <div className="rail-mode">
            <Icon name="book" size={16} /> 学习
          </div>
          <nav aria-label="学习导航">
            {project && <a className={'project-link' + (route.view === 'learn' ? ' selected' : '')}
              href={studyLink(project.id, 'learn', chatHere, {pathId: 'id' in route ? route.pathId : null})}><Icon name="book" />引导学习</a>}
            {project && <a className={'project-link' + (route.view === 'chat' ? ' selected' : '')}
              href={origin ? chatLink(project.id, origin.session, origin.message) : projectLink(project.id)}>
              <Icon name="chat" />普通聊天</a>}
            {project && <a className={'project-link' + (route.view === 'libraries' ? ' selected' : '')}
              href={studyLink(project.id, 'libraries', chatHere)}><Icon name="stack" />资料库</a>}
            <a href="#/new" className={'project-link' + (route.view === 'new' ? ' selected' : '')}>
              <Icon name="plus" />
              新建学习活动
            </a>
            <a href="#/" className={'project-link' + (route.view === 'home' ? ' selected' : '')}>
              <Icon name="grid" />
              全部学习
            </a>
          </nav>
          <div className="rail-label">
            我的学习 <span>{projects.length}</span>
          </div>
          <nav aria-label="我的项目">
            {projects.map((p) => (
              <a
                key={p.id}
                className={'project-link' + (p.id === project?.id ? ' selected' : '')}
                href={projectLink(p.id)}
              >
                <Icon name="target" size={16} />
                <span>{p.title}</span>
              </a>
            ))}
          </nav>
          <div className="rail-footer">
            {status ? <div className="rail-models">
              <span className="rail-model-status"><span className={'status-dot ' + (status.chat_model_configured ? 'connected' : '')}
                aria-hidden="true" />聊天模型{modelConfigurationText(status.chat_model_configured)}</span>
              <span className="rail-model-status"><span className={'status-dot ' + (status.model_configured ? 'connected' : '')}
                aria-hidden="true" />教学模型{modelConfigurationText(status.model_configured)}</span>
            </div> : <span>{statusFailed ? '无法读取模型状态' : '连接服务中'}</span>}
            <a className="rail-settings" href={settingsLink(returnTo ?? ('href' in route ? route : undefined))}
              aria-current={route.view === 'settings' ? 'page' : undefined}>
              <Icon name="settings" size={16} /> 设置
            </a>
          </div>
        </div>
      </aside>
      <main className="main">
        <nav className="path" aria-label="当前位置">
          <a href="#/">
            <Icon name="grid" size={15} /> 全部学习
          </a>
          {route.view !== 'home' && (
            <>
              <Icon name="right" size={13} />
              {project && <a href={projectLink(project.id)}>{project.title}</a>}
              <span>{pageName}</span>
            </>
          )}
          {route.view === 'home' && (
            <a className="new-activity" href="#/new">
              <Icon name="plus" size={15} /> 新建学习活动
            </a>
          )}
        </nav>
        {status?.shared_demo && <p role="note" className="sample-notice">共享样例 · 只读。这里只展示示例数据，不能发送消息或保存更改。</p>}
        {route.view === 'settings' ? (
          <Settings
            key={returnTo?.href}
            status={status}
            statusFailed={statusFailed}
            projectContext={settingsProject && returnTo ? {
              project: settingsProject,
              session: returnTo.session,
              returnHref: returnTo.href,
            } : undefined}
            waitingForProject={!!returnTo && !projectsLoaded && !error}
            projectListFailed={!!returnTo && !projectsLoaded && !!error}
          />
        ) : (
          <>
            {project && route.view !== 'chat' && origin && <p>
              <a href={chatLink(project.id, origin.session, origin.message)}>返回原聊天{origin.message ? '消息' : ''}</a>
            </p>}
            {error && (
              <div className="error" role="alert">
                {error} <button onClick={load}>重新连接</button>
              </div>
            )}
            {!ready && !error && <p role="status">正在打开工作台…</p>}
            {ready &&
              (create ? (
                <NewProject
                  onCreate={(p) => {
                    setProjects((list) => [...list, p]);
                    window.location.hash = projectLink(p.id);
                  }}
                  onCancel={() => {
                    window.location.hash = '/';
                  }}
                />
              ) : route.view === 'home' ? (
                <Overview projects={projects} />
              ) : route.view === 'learn' && project && status ? (
                <StudyHome key={route.handoff ? route.href : JSON.stringify([project.id, route.pathId])} handoff={route.handoff} path={route.pathId} project={project} modelStatus={status} origin={origin} />
              ) : route.view === 'chat' && project ? (
                <ChatHome key={project.id} readOnly={status?.shared_demo} project={project} session={route.params.get('session') || ''}
                  anchor={route.params.get('message') || ''} onPosition={setChatPosition} />
              ) : route.view === 'libraries' && project ? (
                <LibraryPage key={project.id} project={project.id} localFolders={!!status?.local_folders_enabled} />
              ) : route.view !== 'missing' && project && status ? (
                <Workspace
                  key={project.id + '/' + route.view}
                  project={project}
                  modelStatus={status}
                  view={route.view}
                  origin={origin}
                  newPath={route.create}
                />
              ) : (
                <section className="empty">
                  <h1>找不到这个学习活动</h1>
                  <a href="#/">返回全部学习</a>
                </section>
              ))}
          </>
        )}
      </main>
    </div>
  );
}
