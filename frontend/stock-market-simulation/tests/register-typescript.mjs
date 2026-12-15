// Test-only loader: reuse the project's installed TypeScript; no runtime dependency.
import { registerHooks } from 'node:module';
import { readFileSync, existsSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';
import path from 'node:path';
import ts from 'typescript';
const root = path.resolve(fileURLToPath(new URL('..', import.meta.url)));
registerHooks({
  resolve(specifier, context, next) {
    if (specifier.startsWith('@/')) specifier = pathToFileURL(path.join(root, 'src', specifier.slice(2))).href;
    if (specifier.startsWith('file:') || specifier.startsWith('./') || specifier.startsWith('../')) {
      const url = specifier.startsWith('file:') ? new URL(specifier) : new URL(specifier, context.parentURL);
      const file = fileURLToPath(url);
      if (!path.extname(file)) for (const suffix of ['.ts', '.tsx']) {
        if (existsSync(file + suffix)) return next(pathToFileURL(file + suffix).href, context);
      }
    }
    return next(specifier, context);
  },
  load(url, context, next) {
    if (/\.tsx?$/.test(url) && !url.includes('/node_modules/')) {
      return { format: 'module', shortCircuit: true, source: ts.transpileModule(readFileSync(new URL(url), 'utf8'), { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText };
    }
    return next(url, context);
  },
});
