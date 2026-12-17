import type { components } from '../api/generated';

export type ReasoningEffort = NonNullable<components['schemas']['Request']['reasoning_effort']>;
export type ReasoningChoice = ReasoningEffort | 'auto';

const labels: Record<ReasoningEffort, string> = {
  off: '关闭',
  low: '低',
  high: '高',
  max: '最高',
};

export function ChatReasoningChoice({ label, options, value, onChange }: {
  label: string;
  options: readonly ReasoningEffort[];
  value: ReasoningChoice;
  onChange: (choice: ReasoningChoice) => void;
}) {
  return <label>
    {label}
    <select value={value} onChange={e => {
      const selected = e.target.value;
      onChange(options.find(level => level === selected) ?? 'auto');
    }}>
      <option value="auto">自动（模型默认）</option>
      {options.map(level => <option key={level} value={level}>{labels[level]}</option>)}
    </select>
  </label>;
}

export function reasoningKey(projectId: string, session: string): string {
  return 'studyroute.chat.reasoning.' + JSON.stringify([projectId, session]);
}

export function supportedReasoning(options: readonly ReasoningEffort[], value: string | null): ReasoningChoice {
  return options.find(level => level === value) ?? 'auto';
}
