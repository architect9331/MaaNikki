import fs from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import ts from 'typescript';

const SRC_DIR = path.resolve(import.meta.dirname, '..', 'src');

// 注册测试专用加载钩子：
// 1. 解析 `@/` 路径别名与无扩展名 `.ts`/`.tsx` 导入
// 2. 在裸 Node 测试环境下为 Vite 的 `import.meta.env` 提供安全默认值
// 3. 允许像 Vite 一样不带 `type: 'json'` 直接导入 JSON
// 4. 用 TypeScript 转译源码，去掉未标 `type` 的类型导入（Node 自带的类型剥离不处理）
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith('@/')) {
      const base = path.resolve(SRC_DIR, specifier.slice(2));
      const candidates = [base, `${base}.ts`, `${base}.tsx`, path.join(base, 'index.ts')];
      for (const candidate of candidates) {
        if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
          return { url: pathToFileURL(candidate).href, shortCircuit: true };
        }
      }
    }
    if ((specifier.startsWith('./') || specifier.startsWith('../')) && context.parentURL) {
      const parentDir = path.dirname(fileURLToPath(context.parentURL));
      const base = path.resolve(parentDir, specifier);
      const candidates = [base, `${base}.ts`, `${base}.tsx`, path.join(base, 'index.ts')];
      for (const candidate of candidates) {
        if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
          return { url: pathToFileURL(candidate).href, shortCircuit: true };
        }
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.startsWith('file:') && url.endsWith('.json')) {
      const importAttributes = { ...context.importAttributes, type: 'json' };
      return nextLoad(url, { ...context, importAttributes });
    }
    if (url.startsWith('file:') && url.includes('/src/') && /\.tsx?$/.test(url)) {
      const fileName = fileURLToPath(url);
      const { outputText } = ts.transpileModule(fs.readFileSync(fileName, 'utf8'), {
        fileName,
        compilerOptions: {
          target: ts.ScriptTarget.ES2022,
          module: ts.ModuleKind.ESNext,
          jsx: ts.JsxEmit.ReactJSX,
        },
      });
      return {
        format: 'module',
        source: outputText.replaceAll('import.meta.env', '({ DEV: false, PROD: true })'),
        shortCircuit: true,
      };
    }
    return nextLoad(url, context);
  },
});
