import { pageFetch, pilot, privatePage } from './browserSession';
import { ShowcaseNotice } from './shell/ShowcaseNotice';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { FormEvent, ReactNode } from 'react';
import { message, modelConfigurationText, post, request } from './api/client';
import type { ModelStatus, Project } from './api/client';
import { Overview } from './learning/Overview';
import { useLearningRoute, projectLink, projectRoute, settingsLink, chatLink, studyLink, type ChatOrigin, type ProjectView } from './learning/navigation';
import { Settings } from './settings/Settings';
import { StudyHome } from './study/StudyHome';
import { ChatHome } from './study/ChatHome';
import { useChatSessions, useNewChat, type ChatSessions } from './study/useChatSessions';
import { Workspace } from './study/Workspace';
import { WorkspaceFileDraft, WorkspaceFiles } from './study/WorkspaceFiles';
import { LibraryPage } from './materials/LibraryPage';
import { WorkspaceShell } from './shell/WorkspaceShell';
import { Icon } from './ui/Icon';

const pageNames: Record<string, string> = {
  home: '全部工作区', settings: '设置', new: '新建工作区', chat: '普通聊天',
  learn: '引导学习', path: '路径与复习', study: '引导学习', records: '学习记录', practice: '练习题库',
  libraries: '资料库', library: '阅读与笔记', activities: '学习活动与作品', organizer: '学习组织',
  missing: '页面未找到',
};

type AppRoute = ReturnType<typeof useLearningRoute>;
type KnownProjectRoute = NonNullable<ReturnType<typeof projectRoute>>;

function NewProject({onCreate, onCancel}: {onCreate: (p: Project) => void; onCancel?: () => void}) {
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
      <p className="eyebrow">工作区</p>
      <h1>新建工作区</h1>
      <p>围绕一个想弄懂的问题，把教材、自己的解释和助教反馈放在一起。</p>
      <form onSubmit={create}>
        <label htmlFor="title">工作区名称</label>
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
              返回全部工作区
            </button>
          )}
        </div>
      </form>
    </section>
  );
}

function WorkspaceSwitch({project, projects, title, readOnly}: {
  project?: Project; projects: Project[]; title: string; readOnly?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const container = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLElement>(null);

  useEffect(() => {
    setOpen(false);
  }, [project?.id, title]);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      setOpen(false);
      button.current?.focus();
    };
    const onDown = (event: PointerEvent) => {
      if (!container.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener('keydown', onKey);
    document.addEventListener('pointerdown', onDown);
    menu.current?.querySelector<HTMLElement>('a[href]')?.focus();
    return () => {
      document.removeEventListener('keydown', onKey);
      document.removeEventListener('pointerdown', onDown);
    };
  }, [open]);

  return <div className="workspace-switch-wrap" ref={container}>
    <button ref={button} type="button" className="workspace-switch" aria-haspopup="menu"
      aria-expanded={open} aria-controls="workspace-menu" onClick={() => setOpen(value => !value)}>
      <span className="workspace-switch-brand"><Icon name="book" size={22} /><b>StudyRoute</b></span>
      <span className="workspace-switch-name">{title}</span>
      <Icon name="down" size={14} />
    </button>
    {open && <nav ref={menu} id="workspace-menu" className="workspace-menu" aria-label="切换工作区" role="menu">
      <span className="workspace-menu-label" role="presentation">工作区</span>
      {projects.map(p => <a key={p.id} role="menuitem" href={projectLink(p.id)}
        aria-current={p.id === project?.id ? 'page' : undefined} onClick={() => setOpen(false)}>
        <span>{p.title}</span>
        {p.id === project?.id && <Icon name="check" size={15} />}
      </a>)}
      {!projects.length && <span className="workspace-menu-empty" role="presentation">还没有工作区</span>}
      <span className="workspace-menu-rule" role="separator" />
      <a role="menuitem" href="#/" aria-current={title === '全部工作区' ? 'page' : undefined} onClick={() => setOpen(false)}>
        <span>全部工作区</span>
      </a>
      {!readOnly && <a role="menuitem" href="#/new" onClick={() => setOpen(false)}>
        <span>新建工作区</span>
        <Icon name="plus" size={15} />
      </a>}
    </nav>}
  </div>;
}

