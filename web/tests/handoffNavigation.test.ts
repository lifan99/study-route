import assert from 'node:assert/strict';
import test from 'node:test';
import { projectRoute, sectionLink, settingsLink, studyLink } from '../src/learning/navigation.ts';

test('a saved learning link keeps its own receipt through navigation and settings', () => {
  const origin = {project: 'p', session: 's', message: 'same', receipt: 'a'.repeat(64)};
  const href = studyLink('p', 'learn', origin, {pathId: 'path', handoff: true});
  const route = projectRoute(href)!;
  assert.equal(route.origin?.receipt, origin.receipt);
  assert.equal(route.href, href);
  assert.equal(new URLSearchParams(settingsLink(route).split('?')[1]).get('return'), href);
  assert.doesNotMatch(studyLink('p', 'learn', route.origin, {pathId: 'path'}), /receipt=/);
  const legacy = studyLink('p', 'learn', {...origin, receipt: undefined}, {pathId: 'path', handoff: true});
  assert.notEqual(legacy, href);
  assert.equal(projectRoute(legacy)?.origin?.receipt, undefined);
});


test('T01 组织与旧链接', () => {
  const u = sectionLink('#/projects/p/organizer?fromProject=p&fromSession=s', 'calendar');
  assert.equal(projectRoute(u)?.tab, 'calendar');
  assert.equal(projectRoute(u)?.origin?.session, 's');
  assert.equal(projectRoute('#/projects/p/library?tab=unknown')?.tab, null);
  assert.equal(projectRoute('#/projects/p/activities?run=r')?.params.get('run'), 'r');
});
