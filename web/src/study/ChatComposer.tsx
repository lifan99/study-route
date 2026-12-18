import { useRef } from 'react';
import type { FormEventHandler, KeyboardEvent, ReactNode } from 'react';
import { Icon } from '../ui/Icon';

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

  function keyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== 'Enter' || event.shiftKey) return;
    if (composing.current || event.nativeEvent.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    if (!disabled && prompt.trim()) event.currentTarget.form?.requestSubmit();
  }

  return <form className="chat-composer" onSubmit={onSend}
    onKeyDown={event => {
      if (event.key === 'Enter' && event.target instanceof HTMLInputElement) event.preventDefault();
    }}>
    <label className="chat-composer-label" htmlFor="chat-composer">消息</label>
    <textarea id="chat-composer" value={prompt} maxLength={2000} placeholder={placeholder}
      onChange={event => onPrompt(event.target.value)}
      onCompositionStart={() => { composing.current = true; }}
      onCompositionEnd={() => { composing.current = false; }}
      onKeyDown={keyDown} />
    {notice && <div className="chat-composer-notice">{notice}</div>}
    <div className="chat-composer-tools">
      <div className="chat-composer-tool-list">{tools}</div>
      <button type="submit" className="chat-send" aria-label={active ? '发送新任务' : '发送'}
        title={active ? '发送新任务' : '发送'} disabled={disabled || !prompt.trim()}>
        <Icon name="up" size={21} />
      </button>
    </div>
  </form>;
}