function RecentSessions({project, route, sessions}: {
  project: Project; route: AppRoute; sessions: ChatSessions;
}) {
  const activeSession = route.view === 'chat' ? route.session : null;
  const activeRun = route.view === 'activities' ? route.params.get('run') : null;
  const current = activeSession && !sessions.sessions.some(session => session.session_id === activeSession)
    ? <a className="side-recent-item" href={chatLink(project.id, activeSession)} aria-current="page">当前会话</a>
    : null;
  return <>
    <div className="side-group">最近对话</div>
    <nav className="side-recent" aria-label="最近对话">
      {current}
      {sessions.sessions.map((session, index) => {
        const href = session.session_id
          ? chatLink(project.id, session.session_id)
          : session.legacy_id
            ? projectLink(project.id, 'activities') + '?' + new URLSearchParams({run: session.legacy_id})
            : '';
        if (!href) return null;
        const active = session.session_id
          ? session.session_id === activeSession
          : !!session.legacy_id && session.legacy_id === activeRun;
        return <a key={session.session_id || session.legacy_id || index} className="side-recent-item"
          href={href} aria-current={active ? 'page' : undefined}>{session.title}</a>;
      })}
      {sessions.loading && !sessions.sessions.length && <p className="side-recent-empty">正在读取最近对话…</p>}
      {sessions.error && !sessions.loading && !sessions.sessions.length && <p className="side-recent-empty">
        最近对话读取失败 <button type="button" onClick={sessions.refresh}>重新读取最近对话</button>
      </p>}
      {sessions.before !== null && <button type="button" className="side-recent-more"
        onClick={() => void sessions.more()}>更多会话</button>}
    </nav>
  </>;
}

function NavigationRail({project, projects, route, origin, status, statusFailed, settingsHref, readOnly, recent,
  onNewChat, newChatBusy, newChatError}: {
  project?: Project; projects: Project[]; route: AppRoute; origin?: ChatOrigin;
  status: ModelStatus | null; statusFailed: boolean; settingsHref: string;
  readOnly?: boolean; recent?: ReactNode;
  onNewChat?: () => void; newChatBusy?: boolean; newChatError?: string;
}) {
  const settingsActive = route.view === 'settings';
  const activeGroup = 'id' in route ? route.view as ProjectView : undefined;
  const inGroup = (...views: ProjectView[]) => !!activeGroup && views.includes(activeGroup);
  const nav = project ? [
    {label: '资料库', icon: 'library' as const, href: studyLink(project.id, 'libraries', origin), active: inGroup('libraries')},
    {label: '引导学习', icon: 'route' as const, href: studyLink(project.id, 'learn', origin, {
      pathId: route.view === 'learn' ? route.pathId : null,
    }), active: inGroup('learn', 'path', 'study', 'records', 'practice')},
    {label: '阅读与笔记', icon: 'book' as const, href: studyLink(project.id, 'library', origin), active: inGroup('library')},
    {label: '学习活动与作品', icon: 'grid' as const, href: studyLink(project.id, 'activities', origin), active: inGroup('activities')},
    {label: '学习组织', icon: 'calendar' as const, href: studyLink(project.id, 'organizer', origin), active: inGroup('organizer')},
  ] : [];
  return <>
    <a className="side-brand" href="#/" aria-label="StudyRoute 全部工作区">
      <Icon name="book" size={23} />
      <strong>StudyRoute</strong>
    </a>
    <button type="button" className="side-new" disabled={!project || !!readOnly || !!newChatBusy}
      aria-busy={newChatBusy || undefined} onClick={() => onNewChat?.()}>
      <Icon name="plus" size={18} />新对话
    </button>
    {newChatError && <p className="side-new-error" role="alert">{newChatError}</p>}
    {project ? <>
      <nav className="side-nav" aria-label="学习导航">
        {nav.map(item => <a key={item.label} href={item.href} aria-current={item.active ? 'page' : undefined}>
          <Icon name={item.icon} size={18} />
          <span>{item.label}</span>
        </a>)}
      </nav>
      {recent}
    </> : <nav className="side-nav" aria-label="工作区导航">
      <a href="#/" aria-current={route.view === 'home' ? 'page' : undefined}><Icon name="grid" size={18} /><span>全部工作区</span></a>
      {!readOnly && <a href="#/new" aria-current={route.view === 'new' ? 'page' : undefined}><Icon name="plus" size={18} /><span>新建工作区</span></a>}
      {projects.map(p => <a key={p.id} href={projectLink(p.id)}><Icon name="folder" size={18} /><span>{p.title}</span></a>)}
    </nav>}
    <div className="rail-footer">
      {pilot ? <div className="rail-models">
        <strong>{pilot.content === 'offline' ? '本机演练 · 无外发' : '受邀学习空间'}</strong>
        <span>{pilot.dataset.account}</span>
      </div> : status ? <div className="rail-models">
        <span className="rail-model-status"><span className={'status-dot ' + (status.chat_model_configured ? 'connected' : '')}
          aria-hidden="true" />聊天模型{modelConfigurationText(status.chat_model_configured)}</span>
        <span className="rail-model-status"><span className={'status-dot ' + (status.model_configured ? 'connected' : '')}
          aria-hidden="true" />教学模型{modelConfigurationText(status.model_configured)}</span>
      </div> : <span>{statusFailed ? '无法读取模型状态' : '连接服务中'}</span>}
      <div className="rail-footer-row">
        <a className="rail-settings" href={settingsHref} aria-current={settingsActive ? 'page' : undefined}>
          <Icon name="settings" size={17} />设置
        </a>
        {pilot ? <button type="button" className="quiet"
          onClick={async () => {
            const result = await pageFetch('/_space/logout', {method:'POST'}).catch(() => undefined);
            if (result?.ok) window.location.replace('/');
            else if (!result) window.alert('未能确认退出结果，请刷新页面核对登录状态。');
          }}>退出登录</button> : <span className="rail-owner">个人工作区</span>}
      </div>
    </div>
  </>;
}

