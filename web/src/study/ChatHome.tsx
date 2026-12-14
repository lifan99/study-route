import { useCallback, useEffect, useState } from 'react';
import { message, post, projectUrl, request } from '../api/client';
import type { Project } from '../api/client';
import { chatLink, projectLink, studyLink, type ChatOrigin } from '../learning/navigation';
import { WorkspaceFiles } from './WorkspaceFiles';
import { ChatThread } from './ChatThread';

type Session = {session_id: string | null; legacy_id: string | null; title: string};
type SessionPage = {sessions: Session[]; before: number | null};

export function ChatHome({project, session, anchor, onPosition, readOnly}: {
  readOnly?: boolean;
  project: Project; session: string; anchor: string; onPosition: (value: ChatOrigin) => void;
}) {
  const endpoint = projectUrl(project.id) + '/chats';
  const newSession = useCallback(() => post<{session_id: string}>(endpoint, {}), [endpoint]);
  const [list, setList] = useState<SessionPage>({sessions: [], before: null});
  const [position, setPosition] = useState<ChatOrigin>();
  const [topicDraft, setTopicDraft] = useState({session: '', text: ''});
  const topic = topicDraft.session === session ? topicDraft.text : '';
  const here = position?.project === project.id && position.session === session ? position :
    {project: project.id, session, message: anchor || undefined};
  const updatePosition = useCallback((value: ChatOrigin) => {
    setPosition(value);
  }, []);
  useEffect(() => {
    if (position?.session === session) onPosition({...position, topic});
  }, [onPosition, position, session, topic]);
  const [error, setError] = useState('');
  const [generation, setGeneration] = useState(0);
  const refreshList = useCallback(() => setGeneration(n => n + 1), []);
  useEffect(() => {
    const signal = new AbortController();
    async function load() {
      const page = await request<SessionPage>(endpoint, {signal: signal.signal});
      if (signal.signal.aborted) return;
      setList(page);
      setError('');
      if (!session) {
        const first = page.sessions.find(s => s.session_id)?.session_id || (!readOnly && (await newSession()).session_id);
        if (first && !signal.signal.aborted) window.location.replace(chatLink(project.id, first));
      }
    }
    void load().catch(e => { if (!signal.signal.aborted) setError(message(e)); });
    return () => signal.abort();
  }, [endpoint, generation, project.id, session, newSession, readOnly]);
  async function create() {
    const address = window.location.hash;
    try {
      const result = await newSession();
      if (window.location.hash === address) window.location.hash = chatLink(project.id, result.session_id);
    } catch (e) { setError(message(e)); }
  }
  async function more() {
    try {
      const page = await request<SessionPage>(endpoint + '?before=' + list.before);
      setList(old => old.before === list.before ? {
        sessions: [...old.sessions, ...page.sessions.filter(s => !old.sessions.some(o => o.session_id === s.session_id && o.legacy_id === s.legacy_id))],
        before: page.before,
      } : old);
    } catch (e) { setError(message(e)); }
  }
  return <section className="chat-home">
    <h1>{project.title}</h1>
    <nav className="actions chat-navigation" aria-label="聊天导航">
        <a className="primary" href={studyLink(project.id, 'learn', {...here, topic})}>去学习</a>
        <label>学习主题（可选）<input maxLength={120} value={topic} onChange={e => setTopicDraft({session, text: e.target.value})} /></label>
        <a href={projectLink(project.id, 'activities')}>学习活动与作品</a>
        {!readOnly && session && <button className="quiet"
          onClick={() => document.getElementById('chat-composer')?.focus()}>写消息</button>}
    </nav>
    <div className="actions">
      <label>聊天会话 <select value={'chat:' + session} onChange={e => {
        const value = e.target.value;
        window.location.hash = value.startsWith('run:')
          ? projectLink(project.id, 'activities') + '?' + new URLSearchParams({run: value.slice(4)})
          : chatLink(project.id, value.slice(5));
      }}>
        {!list.sessions.some(s => s.session_id === session) && <option value={'chat:' + session}>当前会话</option>}
        {list.sessions.map(s => {
          const value = s.session_id ? 'chat:' + s.session_id : 'run:' + s.legacy_id;
          return <option key={value} value={value}>{s.title}{!s.session_id && '（旧活动）'}</option>;
        })}
      </select></label>
      <button disabled={readOnly} onClick={() => void create()}>新建聊天</button>
      {list.before !== null && <button onClick={() => void more()}>更多会话</button>}
    </div>
    {error && <p role="alert">{error} <button onClick={refreshList}>重新读取</button></p>}
    {!readOnly && <WorkspaceFiles project={project.id} />}
    {session && <ChatThread readOnly={readOnly} key={JSON.stringify([project.id, session, anchor])} project={project.id}
      session={session} anchor={anchor} onSent={refreshList} onPosition={updatePosition} />}
  </section>;
}
