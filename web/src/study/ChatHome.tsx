import { useCallback, useEffect, useRef, useState } from 'react';
import { projectUrl, request } from '../api/client';
import { chatLink, projectLink, projectRoute, studyLink, type ChatOrigin } from '../learning/navigation';
import { ChatThread } from './ChatThread';
import { ResumeLearning } from './ResumeLearning';
import { WorkspaceFiles } from './WorkspaceFiles';
import type { ChatSessions } from './useChatSessions';

/* Shared demos have no composer when the workspace has no saved conversations. */
function SampleReadingLinks({project}: {project: string}) {
  const [available, setAvailable] = useState({materials:false, notes:false});
  useEffect(() => {
    const controller = new AbortController();
    const hasItems = async (collection: string) => {
      const rows = await request<{id:string}[]>(projectUrl(project) + '/' + collection, {signal:controller.signal});
      return rows.some(row => !!row.id);
    };
    void Promise.allSettled([hasItems('materials'), hasItems('notes')]).then(([materials, notes]) => {
      if (!controller.signal.aborted) setAvailable({
        materials:materials.status === 'fulfilled' && materials.value,
        notes:notes.status === 'fulfilled' && notes.value,
      });
    });
    return () => controller.abort();
  }, [project]);

  return <div className="chat-home-state chat-sample-start">
    <h1>浏览学习样例</h1>
    <p role="status">这个工作区还没有已保存的对话。</p>
    {(available.notes || available.materials) && <nav aria-label="浏览示例内容">
      {available.notes && <a href={studyLink(project, 'library', undefined, {tab:'notebook'})}>查看示例笔记</a>}
      {available.materials && <a href={studyLink(project, 'library')}>阅读示例资料</a>}
    </nav>}
  </div>;
}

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

  const [standaloneFiles, setStandaloneFiles] = useState(false);
  const fileRoute = !session && !readOnly && tab === 'workfiles';
  const cleared = sessions.hasHidden && !list.length && before === null && !readOnly;

  // ChatHome, not the rail, owns the one automatic "new conversation" action.
  // The address is remembered so a failed or late response cannot create twice.
  useEffect(() => {
    // Once files have opened without a chat, a list retry must not
    // replace the active preview or start a conversation behind it.
    if (!fileRoute && standaloneFiles) setStandaloneFiles(false);
    if (session || (fileRoute && standaloneFiles)) {
      addressed.current = '';
      return;
    }
    if (sessionsLoading) return;
    if (sessionsError || cleared) {
      if (fileRoute) setStandaloneFiles(true);
      return;
    }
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
      if (fileRoute) setStandaloneFiles(true);
      addressed.current = address;
      return;
    }
    addressed.current = address;
    void create(tab, {replace:true}).catch(() => undefined);
  }, [before, cleared, create, fileRoute, list, project.id, readOnly, session, sessionsError, sessionsLoading, standaloneFiles, tab]);

  function retry() {
    addressed.current = '';
    refresh();
  }

  if (!session) {
    if (fileRoute && standaloneFiles) {
      return <section className="chat-home" aria-label={project.title}>
        <div className="chat-files-scroll">
          <div className="chat-files-inner">
            <WorkspaceFiles project={project.id} expanded onExpandedChange={() => onTabChange?.(null)} />
          </div>
        </div>
      </section>;
    }
    return <section className="chat-home" aria-label={`${project.title} 对话`}>
      {sessionsError
        ? <div className="chat-home-state">
          <p role="alert">{sessionsError}</p>
          <button type="button" className="quiet" onClick={retry}>重新读取对话</button>
        </div>
        : cleared && !sessionsLoading
          ? <div className="chat-home-state">
            <p role="status">暂无最近对话</p>
            <button type="button" className="quiet" onClick={() => void create().catch(() => undefined)}>开始新对话</button>
          </div>
        : readOnly && !sessionsLoading && !list.length && before === null
          ? <SampleReadingLinks key={project.id} project={project.id} />
          : <p role="status" className="chat-home-state">
            {readOnly && !sessionsLoading && before !== null && !list.length
              ? '可从导航查看更早的对话。' : '正在准备对话…'}
          </p>}
    </section>;
  }

  return <section className="chat-home" aria-label={`${project.title} 对话`}>
    {!readOnly && <button type="button" className="chat-write-skip"
      onClick={() => document.getElementById('chat-composer')?.focus()}>写消息</button>}
    {!readOnly && !tab && <ResumeLearning key={JSON.stringify([session, anchor])}
      project={project} origin={{project:project.id, session, message:anchor || undefined}} sessions={sessions} />}
    <ChatThread key={JSON.stringify([project.id, session, anchor])} readOnly={readOnly} project={project.id}
      session={session} anchor={anchor} onSent={refresh} onPosition={updatePosition}
      tab={tab} onTabChange={onTabChange}
      topic={topic} onTopicChange={text => setTopicDraft({session, text})} />
  </section>;
}
