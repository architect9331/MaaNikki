import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import ts from 'typescript';

const SRC_DIR = path.resolve(import.meta.dirname, '..', 'src');

function walkSourceFiles(dir: string, acc: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      walkSourceFiles(fullPath, acc);
    } else if (/\.(ts|tsx)$/.test(entry.name) && !entry.name.endsWith('.d.ts')) {
      acc.push(fullPath);
    }
  }
  return acc;
}

function toRel(filePath: string): string {
  return path.relative(SRC_DIR, filePath).replace(/\\/g, '/');
}

function resolveImportTarget(fromFile: string, specifier: string): string | null {
  let base: string;
  if (specifier.startsWith('@/')) {
    base = path.resolve(SRC_DIR, specifier.slice(2));
  } else if (specifier.startsWith('.')) {
    base = path.resolve(path.dirname(fromFile), specifier);
  } else {
    return null;
  }

  const candidates = [
    base,
    `${base}.ts`,
    `${base}.tsx`,
    base.replace(/\.js$/, '.ts'),
    base.replace(/\.js$/, '.tsx'),
    path.join(base, 'index.ts'),
    path.join(base, 'index.tsx'),
  ];

  for (const candidate of candidates) {
    if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
      return candidate;
    }
  }
  return null;
}

export function buildImportGraphs(srcDir = SRC_DIR): {
  runtimeGraph: Map<string, string[]>;
  allGraph: Map<string, string[]>;
} {
  const files = walkSourceFiles(srcDir);
  const runtimeGraph = new Map<string, string[]>();
  const allGraph = new Map<string, string[]>();

  for (const file of files) {
    const text = fs.readFileSync(file, 'utf8');
    const sourceFile = ts.createSourceFile(
      file,
      text,
      ts.ScriptTarget.Latest,
      true,
      file.endsWith('.tsx') ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
    );
    const runtimeEdges = new Set<string>();
    const allEdges = new Set<string>();

    const visit = (node: ts.Node) => {
      if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) {
        const target = resolveImportTarget(file, node.moduleSpecifier.text);
        if (target) {
          const targetRel = toRel(target);
          allEdges.add(targetRel);

          const clause = node.importClause;
          let isTypeOnly = false;
          if (clause) {
            if (clause.isTypeOnly) {
              isTypeOnly = true;
            } else if (
              !clause.name &&
              clause.namedBindings &&
              ts.isNamedImports(clause.namedBindings) &&
              clause.namedBindings.elements.length > 0 &&
              clause.namedBindings.elements.every((el) => el.isTypeOnly)
            ) {
              isTypeOnly = true;
            }
          }
          if (!isTypeOnly) {
            runtimeEdges.add(targetRel);
          }
        }
      } else if (
        ts.isExportDeclaration(node) &&
        node.moduleSpecifier &&
        ts.isStringLiteral(node.moduleSpecifier)
      ) {
        const target = resolveImportTarget(file, node.moduleSpecifier.text);
        if (target) {
          const targetRel = toRel(target);
          allEdges.add(targetRel);

          let isTypeOnly = Boolean(node.isTypeOnly);
          if (
            !isTypeOnly &&
            node.exportClause &&
            ts.isNamedExports(node.exportClause) &&
            node.exportClause.elements.length > 0 &&
            node.exportClause.elements.every((el) => el.isTypeOnly)
          ) {
            isTypeOnly = true;
          }
          if (!isTypeOnly) {
            runtimeEdges.add(targetRel);
          }
        }
      } else if (
        ts.isCallExpression(node) &&
        node.expression.kind === ts.SyntaxKind.ImportKeyword &&
        node.arguments.length === 1 &&
        ts.isStringLiteral(node.arguments[0])
      ) {
        const target = resolveImportTarget(file, node.arguments[0].text);
        if (target) {
          const targetRel = toRel(target);
          allEdges.add(targetRel);
          runtimeEdges.add(targetRel);
        }
      }

      ts.forEachChild(node, visit);
    };

    visit(sourceFile);
    runtimeGraph.set(toRel(file), [...runtimeEdges]);
    allGraph.set(toRel(file), [...allEdges]);
  }

  return { runtimeGraph, allGraph };
}

export function findStronglyConnectedComponents(graph: Map<string, string[]>): string[][] {
  let index = 0;
  const stack: string[] = [];
  const onStack = new Set<string>();
  const indices = new Map<string, number>();
  const lowlink = new Map<string, number>();
  const cycles: string[][] = [];

  function strongConnect(v: string) {
    indices.set(v, index);
    lowlink.set(v, index);
    index += 1;
    stack.push(v);
    onStack.add(v);

    for (const w of graph.get(v) ?? []) {
      if (!indices.has(w)) {
        strongConnect(w);
        lowlink.set(v, Math.min(lowlink.get(v)!, lowlink.get(w)!));
      } else if (onStack.has(w)) {
        lowlink.set(v, Math.min(lowlink.get(v)!, indices.get(w)!));
      }
    }

    if (lowlink.get(v) === indices.get(v)) {
      const component: string[] = [];
      let w: string;
      do {
        w = stack.pop()!;
        onStack.delete(w);
        component.push(w);
      } while (w !== v);

      const hasSelfLoop = (graph.get(v) ?? []).includes(v);
      if (component.length > 1 || hasSelfLoop) {
        cycles.push(component.sort());
      }
    }
  }

  for (const node of graph.keys()) {
    if (!indices.has(node)) {
      strongConnect(node);
    }
  }

  return cycles;
}

