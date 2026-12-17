// Derive the browser contract from the actual FastAPI routes without touching the user's data.
import { execFileSync } from 'node:child_process';
import console from 'node:console';
import { readFile, writeFile } from 'node:fs/promises';
import { dirname, join, resolve } from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';
import openapiTS, { astToString } from 'openapi-typescript';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const python = process.env.STUDYROUTE_PYTHON || join(root, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const exportSchema = [
  'import json, tempfile',
  'from pathlib import Path',
  'from study_route.app import create_app',
  'with tempfile.TemporaryDirectory() as data:',
  '    print(json.dumps(create_app(Path(data), study_v2=True).openapi()))',
].join('\n');
const schema = JSON.parse(execFileSync(python, ['-c', exportSchema], { cwd: root, encoding: 'utf8' }));
const prefix = '// Generated from the FastAPI OpenAPI schema; update with node scripts/check-api.mjs --write.\n';
const output = prefix + astToString(await openapiTS(schema));
const path = join(root, 'web/src/api/generated.ts');
if (process.argv.includes('--write')) {
  await writeFile(path, output);
} else if ((await readFile(path, 'utf8').catch(() => '')) !== output) {
  console.error('API 类型需要更新，请在 web/ 运行 node scripts/check-api.mjs --write。');
  process.exitCode = 1;
}
