import assert from 'node:assert/strict';
import {test} from 'node:test';
import {formatQuizAnswer} from '../src/study/quizAnswer.ts';

test('多空答案保留顺序及原话，缺一空不能交卷', () => {
  assert.equal(formatQuizAnswer('fill_in_blank', ['甲','']), null);
  assert.equal(formatQuizAnswer('fill_in_blank', [' 甲 ','乙']), '[" 甲 ","乙"]');
  assert.equal(formatQuizAnswer('coding', ['  return x\n']), '  return x\n');
});