test('client/src 不存在任何运行期循环依赖 (Tarjan SCC)', () => {
  const { runtimeGraph } = buildImportGraphs();
  const sccs = findStronglyConnectedComponents(runtimeGraph);
  const details = sccs.map((scc) => {
    const memberSet = new Set(scc);
    const edges: string[] = [];
    for (const v of scc) {
      for (const w of runtimeGraph.get(v) ?? []) {
        if (memberSet.has(w)) {
          edges.push(`${v} -> ${w}`);
        }
      }
    }
    return { scc, edges };
  });

  assert.deepEqual(
    sccs,
    [],
    `发现 ${sccs.length} 个运行期循环依赖:\n${JSON.stringify(details, null, 2)}`,
  );
});

test('client/src 不存在任何类型或静态混合循环依赖 (全图 Tarjan SCC)', () => {
  const { allGraph } = buildImportGraphs();
  const sccs = findStronglyConnectedComponents(allGraph);
  const details = sccs.map((scc) => {
    const memberSet = new Set(scc);
    const edges: string[] = [];
    for (const v of scc) {
      for (const w of allGraph.get(v) ?? []) {
        if (memberSet.has(w)) {
          edges.push(`${v} -> ${w}`);
        }
      }
    }
    return { scc, edges };
  });

  assert.deepEqual(
    sccs,
    [],
    `发现 ${sccs.length} 个类型/静态循环依赖:\n${JSON.stringify(details, null, 2)}`,
  );
});

test('utils/version.ts 零反向依赖 (不依赖 services/stores/components/hooks)', () => {
  const { allGraph } = buildImportGraphs();
  const deps = allGraph.get('utils/version.ts') ?? [];
  assert.deepEqual(deps, [], `utils/version.ts 不应依赖项目内部模块，实际依赖: ${deps.join(', ')}`);
});

test('App.tsx 已彻底清除所有隐藏 <Toolbar /> hack', () => {
  const appPath = path.join(SRC_DIR, 'App.tsx');
  const content = fs.readFileSync(appPath, 'utf8');
  assert.equal(
    /className=["']hidden["'][^>]*>[\s\S]{0,80}<Toolbar\b/.test(content),
    false,
    'App.tsx 中仍残留隐藏 <Toolbar /> 挂载',
  );
  assert.equal(
    content.includes('useTaskRunnerRoot'),
    true,
    'App.tsx 应在应用根部挂载 useTaskRunnerRoot()',
  );
});

test('全项目不存在无 selector 的 useAppStore() 订阅调用', () => {
  const files = walkSourceFiles(SRC_DIR);
  const offenders: string[] = [];
  for (const file of files) {
    const content = fs.readFileSync(file, 'utf8');
    if (/\buseAppStore\(\s*\)/.test(content)) {
      offenders.push(toRel(file));
    }
  }
  assert.deepEqual(
    offenders,
    [],
    `以下文件仍存在无 selector 的 useAppStore() 调用:\n${offenders.join('\n')}`,
  );
});

test('5 处 MAA 会话启动均已收敛复用 services/maaSession.ts', () => {
  const { runtimeGraph } = buildImportGraphs();
  const consumers = [
    'services/taskRunnerService.ts',
    'services/wardrobeService.ts',
    'services/fishingService.ts',
    'services/explorationService.ts',
    'services/routeStudioService.ts',
  ];
  for (const consumer of consumers) {
    const deps = runtimeGraph.get(consumer) ?? [];
    assert.equal(
      deps.includes('services/maaSession.ts'),
      true,
      `${consumer} 未复用 services/maaSession.ts`,
    );
  }
});

test('三大领域 Store 保持严格单向 DAG (logStore <- runtimeStore <- configStore <- appStore)', () => {
  const { runtimeGraph } = buildImportGraphs();
  const logDeps = runtimeGraph.get('stores/logStore.ts') ?? [];
  const runtimeDeps = runtimeGraph.get('stores/runtimeStore.ts') ?? [];
  const configDeps = runtimeGraph.get('stores/configStore.ts') ?? [];

  assert.equal(logDeps.includes('stores/configStore.ts'), false);
  assert.equal(logDeps.includes('stores/runtimeStore.ts'), false);
  assert.equal(logDeps.includes('stores/appStore.ts'), false);

  assert.equal(runtimeDeps.includes('stores/configStore.ts'), false);
  assert.equal(runtimeDeps.includes('stores/appStore.ts'), false);
  assert.equal(runtimeDeps.includes('services/maaService.ts'), false);

  assert.equal(configDeps.includes('stores/appStore.ts'), false);
  assert.equal(configDeps.includes('services/maaService.ts'), false);
  assert.equal(configDeps.includes('services/updateService.ts'), false);
});
