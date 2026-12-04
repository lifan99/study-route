import type { Turn } from '../api/client';

export function CoverageNote({ coverage }: Pick<Turn, 'coverage'>) {
  if (coverage === 'partial') return <p>本次材料只支持判断目标的一部分。</p>;
  if (coverage === 'missing') return <p>本次材料中未找到判断这个目标的依据。</p>;
  return null;
}
