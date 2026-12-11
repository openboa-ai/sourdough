import { existsSync, readdirSync, readFileSync } from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";
import { describe, expect, it } from "vitest";

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url));
const CLIENT_DIR = path.resolve(THIS_DIR, "..", "..");
const SRC_DIR = path.join(CLIENT_DIR, "src");
const RETIRED_RATCHET_PATH = path.join(CLIENT_DIR, ".quality", "frontend_ratchet.json");
const RETIRED_BIOME_STRICT_PATH = path.join(CLIENT_DIR, ".quality", "biome-strict.json");
const STANDARDS_DOC = "docs/reference/verification.md";

const API_FORBIDDEN_LAYERS = new Set([
  "router",
  "state",
  "workspaces",
  "components",
  "app",
  "App",
  "main",
  "pages",
  "connectors",
  "ui",
  "styles",
]);

const ROUTER_FORBIDDEN_LAYERS = new Set([
  "state",
  "workspaces",
  "components",
  "app",
  "App",
  "main",
  "pages",
  "connectors",
  "ui",
  "styles",
]);

const STATE_FORBIDDEN_LAYERS = new Set([
  "workspaces",
  "components",
  "app",
  "App",
  "main",
  "pages",
  "connectors",
  "ui",
  "styles",
]);

const COMPONENTS_FORBIDDEN_LAYERS = new Set(["workspaces", "app", "App", "main", "pages"]);

const GENERATED_SRC_FILES = new Set([
  "src/api/schema.d.ts",
  "src/api/openapi.json",
  "src/__tests__/node-builtins.d.ts",
]);

const GLOBAL_HOST_IDENTIFIERS = new Set(["window", "globalThis", "self"]);
const AD_HOC_HISTORY_METHODS = new Set(["pushState", "replaceState"]);
const AD_HOC_ROUTING_EVENTS = new Set(["popstate", "hashchange"]);
const AD_HOC_ROUTING_HANDLERS = new Set(["onpopstate", "onhashchange"]);

function formatDiag(location: string, problem: string, fix: string): string {
  return `${location}: ${problem} HOW TO FIX: ${fix} See ${STANDARDS_DOC}.`;
}

function toPosix(filePath: string): string {
  return filePath.replaceAll("\\", "/");
}

function isTestSrcPath(rel: string): boolean {
  return rel.startsWith("src/__tests__/") || /\.(?:test|spec)\.(?:ts|tsx)$/.test(rel);
}

function parseTsSource(relFile: string, content: string): ts.SourceFile {
  const kind = relFile.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
  return ts.createSourceFile(relFile, content, ts.ScriptTarget.Latest, true, kind);
}

function lineOfNode(sf: ts.SourceFile, node: ts.Node): number {
  return sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1;
}

function walkSrcTsFiles(options: { includeTests: boolean }): string[] {
  const out: string[] = [];
  const visit = (dir: string) => {
    for (const ent of readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, ent.name);
      if (ent.isDirectory()) {
        if (!options.includeTests && ent.name === "__tests__") continue;
        visit(full);
        continue;
      }
      if (!ent.name.endsWith(".ts") && !ent.name.endsWith(".tsx")) continue;
      const rel = toPosix(path.relative(CLIENT_DIR, full));
      if (GENERATED_SRC_FILES.has(rel)) continue;
      if (!options.includeTests && isTestSrcPath(rel)) continue;
      out.push(rel);
    }
  };
  visit(SRC_DIR);
  return out.sort();
}

interface RelativeImportRef {
  specifier: string;
  line: number;
}

