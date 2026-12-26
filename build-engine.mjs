import { copyFileSync, mkdirSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { arch, platform } from 'node:process';
import { resolve } from 'node:path';

const os = { win32: 'win', linux: 'linux', darwin: 'osx' }[platform];
const cpu = { x64: 'x64', arm64: 'arm64' }[arch];
if (!os || !cpu) throw new Error('Unsupported build platform');
const output = 'src-tauri/engine';
mkdirSync(output, { recursive: true });
function build(tool, args) {
  const completed = spawnSync(tool, args, { stdio: 'inherit' });
  if (completed.error) throw completed.error;
  if (completed.status !== 0) process.exit(completed.status ?? 1);
}

build('dotnet', [
  'publish', 'backend/hl-engine.csproj', '-c', 'Release', '-r',
  process.env.HL_RID || (os + '-' + cpu), '-o', output,
]);
for (const name of ['extract-pdf.py', 'extract-word.ps1', 'extract-legacy-office.ps1', 'extract-rtf.py', 'extract-rtf.ps1',
  'layout.py', 'matching.py', 'platform_paths.py', 'review.py', 'workspace.py', 'requirements.txt']) {
  copyFileSync('backend/' + name, output + '/' + name);
}

const helperScripts = ['extract-pdf.py', 'extract-rtf.py', 'review.py'];
build(process.env.HL_BUILD_PYTHON || (platform === 'win32' ? 'python' : 'python3'), [
  '-m', 'PyInstaller', '--noconfirm', '--onedir', '--name', 'hl-python',
  '--distpath', output, '--workpath', 'backend/obj/pyinstaller', '--specpath', 'backend/obj/pyinstaller',
  '--paths', 'backend', '--hidden-import', 'review',
  '--hidden-import', 'workspace',
  '--hidden-import', 'platform_paths',
  ...(platform === 'win32' ? [] : ['--hidden-import', 'striprtf.striprtf']),
  '--hidden-import', 'pymupdf', '--copy-metadata', 'pymupdf',
  ...helperScripts.flatMap(file => ['--add-data', resolve('backend', file) + ':.']),
  'backend/helpers.py',
]);
