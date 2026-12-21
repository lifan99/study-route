import { useCallback, useEffect, useRef, useState } from 'react';
import { chatLink, projectLink, projectRoute, type ChatOrigin } from '../learning/navigation';
import { ChatThread } from './ChatThread';
import type { ChatSessions } from './useChatSessions';

export function ChatHome({project, session, anchor, onPosition, readOnly, sessions, tab, onTabChange}: {
  readOnly?: boolean;
  project: {id: string; title: string};
  session: string;
  anchor: string;
  onPosition: (value: ChatOrigin) => void;
  sessions: ChatSessions;
  tab?: string | null;
  onTabChange?: (value: 'jobs' | 'workfiles' | null) => void;
}) {
  const [position, setPosition] = useState<ChatOrigin>();
  const [topicDraft, setTopicDraft] = useState({session: '', text: ''});
  const topic = topicDraft.session === session ? topicDraft.text : '';
  const addressed = useRef('');
  const updatePosition = useCallback((value: ChatOrigin) => { setPosition(value); }, []);
  const {loading: sessionsLoading, error: sessionsError, sessions: list, before, create, refresh} = sessions;

  useEffect(() => {
    if (position?.session === session) onPosition({...position, topic});
  }, [onPosition, position, session, topic]);

  // ChatHome, not the rail, owns the one automatic "new conversation" action.
  // The address is remembered so a failed or late response cannot create twice.
  useEffect(() => {
    if (session) {
      addressed.current = '';
      return;
    }
    if (sessionsLoading || sessionsError) return;
    const address = window.location.hash;
    if (addressed.current === address) return;
    // The address can change before hashchange unmounts this chat.
    const route = projectRoute(address);
    if (route?.view !== 'chat' || route.id !== project.id || route.session) return;
    const first = list.find(item => item.session_id || item.legacy_id);
    if (first) {
      addressed.current = address;
      if (first.session_id) {
        window.location.replace(chatLink(project.id, first.session_id, undefined, tab));
      } else if (first.legacy_id) {
        window.location.replace(projectLink(project.id, 'activities') + '?' +
          new URLSearchParams({run: first.legacy_id}));
      }
      return;
    }
    if (before !== null || readOnly) {
      addressed.current = address;
      return;
    }
    addressed.current = address;
    void create(tab, {replace:true}).catch(() => undefined);
  }, [before, create, list, project.id, readOnly, session, sessionsError, sessionsLoading, tab]);

  function retry() {
    addressed.current = '';
    refresh();
  }

  if (!session) {
    return <section className="chat-home" aria-label={`${project.title} 对话`}>
      {sessionsError
        ? <div className="chat-home-state">
          <p role="alert">{sessionsError}</p>
          <button type="button" className="quiet" onClick={retry}>重新读取对话</button>
        </div>
        : <p role="status" className="chat-home-state">
          {!readOnly || sessionsLoading ? '正在准备对话…' : '只读样例暂无可恢复的对话。'}
        </p>}
    </section>;
  }

  return <section className="chat-home" aria-label={`${project.title} 对话`}>
    {!readOnly && <button type="button" className="chat-write-skip"
      onClick={() => document.getElementById('chat-composer')?.focus()}>写消息</button>}
    <ChatThread key={JSON.stringify([project.id, session, anchor])} readOnly={readOnly} project={project.id}
      session={session} anchor={anchor} onSent={refresh} onPosition={updatePosition}
      tab={tab} onTabChange={onTabChange}
      topic={topic} onTopicChange={text => setTopicDraft({session, text})} />
  </section>;
}