function collectRelativeSpecifiers(sf: ts.SourceFile): RelativeImportRef[] {
  const specifiers: RelativeImportRef[] = [];
  const pushIfRelative = (lit: ts.StringLiteralLike) => {
    if (lit.text.startsWith(".")) {
      specifiers.push({ specifier: lit.text, line: lineOfNode(sf, lit) });
    }
  };

  const visit = (node: ts.Node) => {
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) {
      pushIfRelative(node.moduleSpecifier);
    } else if (
      ts.isExportDeclaration(node) &&
      node.moduleSpecifier &&
      ts.isStringLiteral(node.moduleSpecifier)
    ) {
      pushIfRelative(node.moduleSpecifier);
    } else if (
      ts.isCallExpression(node) &&
      node.expression.kind === ts.SyntaxKind.ImportKeyword &&
      node.arguments.length > 0
    ) {
      const firstArg = node.arguments[0];
      if (
        firstArg &&
        (ts.isStringLiteral(firstArg) || ts.isNoSubstitutionTemplateLiteral(firstArg))
      ) {
        pushIfRelative(firstArg);
      }
    } else if (
      ts.isImportTypeNode(node) &&
      ts.isLiteralTypeNode(node.argument) &&
      ts.isStringLiteral(node.argument.literal)
    ) {
      pushIfRelative(node.argument.literal);
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return specifiers;
}

function stripModuleSuffix(relFromSrc: string): string {
  const withoutExt = relFromSrc.replace(/\.(?:tsx|ts|jsx|js|mjs|cjs)$/, "");
  return withoutExt.replace(/\/index$/, "");
}

function resolveSrcRelativeTarget(sourceRelFromSrc: string, specifier: string): string | null {
  const sourceAbs = path.resolve(SRC_DIR, sourceRelFromSrc);
  const targetAbs = path.resolve(path.dirname(sourceAbs), specifier);
  const rel = toPosix(path.relative(SRC_DIR, targetAbs));
  if (rel.startsWith("../") || rel === "..") return null;
  return stripModuleSuffix(rel);
}

function checkImportBoundary(
  sourceRelFromSrc: string,
  targetRelFromSrc: string,
  line = 1,
): string | null {
  const srcParts = sourceRelFromSrc.split("/");
  const tgtParts = targetRelFromSrc.split("/");
  const srcLayer = srcParts[0] ?? "";
  const tgtLayer = tgtParts[0] ?? "";
  const loc = `src/${sourceRelFromSrc}:${line}`;

  if (srcLayer === "api" && API_FORBIDDEN_LAYERS.has(tgtLayer)) {
    return formatDiag(
      loc,
      `imports forbidden layer '${targetRelFromSrc}'.`,
      "Keep src/api/* transport-only with zero imports from router/, state/, components/, workspaces/, or app/.",
    );
  }
  if (srcLayer === "router" && ROUTER_FORBIDDEN_LAYERS.has(tgtLayer)) {
    return formatDiag(
      loc,
      `imports forbidden layer '${targetRelFromSrc}'.`,
      "Keep src/router/* pure typed route and search definitions with imports limited to src/api/*.",
    );
  }
  if (srcLayer === "state" && STATE_FORBIDDEN_LAYERS.has(tgtLayer)) {
    return formatDiag(
      loc,
      `imports forbidden layer '${targetRelFromSrc}'.`,
      "Keep src/state/* independent of components/ and workspaces/.",
    );
  }
  if (srcLayer === "components" && COMPONENTS_FORBIDDEN_LAYERS.has(tgtLayer)) {
    return formatDiag(
      loc,
      `imports forbidden layer '${targetRelFromSrc}'.`,
      "Keep shared src/components/* free of workspace-specific imports; pass callbacks or shared types via props/state.",
    );
  }
  if (srcLayer === "workspaces" && tgtLayer === "workspaces") {
    if (srcParts.length >= 3) {
      const srcDomain = srcParts[1];
      if (tgtParts.length >= 3 && tgtParts[1] !== srcDomain) {
        return formatDiag(
          loc,
          `cross-imports distinct workspace domain '${targetRelFromSrc}'.`,
          "Do not deep-import across src/workspaces/<domain>/ folders; promote shared logic to src/state/, src/ui/, or src/components/.",
        );
      }
      if (tgtParts.length === 2 && tgtParts[1] !== srcDomain) {
        return formatDiag(
          loc,
          `imports external workspace module '${targetRelFromSrc}'.`,
          "Workspace sub-modules must not depend on other workspace domains or top-level workspace shells.",
        );
      }
    } else if (srcParts.length === 2 && tgtParts.length === 2) {
      const srcModule = stripModuleSuffix(sourceRelFromSrc);
      if (targetRelFromSrc !== srcModule) {
        return formatDiag(
          loc,
          `top-level workspace shell imports sibling workspace '${targetRelFromSrc}'.`,
          "Keep top-level workspace shells independent; promote shared logic to src/state/, src/ui/, or src/components/.",
        );
      }
    }
  }
  return null;
}

function checkSourceImportBoundaries(relFile: string, content: string): string[] {
  const sourceRelFromSrc = relFile.startsWith("src/") ? relFile.slice("src/".length) : relFile;
  const srcParts = sourceRelFromSrc.split("/");
  const isTopLevelWorkspaceShell = srcParts[0] === "workspaces" && srcParts.length === 2;
  const importedWorkspaceDomains = new Map<string, number>();

  const sf = parseTsSource(relFile, content);
  const violations: string[] = [];

  for (const { specifier, line } of collectRelativeSpecifiers(sf)) {
    const targetRelFromSrc = resolveSrcRelativeTarget(sourceRelFromSrc, specifier);
    if (!targetRelFromSrc) continue;
    const violation = checkImportBoundary(sourceRelFromSrc, targetRelFromSrc, line);
    if (violation) {
      violations.push(violation);
      continue;
    }
    if (isTopLevelWorkspaceShell) {
      const tgtParts = targetRelFromSrc.split("/");
      const domain = tgtParts[1];
      if (tgtParts[0] === "workspaces" && tgtParts.length >= 3 && domain) {
        if (!importedWorkspaceDomains.has(domain)) {
          importedWorkspaceDomains.set(domain, line);
        }
      }
    }
  }

  if (isTopLevelWorkspaceShell && importedWorkspaceDomains.size > 1) {
    const domains = [...importedWorkspaceDomains.keys()].sort();
    const firstLine = Math.min(...importedWorkspaceDomains.values());
    violations.push(
      formatDiag(
        `src/${sourceRelFromSrc}:${firstLine}`,
        `top-level workspace shell imports multiple workspace domains (${domains.join(", ")}).`,
        "Bind each top-level workspace shell to a single src/workspaces/<domain>/ folder; promote shared modules to src/state/, src/ui/, or src/components/.",
      ),
    );
  }
  return violations;
}

function findDisallowedSyntax(relFile: string, content: string): string[] {
  const sf = parseTsSource(relFile, content);
  const violations: string[] = [];

  const visit = (node: ts.Node) => {
    if (ts.isExportAssignment(node) && !node.isExportEquals) {
      violations.push(
        formatDiag(
          `${relFile}:${lineOfNode(sf, node)}`,
          "disallowed 'export default'.",
          "Use a named export instead.",
        ),
      );
    } else if (ts.canHaveModifiers(node)) {
      const mods = ts.getModifiers(node) ?? [];
      const hasExport = mods.some((m) => m.kind === ts.SyntaxKind.ExportKeyword);
      const hasDefault = mods.some((m) => m.kind === ts.SyntaxKind.DefaultKeyword);
      if (hasExport && hasDefault) {
        violations.push(
          formatDiag(
            `${relFile}:${lineOfNode(sf, node)}`,
            "disallowed 'export default' declaration.",
            "Use a named export instead.",
          ),
        );
      }
    }
    if (ts.isExportDeclaration(node) && node.exportClause && ts.isNamedExports(node.exportClause)) {
      for (const el of node.exportClause.elements) {
        if (el.name.text === "default") {
          violations.push(
            formatDiag(
              `${relFile}:${lineOfNode(sf, el)}`,
              "disallowed default re-export 'export { ... as default }'.",
              "Use named exports only.",
            ),
          );
        }
      }
    }
    if (ts.isEnumDeclaration(node)) {
      violations.push(
        formatDiag(
          `${relFile}:${lineOfNode(sf, node)}`,
          `disallowed TypeScript 'enum ${node.name.text}'.`,
          "Replace with 'as const' object + string literal union type.",
        ),
      );
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return violations;
}

function isGlobalHostExpr(expr: ts.Expression): boolean {
  return ts.isIdentifier(expr) && GLOBAL_HOST_IDENTIFIERS.has(expr.text);
}

function isNamedGlobalProperty(expr: ts.Expression, propName: string): boolean {
  if (ts.isIdentifier(expr) && expr.text === propName) return true;
  return (
    ts.isPropertyAccessExpression(expr) &&
    expr.name.text === propName &&
    isGlobalHostExpr(expr.expression)
  );
}

function findForbiddenDirectFetch(relFile: string, content: string): string[] {
  if (relFile.startsWith("src/api/")) return [];
  const sf = parseTsSource(relFile, content);
  const violations: string[] = [];

  const visit = (node: ts.Node) => {
    if (ts.isCallExpression(node)) {
      const callee = node.expression;
      const isDirectFetch =
        (ts.isIdentifier(callee) && callee.text === "fetch") ||
        (ts.isPropertyAccessExpression(callee) &&
          callee.name.text === "fetch" &&
          isGlobalHostExpr(callee.expression));
      if (isDirectFetch) {
        violations.push(
          formatDiag(
            `${relFile}:${lineOfNode(sf, node)}`,
            "disallowed direct 'fetch()' call outside src/api/.",
            "Route all HTTP access through generated openapi-fetch methods in src/api/client.ts and domain TanStack Query hooks in src/state/queries/.",
          ),
        );
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return violations;
}

function findAdHocHistoryRouting(relFile: string, content: string): string[] {
  if (relFile.startsWith("src/router/")) return [];
  const sf = parseTsSource(relFile, content);
  const violations: string[] = [];

  const pushViolation = (node: ts.Node, detail: string) => {
    violations.push(
      formatDiag(
        `${relFile}:${lineOfNode(sf, node)}`,
        `disallowed ad-hoc browser routing (${detail}) outside src/router/.`,
        "Use typed routes and helpers from src/router/ and useUiState()/useSourdoughRouter() instead of mutating history, reading location.hash, or binding popstate/hashchange directly.",
      ),
    );
  };

  const visit = (node: ts.Node) => {
    if (ts.isCallExpression(node)) {
      const callee = node.expression;
      if (
        ts.isPropertyAccessExpression(callee) &&
        AD_HOC_HISTORY_METHODS.has(callee.name.text) &&
        isNamedGlobalProperty(callee.expression, "history")
      ) {
        pushViolation(node, `history.${callee.name.text}()`);
      } else if (
        ((ts.isIdentifier(callee) && callee.text === "addEventListener") ||
          (ts.isPropertyAccessExpression(callee) &&
            callee.name.text === "addEventListener" &&
            isGlobalHostExpr(callee.expression))) &&
        node.arguments.length > 0
      ) {
        const firstArg = node.arguments[0];
        if (
          firstArg &&
          (ts.isStringLiteral(firstArg) || ts.isNoSubstitutionTemplateLiteral(firstArg)) &&
          AD_HOC_ROUTING_EVENTS.has(firstArg.text)
        ) {
          pushViolation(node, `addEventListener("${firstArg.text}")`);
        }
      }
    } else if (ts.isPropertyAccessExpression(node)) {
      if (node.name.text === "hash" && isNamedGlobalProperty(node.expression, "location")) {
        pushViolation(node, "location.hash");
      } else if (AD_HOC_ROUTING_HANDLERS.has(node.name.text) && isGlobalHostExpr(node.expression)) {
        pushViolation(node, node.name.text);
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return violations;
}

function unwrapStyleExpression(expr: ts.Expression): ts.Expression {
  let current = expr;
  while (
    ts.isParenthesizedExpression(current) ||
    ts.isAsExpression(current) ||
    ts.isSatisfiesExpression(current) ||
    ts.isTypeAssertionExpression(current)
  ) {
    current = current.expression;
  }
  return current;
}

function isConstTypeNode(typeNode: ts.TypeNode): boolean {
  return (
    ts.isTypeReferenceNode(typeNode) &&
    ts.isIdentifier(typeNode.typeName) &&
    typeNode.typeName.text === "const"
  );
}

function isRecordStringUnknown(node: ts.TypeReferenceNode): boolean {
  const firstArg = node.typeArguments?.[0];
  const secondArg = node.typeArguments?.[1];
  return (
    ts.isIdentifier(node.typeName) &&
    node.typeName.text === "Record" &&
    node.typeArguments?.length === 2 &&
    firstArg?.kind === ts.SyntaxKind.StringKeyword &&
    secondArg?.kind === ts.SyntaxKind.UnknownKeyword
  );
}

function isUseEffectCall(node: ts.CallExpression): boolean {
  if (ts.isIdentifier(node.expression) && node.expression.text === "useEffect") {
    return true;
  }
  return (
    ts.isPropertyAccessExpression(node.expression) && node.expression.name.text === "useEffect"
  );
}

function isCustomCssPropertyName(name: ts.PropertyName): boolean {
  return (
    (ts.isStringLiteral(name) || ts.isNoSubstitutionTemplateLiteral(name)) &&
    name.text.startsWith("--")
  );
}

function hasDisallowedInlineStyleObject(node: ts.JsxAttribute): boolean {
  if (!ts.isIdentifier(node.name) || node.name.text !== "style") return false;
  if (!node.initializer || !ts.isJsxExpression(node.initializer) || !node.initializer.expression) {
    return false;
  }
  const unwrapped = unwrapStyleExpression(node.initializer.expression);
  if (!ts.isObjectLiteralExpression(unwrapped)) return false;
  if (unwrapped.properties.length === 0) return true;
  return unwrapped.properties.some(
    (prop) => !ts.isPropertyAssignment(prop) || !isCustomCssPropertyName(prop.name),
  );
}

function isEffectBridgeAllowedFile(relFile: string): boolean {
  return relFile.startsWith("src/state/") || relFile === "src/App.tsx";
}

function findStructuralDebtViolations(relFile: string, content: string): string[] {
  const sf = parseTsSource(relFile, content);
  const violations: string[] = [];
  const allowEffect = isEffectBridgeAllowedFile(relFile);

  const visit = (node: ts.Node) => {
    if (
      (ts.isAsExpression(node) || ts.isTypeAssertionExpression(node)) &&
      !isConstTypeNode(node.type)
    ) {
      violations.push(
        formatDiag(
          `${relFile}:${lineOfNode(sf, node)}`,
          "disallowed type assertion ('as Type' / '<Type>expr').",
          "Use control-flow narrowing, type guards, discriminated unions, or OpenAPI schema types instead of type assertions.",
        ),
      );
    } else if (ts.isTypeReferenceNode(node) && isRecordStringUnknown(node)) {
      violations.push(
        formatDiag(
          `${relFile}:${lineOfNode(sf, node)}`,
          "disallowed untyped 'Record<string, unknown>'.",
          "Use an explicit domain interface, generated OpenAPI schema type, or JsonObject from src/api/types.ts.",
        ),
      );
    } else if (ts.isJsxAttribute(node) && hasDisallowedInlineStyleObject(node)) {
      violations.push(
        formatDiag(
          `${relFile}:${lineOfNode(sf, node)}`,
          "disallowed inline JSX 'style={{ ... }}' object.",
          "Move layout and visual rules into @openboa/yogurt primitives, src/styles/layout.css, or a co-located *.module.css (only dynamic '--*' CSS custom properties are permitted in style).",
        ),
      );
    } else if (!allowEffect && ts.isCallExpression(node) && isUseEffectCall(node)) {
      violations.push(
        formatDiag(
          `${relFile}:${lineOfNode(sf, node)}`,
          "disallowed 'useEffect()' in presentation/view module.",
          "Use TanStack Query useQuery/useQueries for async data, pure render-time derivation for prop/filter state, or src/state/browserSync.ts hooks (useClockTick/useWindowEvent) for browser subscriptions.",
        ),
      );
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return violations;
}

describe("Frontend architecture guards (live src/)", () => {
  it("enforces unidirectional import boundaries and zero cross-workspace deep imports", () => {
    const violations: string[] = [];
    for (const relFile of walkSrcTsFiles({ includeTests: false })) {
      const content = readFileSync(path.join(CLIENT_DIR, relFile), "utf8");
      violations.push(...checkSourceImportBoundaries(relFile, content));
    }
    expect(violations).toEqual([]);
  });

  it("enforces zero export default and zero TypeScript enum across src/", () => {
    const violations: string[] = [];
    for (const relFile of walkSrcTsFiles({ includeTests: true })) {
      const content = readFileSync(path.join(CLIENT_DIR, relFile), "utf8");
      violations.push(...findDisallowedSyntax(relFile, content));
    }
    expect(violations).toEqual([]);
  });

  it("enforces zero direct fetch() calls outside src/api/", () => {
    const violations: string[] = [];
    for (const relFile of walkSrcTsFiles({ includeTests: false })) {
      const content = readFileSync(path.join(CLIENT_DIR, relFile), "utf8");
      violations.push(...findForbiddenDirectFetch(relFile, content));
    }
    expect(violations).toEqual([]);
  });

  it("enforces zero ad-hoc history/hash routing outside src/router/", () => {
    const violations: string[] = [];
    for (const relFile of walkSrcTsFiles({ includeTests: false })) {
      const content = readFileSync(path.join(CLIENT_DIR, relFile), "utf8");
      violations.push(...findAdHocHistoryRouting(relFile, content));
    }
    expect(violations).toEqual([]);
  });

  it("enforces zero type assertions, zero Record<string, unknown>, zero inline styles, and zero view-level useEffect across src/", () => {
    const violations: string[] = [];
    for (const relFile of walkSrcTsFiles({ includeTests: false })) {
      const content = readFileSync(path.join(CLIENT_DIR, relFile), "utf8");
      violations.push(...findStructuralDebtViolations(relFile, content));
    }
    expect(violations).toEqual([]);
  });

  it("keeps temporary frontend ratchet and split strict Biome config permanently retired", () => {
    expect(existsSync(RETIRED_RATCHET_PATH)).toBe(false);
    expect(existsSync(RETIRED_BIOME_STRICT_PATH)).toBe(false);
  });
});

describe("Frontend architecture guard unit proofs", () => {
  it("rejects forbidden unidirectional, sibling-shell, and cross-workspace imports with line numbers while permitting valid layers", () => {
    expect(checkImportBoundary("api/client.ts", "state/companyStore", 4)).toContain(
      "src/api/client.ts:4:",
    );
    expect(checkImportBoundary("api/client.ts", "router/router")).toContain("HOW TO FIX:");
    expect(checkImportBoundary("router/routes.ts", "state/uiStateStore")).toContain("HOW TO FIX:");
    expect(checkImportBoundary("router/router.tsx", "components/AppShell")).toContain(
      "HOW TO FIX:",
    );
    expect(checkImportBoundary("router/router.tsx", "workspaces/CompanyWorkspace")).toContain(
      "HOW TO FIX:",
    );
    expect(checkImportBoundary("api/client.ts", "workspaces/CompanyWorkspace")).toContain(
      "HOW TO FIX:",
    );
    expect(checkImportBoundary("api/client.ts", "components/AppShell")).toContain("HOW TO FIX:");
    expect(checkImportBoundary("api/client.ts", "App")).toContain("HOW TO FIX:");
    expect(checkImportBoundary("api/client.ts", "styles/app.css")).toContain("HOW TO FIX:");
    expect(checkImportBoundary("state/companyStore.tsx", "components/AppShell")).toContain(
      "HOW TO FIX:",
    );
    expect(checkImportBoundary("state/companyStore.tsx", "workspaces/WorkWorkspace")).toContain(
      "HOW TO FIX:",
    );
    expect(checkImportBoundary("components/AppShell.tsx", "workspaces/CompanyWorkspace")).toContain(
      "HOW TO FIX:",
    );
    expect(
      checkImportBoundary(
        "workspaces/company/LivingFleetWorkspace.tsx",
        "workspaces/work/WorkListView",
      ),
    ).toContain("HOW TO FIX:");
    expect(
      checkImportBoundary("workspaces/company/LivingFleetWorkspace.tsx", "workspaces/work"),
    ).toContain("HOW TO FIX:");

    const crossShellErrors = checkSourceImportBoundaries(
      "src/workspaces/CompanyWorkspace.tsx",
      [
        'import { LivingFleetWorkspace } from "./company/LivingFleetWorkspace";',
        'import { WorkListView } from "./work/WorkListView";',
        'import { FinanceWorkspace } from "./FinanceWorkspace";',
        "export const x = [LivingFleetWorkspace, WorkListView, FinanceWorkspace];",
      ].join("\n"),
    );
    expect(crossShellErrors.some((e) => e.includes("sibling workspace"))).toBe(true);
    expect(
      crossShellErrors.some((e) => e.includes("multiple workspace domains (company, work)")),
    ).toBe(true);
    expect(
      crossShellErrors.every((e) => e.includes("HOW TO FIX:") && e.includes(STANDARDS_DOC)),
    ).toBe(true);

    const dynamicErrors = checkSourceImportBoundaries(
      "src/api/client.ts",
      "export const load = () => import(`../state/companyStore`);",
    );
    expect(dynamicErrors).toHaveLength(1);
    expect(dynamicErrors[0]).toContain("src/api/client.ts:1:");

    expect(checkImportBoundary("api/client.ts", "api/types")).toBeNull();
    expect(checkImportBoundary("router/routes.ts", "api/types")).toBeNull();
    expect(checkImportBoundary("state/uiStateStore.tsx", "router/router")).toBeNull();
    expect(checkImportBoundary("state/companyStore.tsx", "api/client")).toBeNull();
    expect(checkImportBoundary("components/AppShell.tsx", "state/companyStore")).toBeNull();
    expect(
      checkImportBoundary(
        "workspaces/company/LivingFleetWorkspace.tsx",
        "workspaces/company/SemiDetailDock",
      ),
    ).toBeNull();
    expect(
      checkImportBoundary("workspaces/company/LivingFleetWorkspace.tsx", "workspaces/company"),
    ).toBeNull();
    expect(
      checkImportBoundary(
        "workspaces/CompanyWorkspace.tsx",
        "workspaces/company/LivingFleetWorkspace",
      ),
    ).toBeNull();
  });

  it("blocks export default, enum, type assertions, Record<string, unknown>, inline styles, and view-level useEffect with HOW TO FIX diagnostics", () => {
    const defaultFn = findDisallowedSyntax("src/a.ts", "export default function Foo() {}");
    expect(defaultFn).toHaveLength(1);
    expect(defaultFn[0]).toContain("src/a.ts:1:");
    expect(defaultFn[0]).toContain("HOW TO FIX:");
    expect(defaultFn[0]).toContain(STANDARDS_DOC);

    expect(findDisallowedSyntax("src/a.ts", "const x = 1; export default x;")).toHaveLength(1);
    expect(findDisallowedSyntax("src/a.ts", "const x = 1; export { x as default };")).toHaveLength(
      1,
    );
    expect(findDisallowedSyntax("src/a.ts", "export enum Mode { A = 'a' }")).toHaveLength(1);
    expect(findDisallowedSyntax("src/a.ts", "const enum Flags { X = 1 }")).toHaveLength(1);
    expect(
      findDisallowedSyntax(
        "src/a.ts",
        '// export default enum Fake\nexport const MODES = ["a", "b"] as const;',
      ),
    ).toEqual([]);

    const sampleView = `
      // Comment mentioning as Foo, Record<string, unknown>, useEffect(, style={{ color: "red" }}
      const LITERAL = ["a", "b"] as const;
      type MapLike = Record<string, unknown>;
      export function Demo(raw: unknown) {
        const val = raw as string;
        useEffect(() => {}, []);
        return <div style={{ display: "flex" }}>{val}{LITERAL[0]}</div>;
      }
    `;
    const viewViolations = findStructuralDebtViolations(
      "src/workspaces/DemoWorkspace.tsx",
      sampleView,
    );
    expect(viewViolations).toHaveLength(4);
    expect(
      viewViolations.every((e) => e.includes("HOW TO FIX:") && e.includes(STANDARDS_DOC)),
    ).toBe(true);

    // State-layer bridge may use useEffect, and CSS custom properties are permitted in style.
    const allowedState = `
      export function useBridge() {
        useEffect(() => {}, []);
      }
    `;
    expect(findStructuralDebtViolations("src/state/bridge.ts", allowedState)).toEqual([]);

    const allowedCssVarStyle = `
      export function Node({ x }: { x: string }) {
        return <div style={{ "--sd-node-x": x }} />;
      }
    `;
    expect(
      findStructuralDebtViolations("src/workspaces/company/Node.tsx", allowedCssVarStyle),
    ).toEqual([]);
  });

  it("blocks direct fetch() outside src/api/ and ad-hoc history/hash routing outside src/router/ with HOW TO FIX diagnostics", () => {
    const fetchViolations = findForbiddenDirectFetch(
      "src/workspaces/CompanyWorkspace.tsx",
      [
        '// fetch("/ignored-comment")',
        'const label = "window.fetch()";',
        'export async function bad() { await fetch("/v1/status"); await window.fetch("/v1/work"); await globalThis.fetch("/v1/audit"); return label; }',
      ].join("\n"),
    );
    expect(fetchViolations).toHaveLength(3);
    expect(
      fetchViolations.every(
        (e) =>
          e.includes("src/workspaces/CompanyWorkspace.tsx:3:") &&
          e.includes("HOW TO FIX:") &&
          e.includes(STANDARDS_DOC),
      ),
    ).toBe(true);
    expect(
      findForbiddenDirectFetch(
        "src/api/client.ts",
        'export const run = () => fetch("/v1/status");',
      ),
    ).toEqual([]);

    const routingViolations = findAdHocHistoryRouting(
      "src/components/AppShell.tsx",
      [
        '// window.history.replaceState({}, "", "/");',
        'window.history.pushState({}, "", "/missions");',
        'history.replaceState({}, "", "/");',
        "const h = window.location.hash;",
        'window.addEventListener("popstate", () => {});',
        'addEventListener("hashchange", () => {});',
        "window.onpopstate = null;",
        "export { h };",
      ].join("\n"),
    );
    expect(routingViolations).toHaveLength(6);
    expect(
      routingViolations.every((e) => e.includes("HOW TO FIX:") && e.includes(STANDARDS_DOC)),
    ).toBe(true);
    expect(
      findAdHocHistoryRouting(
        "src/router/router.tsx",
        'export const href = () => window.location.hash; window.history.replaceState({}, "", "/");',
      ),
    ).toEqual([]);
  });
});
