import { useRef, useState, type ReactNode } from 'react';
import { message, projectUrl, request } from '../api/client';
import { browserStore } from '../browserSession';
import { chatLink, projectLink, projectRoute, type useLearningRoute } from '../learning/navigation';
import { chatDrafts, listChatSubmissions } from './chatSubmission';
import { useChatSessions, type ChatSession, type ChatSessions } from './useChatSessions';

type Props = {
  project: string;
  route: ReturnType<typeof useLearningRoute>;
  sessions: ChatSessions;
  readOnly?: boolean;
};

export function RecentSessions(props: Props) {
  const [archive, setArchive] = useState(false);
  const archived = archive && !props.readOnly;
  const [busy, setBusy] = useState(false);
  const list = {...props, busy, setBusy};
  return <>
    <div className="side-group">
      <span>{archived ? '已归档' : '最近对话'}</span>
      {!props.readOnly && <button type="button" disabled={busy} onClick={() => setArchive(!archived)}>
        {archived ? '返回最近对话' : '已归档'}
      </button>}
    </div>
    {archived ? <Archive {...list} onRestore={() => setArchive(false)} /> : <SessionList {...list} />}
  </>;
}

type ListProps = Props & {busy: boolean; setBusy(value: boolean): void};

// Keep the archive lazy and independent of ChatHome's default conversation.
function Archive(props: ListProps & {onRestore: () => void}) {
  const archive = useChatSessions(props.project, !!props.readOnly, 'archived');
  return <SessionList {...props} sessions={archive} onRestore={() => {
    props.sessions.refresh();
    props.onRestore();
  }} />;
}

function SessionList({project, route, sessions, readOnly, busy, setBusy, onRestore}:
  ListProps & {onRestore?: () => void}) {
  const archived = !!onRestore;
  const label = archived ? '已归档' : '最近对话';
  const activeSession = route.view === 'chat' ? route.session : null;
  const activeRun = route.view === 'activities' ? route.params.get('run') : null;
  const [error, setError] = useState<ReactNode>('');
  const nav = useRef<HTMLElement>(null);

  async function change(row: ChatSession) {
    const sid = row.session_id;
    if (busy || readOnly || !sid || typeof row.empty !== 'boolean') return;
    const remove = !archived && row.empty;
    const address = window.location.hash;
    setError('');
    try {
      const pending = listChatSubmissions(browserStore.tab, project).find(sent => sent.sessionId === sid);
      if (pending) {
        const activity = pending.origin === 'activity';
        setError(<>本页还有尚未确认的发送记录，请先到
          <a href={activity ? projectLink(project, 'activities') : chatLink(project, sid)} onClick={() => setError('')}>
            {activity ? '学习活动' : '原对话'}
          </a>处理。</>);
        return;
      }
      if (remove && !window.confirm('删除这条空对话？未发送的草稿和临时附件也会删除。')) return;
      setBusy(true);
      const query = new URLSearchParams({session_id:sid});
      if (!remove) query.set('archived', String(!archived));
      await request(projectUrl(project) + (remove ? '/chats?' : '/chat-archive?') + query,
        {method: remove ? 'DELETE' : 'PUT'});
      if (remove) chatDrafts(browserStore.tab, project, sid).clear();
      if (onRestore) {
        onRestore();
        return;
      }
      sessions.removed(sid);
      const current = projectRoute(address);
      if (nav.current && address === window.location.hash && current?.id === project &&
          current.view === 'chat' && current.session === sid) {
        window.location.replace(projectLink(project));
      }
    } catch (err) {
      setError(message(err));
      sessions.refresh();
    } finally { setBusy(false); }
  }

  return <nav ref={nav} className="side-recent" aria-label={label}>
    {error && <p role="alert" className="side-recent-empty">{error}</p>}
    {!archived && activeSession && !sessions.sessions.some(row => row.session_id === activeSession) &&
      <a className="side-recent-item" href={chatLink(project, activeSession)} aria-current="page">当前会话</a>}
    {sessions.sessions.map(row => {
      const sid = row.session_id;
      const href = sid ? chatLink(project, sid) : row.legacy_id
        ? projectLink(project, 'activities') + '?' + new URLSearchParams({run:row.legacy_id}) : '';
      if (!href) return null;
      const active = sid ? sid === activeSession : row.legacy_id === activeRun;
      const action = archived ? '恢复' : row.empty ? '删除' : '归档';
      return <div className="side-recent-row" key={href}>
        <a className="side-recent-item" href={href} aria-current={active ? 'page' : undefined}
          title={row.title}>{row.title}</a>
        {!readOnly && sid && typeof row.empty === 'boolean' &&
          <button type="button" disabled={busy} onClick={() => void change(row)}
            aria-label={action + '对话「' + row.title + '」'}>{action}</button>}
      </div>;
    })}
    {sessions.loading && !sessions.sessions.length && <p className="side-recent-empty">正在读取{label}…</p>}
    {sessions.error && !sessions.loading && <p className="side-recent-empty">
      {label}读取失败 <button type="button" onClick={sessions.refresh}>重新读取{label}</button>
    </p>}
    {archived && !sessions.loading && !sessions.error && !sessions.sessions.length &&
      <p className="side-recent-empty">暂无归档对话</p>}
    {sessions.before !== null && <button type="button" className="side-recent-more"
      onClick={() => void sessions.more()}>更多会话</button>}
  </nav>;
}
