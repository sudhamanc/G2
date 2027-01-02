// @vitest-environment node
/**
 * The built app must carry the styles of the @galaxy/ui-kit components. The
 * package is linked through node_modules, which Tailwind skips by default:
 * without them a shared dialog opens off screen while the page is locked, so
 * every button that opens one appears to do nothing.
 *
 * The class names are read from the components. Tailwind also scans this file,
 * so a name written here would be built and the test would always pass.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import tailwindcss from '@tailwindcss/vite';
import { build, type Rollup } from 'vite';
import { expect, it } from 'vitest';

const root = path.resolve(import.meta.dirname, '../..');
const kit = path.resolve(root, '../../packages/ui-kit/src');

it.each(['Modal.tsx', 'ConfirmAction.tsx'])('builds every style of the shared %s', async (component) => {
  const source = readFileSync(path.join(kit, component), 'utf8');
  const names = new Set([...source.matchAll(/className="([^"]+)"/g)].flatMap((match) => match[1]!.split(/\s+/)));
  expect(names.size).toBeGreaterThan(20);

  const result = (await build({
    root,
    configFile: false,
    logLevel: 'silent',
    plugins: [tailwindcss()],
    build: { write: false, rollupOptions: { input: path.join(kit, 'theme.css') } },
  })) as Rollup.RollupOutput;
  const css = result.output
    .flatMap((file) => (file.type === 'asset' && file.fileName.endsWith('.css') ? [String(file.source)] : []))
    .join('\n')
    .replaceAll('\\', '');

  expect([...names].filter((name) => !css.includes(`.${name}{`) && !css.includes(`.${name}:`))).toEqual([]);
});
