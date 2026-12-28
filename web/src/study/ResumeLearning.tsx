import { useEffect, useRef, useState } from 'react';
import { projectUrl, request } from '../api/client';
import type { components } from '../api/generated';
import { chatLink, studyLink, type ChatOrigin } from '../learning/navigation';
import { Icon } from '../ui/Icon';
import { useNewChat, type ChatSessions } from './useChatSessions';
import './resume.css';

type Props = {
  project: {id: string; title: string};
  origin: ChatOrigin;
  sessions: ChatSessions;
};
type Discussions = components['schemas']['ChatOrigins'];
type StudyHome = {path_id: string | null; next: {
  reason: string; session_id: string | null; card: {prompt: string} | null;
} | null};

function excerpt(prompt: string) {
  const chars = Array.from(prompt);
  return chars.length > 90 ? chars.slice(0, 90).join('') + '…' : prompt;
}

function DiscussionsList({project, origin}: {project: string; origin: ChatOrigin}) {
  const [page, setPage] = useState<Discussions>();
  const [before, setBefore] = useState<number | null>(null);
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    const url = projectUrl(project) + '/chat-origins' + (before === null ? '' : '?before=' + before);
    request<Discussions>(url, {signal, cache:'no-store'}).then(data => {
      if (signal.aborted) return;
      setPage(previous => ({
        discussions:[...(previous?.discussions ?? []), ...data.discussions],
        before:data.before,
      }));
    }).catch(() => { if (!signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [project, before, retry]);

  return <section className="resume-discussions" aria-label="本课讨论">
    <h3>按原题找讨论</h3>
    {page && !page.discussions.length && <p>本课还没有聊过的问题。</p>}
    {page?.discussions.map(item => {
      const latest = chatLink(project, item.session_id);
      const current = origin.session === item.session_id;
      return <article key={item.session_id}>
        <a className="resume-discussion" href={latest}>
          <span>
            <strong>{excerpt(item.first_prompt)}</strong>
            {item.last_id !== item.first_id && <small>最后问过 · {excerpt(item.last_prompt)}</small>}
          </span>
          <span>{current ? '当前讨论' : '接着聊'} <Icon name="right" size={14} /></span>
        </a>
        <a className="resume-original" href={chatLink(project, item.session_id, item.first_id)}>核对原题</a>
      </article>;
    })}
    {failed ? <p role="alert">暂时读不到讨论。<button onClick={() => {
      setFailed(false);
      setRetry(n => n + 1);
    }}>重新读取</button></p>
      : !page || (before !== null && page.before === before) ? <p role="status">正在读取讨论…</p>
      : page.before !== null && <button onClick={() => setBefore(page.before)}>更早的讨论</button>}
  </section>;
}

function PendingQuestion({origin}: {origin: ChatOrigin}) {
  const {project} = origin;
  const [pending, setPending] = useState<{path: string; question: string}>();
  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    request<StudyHome>(projectUrl(project) + '/learning-home', {signal, cache:'no-store'})
      .then(({path_id, next}) => {
        if (!signal.aborted && path_id && next?.reason === 'answer_pending' && next.session_id && next.card) {
          setPending({path:path_id, question:next.card.prompt});
        }
      }).catch(() => { /* The learning home remains accessible for a fresh check. */ });
    return () => controller.abort();
  }, [project]);

  return pending && <a className="resume-pending" href={studyLink(project, 'learn', origin, {pathId:pending.path})}>
    <strong>核对待答题 <Icon name="right" size={14} /></strong>
    <span>{excerpt(pending.question)}</span>
  </a>;
}

function ResumeDialog({project, origin, sessions, dismiss}: Props & {dismiss: () => void}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const {newChat, newChatBusy, newChatError} = useNewChat(sessions);
  useEffect(() => {
    const element = dialog.current!;
    element.showModal();
    return () => element.close();
  }, []);
  return <dialog ref={dialog} className="resume-dialog" aria-label="接着学" onClose={dismiss}
    onClick={event => {
      if ((event.target as Element).closest('a')) dialog.current?.close();
    }}>
    <header>
      <div><h2>接着学</h2><p>{project.title}</p></div>
      <button type="button" aria-label="关闭续学窗口" onClick={() => dialog.current?.close()}>
        <Icon name="close" />
      </button>
    </header>
    <nav className="resume-links" aria-label="本课学习记录">
      <a href={studyLink(project.id, 'learn', origin)}><Icon name="route" />学习路径</a>
      <a href={studyLink(project.id, 'records', origin)}><Icon name="list" />我的作答</a>
      <a href={studyLink(project.id, 'library', origin, {tab:'notebook'})}><Icon name="notes" />课程笔记</a>
    </nav>
    <div className="resume-new">
      <button type="button" disabled={newChatBusy} onClick={() => void newChat()}>
        <Icon name="plus" size={16} />另开聊天
      </button>
      <small>不带入旧讨论，保留已授权的偏好。</small>
    </div>
    {newChatError && <p role="alert">{newChatError}</p>}
    <PendingQuestion origin={origin} />
    <DiscussionsList project={project.id} origin={origin} />
  </dialog>;
}

export function ResumeLearning(props: Props) {
  const [open, setOpen] = useState(false);
  return <>
    <button type="button" className="resume-open" aria-haspopup="dialog" onClick={() => {
      window.dispatchEvent(new CustomEvent('studyroute:popover', {detail:'resume'}));
      setOpen(true);
    }}>
      <Icon name="clock" size={16} /><strong>接着学</strong><span>找讨论、待答题或笔记</span>
      <Icon name="down" size={14} />
    </button>
    {open && <ResumeDialog {...props} dismiss={() => setOpen(false)} />}
  </>;
}