function TopBar({project, projects, route, origin, title, fileEntry, taskEntry, readOnly}: {
  project?: Project; projects: Project[]; route: AppRoute; origin?: ChatOrigin; title: string; fileEntry?: ReactNode; taskEntry?: ReactNode; readOnly?: boolean;
}) {
  const page = pageNames[route.view];
  const hasProject = 'id' in route && !!project;
  const showReturn = hasProject && route.view !== 'chat';
  const returnHref = project && showReturn
    ? (origin ? chatLink(project.id, origin.session, origin.message) : projectLink(project.id))
    : undefined;
  return <div className="topbar">
    <WorkspaceSwitch project={project} projects={projects} title={title} readOnly={readOnly} />
    {showReturn && page && <span className="topbar-page"><Icon name="right" size={14} />{page}</span>}
    {(showReturn || fileEntry || taskEntry) && <div className="topbar-actions">
      {showReturn && <a className="topbar-return" href={returnHref}>
        <Icon name="back" size={16} /><span>回到对话</span>
      </a>}
      {taskEntry}
      {fileEntry}
    </div>}
  </div>;
}

function ProjectWorkspace({project, projects, route, status, readOnly, chatPosition, onPosition}: {
  project: Project; projects: Project[]; route: KnownProjectRoute; status: ModelStatus; readOnly?: boolean;
  chatPosition?: ChatOrigin; onPosition: (value: ChatOrigin) => void;
}) {
  const anchor = route.params.get('message') || '';
  const session = route.session || '';
  const here = route.view === 'chat' && session
    ? (chatPosition?.project === project.id && chatPosition.session === session ? chatPosition :
      {project: project.id, session, message: anchor || undefined})
    : route.origin;
  // Private learning topics stay in this document, out of browser history.
  const learningOrigin = privatePage && route.origin && chatPosition?.project === route.origin.project
    && chatPosition.session === route.origin.session
    ? {...route.origin, topic:chatPosition.topic?.trim()} : route.origin;
  const title = project.title;
  const settingsHref = settingsLink(route);
  const sessions = useChatSessions(project.id, !!readOnly);
  const creator = useNewChat(sessions, !!readOnly);
  const {clearNewChatError} = creator;
  useEffect(() => { clearNewChatError(); }, [route.view, route.session, clearNewChatError]);
  const chatTab = route.view === 'chat' ? route.tab : null;
  function changeChatTab(value: 'jobs' | 'workfiles' | null) {
    if (route.view !== 'chat' || !session) return;
    window.location.hash = chatLink(project.id, session, anchor || undefined, value);
  }
  return <WorkspaceFileDraft><WorkspaceShell
    rail={<NavigationRail project={project} projects={projects} route={route} origin={here}
      status={status} statusFailed={false} settingsHref={settingsHref} readOnly={readOnly}
      onNewChat={() => void creator.newChat()} newChatBusy={creator.newChatBusy} newChatError={creator.newChatError}
      recent={<RecentSessions project={project} route={route} sessions={sessions} />} />}
    top={<TopBar project={project} projects={projects} route={route} origin={here} title={title} readOnly={readOnly}
      taskEntry={route.view === 'chat' && session && !readOnly
        ? <button type="button" className="topbar-task" aria-expanded={chatTab === 'jobs'}
            aria-label={chatTab === 'jobs' ? '收起会话任务' : '展开会话任务'}
            onClick={() => changeChatTab(chatTab === 'jobs' ? null : 'jobs')}>
            <Icon name="list" size={16} /><span>任务</span>
          </button>
        : undefined}
      fileEntry={route.view === 'chat' && !readOnly && chatTab !== 'workfiles'
        ? <WorkspaceFiles project={project.id} onExpandedChange={value => changeChatTab(value ? 'workfiles' : null)} />
        : undefined} />}>
    <main className="main">
      <ShowcaseNotice readOnly={status.shared_demo} />
      {route.view === 'learn' ? (
        <StudyHome key={route.handoff ? route.href : JSON.stringify([project.id, route.pathId])} handoff={route.handoff}
          path={route.pathId} project={project} modelStatus={status} origin={learningOrigin} />
      ) : route.view === 'chat' ? (
        <ChatHome key={project.id} readOnly={readOnly} project={project} session={session}
          anchor={anchor} onPosition={onPosition} sessions={sessions} tab={chatTab}
          onTabChange={changeChatTab} />
      ) : route.view === 'libraries' ? (
        <LibraryPage key={project.id} project={project.id} localFolders={!!status.local_folders_enabled}
          tab={route.tab} readOnly={!!readOnly} />
      ) : (
        <Workspace key={project.id + '/' + route.view} project={project} modelStatus={status} view={route.view}
          origin={route.origin} newPath={route.create} tab={route.tab} />
      )}
    </main>
  </WorkspaceShell></WorkspaceFileDraft>;
}

