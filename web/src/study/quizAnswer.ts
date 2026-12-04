import type { components } from '../api/generated';

type Kind = components['schemas']['QuizRequest']['question_types'][number];

export function formatQuizAnswer(kind: Kind, fields: string[]): string | null {
  if (!fields.length || fields.some((value) => !value.trim())) return null;
  return kind === 'fill_in_blank' && fields.length > 1 ? JSON.stringify(fields) : fields[0];
}
