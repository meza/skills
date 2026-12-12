import { spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const root = fileURLToPath(new URL('../../../../../../', import.meta.url));
const viewer = fileURLToPath(new URL('../', import.meta.url));
const viewerPath = relative(root, viewer).split(sep).join('/');
const { packageManager } = require('../../../../../../package.json');
const { version: playwrightVersion } = require('@playwright/test/package.json');

const result = spawnSync(
  'docker',
  [
    'run',
    '--rm',
    '-t',
    '--mount',
    `type=bind,source=${root},target=/workspace`,
    '--mount',
    'type=volume,target=/workspace/node_modules,volume-nocopy',
    '--mount',
    `type=volume,target=/workspace/${viewerPath}/node_modules,volume-nocopy`,
    '--workdir',
    '/workspace',
    `mcr.microsoft.com/playwright:v${playwrightVersion}-noble`,
    '/bin/bash',
    '-ec',
    'npm install --global "$1" && shift && pnpm --filter eval-viewer install --frozen-lockfile && pnpm --filter eval-viewer run test:visual "$@"',
    '--',
    packageManager,
    ...process.argv.slice(2)
  ],
  { stdio: 'inherit' }
);

if (result.error) {
  console.error(result.error.message);
}
process.exitCode = result.status ?? 1;