function SettingsRail({project, projects, route, status, statusFailed, settingsHref}: {
  project: Project; projects: Project[]; route: AppRoute; status: ModelStatus | null; statusFailed: boolean; settingsHref: string;
}) {
  const readOnly = !status || statusFailed || !!status.shared_demo;
  const sessions = useChatSessions(project.id, readOnly);
  const creator = useNewChat(sessions, readOnly);
  return <NavigationRail project={project} projects={projects} route={route}
    status={status} statusFailed={statusFailed} settingsHref={settingsHref} readOnly={readOnly}
    onNewChat={() => void creator.newChat()} newChatBusy={creator.newChatBusy} newChatError={creator.newChatError}
    recent={<RecentSessions project={project} route={route} sessions={sessions} />} />;
}

export function App() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState('');
  const [listFailed, setListFailed] = useState(false);
  const [status, setStatus] = useState<ModelStatus | null>(null);
  const [statusFailed, setStatusFailed] = useState(false);
  const [projectsLoaded, setProjectsLoaded] = useState(false);
  const [defaultError, setDefaultError] = useState('');
  const [chatPosition, setChatPosition] = useState<ChatOrigin>();
  const route = useLearningRoute();
  const projectId = 'id' in route ? route.id : undefined;
  const project = projectId ? projects.find(p => p.id === projectId) : undefined;
  const returnTo = route.view === 'settings' ? route.returnTo : undefined;
  const settingsProject = returnTo ? projects.find(p => p.id === returnTo.id) : undefined;
  const contextProject = route.view === 'settings' ? settingsProject : project;
  const settingsHref = settingsLink(returnTo ?? ('href' in route ? route : undefined));
  const title = route.view === 'home' ? '全部工作区'
    : route.view === 'new' ? '新建工作区'
    : route.view === 'settings' ? '设置'
    : project?.title ?? 'StudyRoute';

  const loadTicket = useRef(0);
  const load = useCallback(async () => {
    const ticket = ++loadTicket.current;
    setError('');
    setListFailed(false);
    setStatusFailed(false);
    setDefaultError('');
    setReady(false);
    const needsDefault = !window.location.hash;
    const [list, config, home] = await Promise.allSettled([
      request<Project[]>('/api/projects'),
      request<ModelStatus>('/api/status'),
      needsDefault ? request<{project_id: string}>('/api/workspace-default') : Promise.resolve(null),
    ]);
    if (ticket !== loadTicket.current) return;
    if (list.status === 'fulfilled') {
      setProjects(list.value);
      setProjectsLoaded(true);
      if (needsDefault && !window.location.hash) {
        if (home.status === 'fulfilled' && home.value && list.value.some(p => p.id === home.value?.project_id)) {
          window.location.replace(projectLink(home.value.project_id));
        } else if (home.status === 'rejected') {
          setDefaultError(message(home.reason));
        } else if (home.status === 'fulfilled') {
          setDefaultError('找不到默认工作区，请从全部工作区重新选择。');
        }
      }
    } else {
      setListFailed(true);
      setError(message(list.reason));
    }
    if (config.status === 'fulfilled') setStatus(config.value);
    else {
      setStatus(null);
      setStatusFailed(true);
      if (list.status === 'fulfilled') setError(message(config.reason));
    }
    if (list.status === 'fulfilled' && config.status === 'fulfilled') setReady(true);
  }, []);
  const root = route.view === 'default';
  useEffect(() => {
    if (!loadTicket.current || root) void load();
  }, [load, root]);

  const rail = <NavigationRail project={contextProject} projects={projects} route={route}
    origin={'id' in route ? route.origin : undefined} status={status} statusFailed={statusFailed}
    settingsHref={settingsHref} readOnly={status?.shared_demo} />;
  const top = <TopBar project={contextProject} projects={projects} route={route}
    origin={'id' in route ? route.origin : undefined} title={title} readOnly={!!status?.shared_demo} />;

  function recovery(heading: string, body: ReactNode) {
    return <section className="empty workspace-empty">
      <h1>{heading}</h1>
      {body}
      <div className="workspace-recovery-actions">
        <button type="button" className="quiet" onClick={() => void load()}>重新读取</button>
        <a href="#/">全部工作区</a>
      </div>
    </section>;
  }

  let content: ReactNode;
  if (route.view === 'settings') {
    content = <Settings key={returnTo?.href} status={status} statusFailed={statusFailed}
      projectContext={settingsProject && returnTo ? {project: settingsProject, session: returnTo.session, returnHref: returnTo.href} : undefined}
      waitingForProject={!!returnTo && !projectsLoaded && !listFailed && !error}
      projectListFailed={!!returnTo && !projectsLoaded && listFailed} tab={route.tab}
      onRetryStatus={() => void load()} statusError={statusFailed ? error : undefined} />;
    const settingsRail = settingsProject
      ? <SettingsRail key={settingsProject.id} project={settingsProject} projects={projects} route={route} status={status}
          statusFailed={statusFailed} settingsHref={settingsHref} />
      : rail;
    return <WorkspaceShell rail={settingsRail} top={top}><main className="main">
      <ShowcaseNotice readOnly={status?.shared_demo} />
      {content}
    </main></WorkspaceShell>;
  }
  if (route.view === 'default' && defaultError) {
    content = recovery('无法打开默认工作区', <p>{defaultError}</p>);
  } else if (error) {
    content = recovery('无法打开工作台', <p role="alert">{error}</p>);
  } else if (!ready || route.view === 'default') {
    content = <p role="status">正在打开工作台…</p>;
  } else if (route.view === 'home') {
    content = <Overview projects={projects} readOnly={!!status?.shared_demo} />;
  } else if (route.view === 'new') {
    content = status?.shared_demo
      ? recovery('共享样例 · 只读', <p>共享样例只读，不能新建工作区。请从已有工作区继续浏览。</p>)
      : <NewProject
          onCreate={(p) => {
            setProjects(list => [...list, p]);
            window.location.hash = projectLink(p.id);
          }}
          onCancel={() => { window.location.hash = '/'; }} />;
  } else if (project && 'id' in route && status) {
    content = <ProjectWorkspace key={project.id} project={project} projects={projects} route={route}
      status={status} readOnly={status.shared_demo} chatPosition={chatPosition}
      onPosition={setChatPosition} />;
    return <>{content}</>;
  } else if (projectId) {
    content = recovery('找不到这个工作区', <p>这个地址指向的工作区不在当前列表中。</p>);
  } else if (route.view === 'missing') {
    content = recovery('页面未找到', <p>这个地址无法打开。可以回到全部工作区重新选择。</p>);
  } else {
    content = recovery('无法打开工作台', <p>没有找到可显示的工作区。</p>);
  }

  return <WorkspaceShell rail={rail} top={top}>
    <main className="main">
      <ShowcaseNotice readOnly={status?.shared_demo} />
      {content}
    </main>
  </WorkspaceShell>;
}
