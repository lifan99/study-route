import { useRef } from 'react';
import type { FormEventHandler, KeyboardEvent, ReactNode } from 'react';
import { Icon } from '../ui/Icon';

const promptLimit = 2000;

export type ChatComposerProps = {
  prompt: string;
  onPrompt: (text: string) => void;
  onSend: FormEventHandler<HTMLFormElement>;
  disabled: boolean;
  active: boolean;
  tools: ReactNode;
  notice: ReactNode;
  placeholder?: string;
};

export function ChatComposer({prompt, onPrompt, onSend, disabled, active, tools, notice,
  placeholder = '继续提问…'}: ChatComposerProps) {
  const composing = useRef(false);
  // The server counts Unicode code points in the trimmed message. HTML
  // maxLength counts UTF-16 units and drops the end of a paste before onChange.
  const text = prompt.trim();
  const excess = Array.from(text).length - promptLimit;
  const blocked = disabled || !text || excess > 0;

  function keyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== 'Enter' || event.shiftKey) return;
    if (composing.current || event.nativeEvent.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    if (!blocked) event.currentTarget.form?.requestSubmit();
  }

  return <form className="chat-composer" onSubmit={event => {
      if (blocked) event.preventDefault();
      else onSend(event);
    }}
    onKeyDown={event => {
      if (event.key === 'Enter' && event.target instanceof HTMLInputElement) event.preventDefault();
    }}>
    <label className="chat-composer-label" htmlFor="chat-composer">消息</label>
    <textarea id="chat-composer" value={prompt} placeholder={placeholder}
      aria-invalid={excess > 0 || undefined} aria-describedby={excess > 0 ? 'chat-length' : undefined}
      onChange={event => onPrompt(event.target.value)}
      onCompositionStart={() => { composing.current = true; }}
      onCompositionEnd={() => { composing.current = false; }}
      onKeyDown={keyDown} />
    {excess > 0 && <p id="chat-length" className="chat-composer-note" role="status">
      每条消息最多 {promptLimit} 字，已超出 {excess} 字。请删减后再发送。
    </p>}
    {notice && <div className="chat-composer-notice">{notice}</div>}
    <div className="chat-composer-tools">
      <div className="chat-composer-tool-list">{tools}</div>
      <button type="submit" className="chat-send" aria-label={active ? '发送新任务' : '发送'}
        title={active ? '发送新任务' : '发送'} disabled={blocked}>
        <Icon name="up" size={21} />
      </button>
    </div>
  </form>;
}
