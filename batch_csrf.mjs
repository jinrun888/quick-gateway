// batch_csrf.mjs —— 串行给一批号补 csrf（内部调用 grab_csrf_long）
// 用法: node batch_csrf.mjs 2010,2016,2017
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';

const run = promisify(execFile);
const ids = String(process.argv[2] || '').split(',').map(Number).filter((x) => !isNaN(x));
console.log(`补 csrf: ${ids.length} 个 -> ${ids.join(',')}`);

let ok = 0;
for (const idx of ids) {
  try {
    const { stdout } = await run('node', ['grab_csrf_long.mjs', String(idx)],
      { timeout: 300000, maxBuffer: 4 * 1024 * 1024, encoding: 'utf8' });
    const line = (stdout || '').split('\n').find((l) => l.includes('csrf=') || l.includes('已写入'));
    if (line && line.includes('csrf=')) ok++;
    console.log(`  [${idx}] ${(line || '').trim().slice(0, 110)}`);
  } catch (e) {
    console.log(`  [${idx}] ❌ ${String(e.message || e).slice(0, 90)}`);
  }
}
console.log(`\n完成: ${ok}/${ids.length}`);