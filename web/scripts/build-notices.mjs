// Keep dependency notices with the static files, including self-hosted math fonts.
import {readFile, readdir, writeFile} from 'node:fs/promises';
import {join} from 'node:path';

const {packages} = JSON.parse(await readFile('package-lock.json', 'utf8'));
const groups = new Map();
for (const [dir, entry] of Object.entries(packages)) {
  if (!dir || entry.dev) continue;
  const name = dir.split('node_modules/').at(-1);
  const files = await readdir(dir);
  const notice = files.find(file => /^licen[cs]e(\.(md|txt))?$/i.test(file));
  // These two published packages refer to their shared repository license.
  // https://github.com/remarkjs/remark-math/blob/main/license
  const source = notice ? join(dir, notice) :
    ['remark-math', 'rehype-katex'].includes(name) ? 'scripts/remark-math.LICENSE' : null;
  if (!source) throw new Error('Missing license for ' + name);
  const text = (await readFile(source, 'utf8')).trim();
  if (!groups.has(text)) groups.set(text, []);
  groups.get(text).push(name + '@' + entry.version);
}

const sections = [...groups].map(([text, names]) => names.join(', ') + '\n\n' + text);
await writeFile('dist/third-party-notices.txt', sections.join('\n\n---\n\n') + '\n');
