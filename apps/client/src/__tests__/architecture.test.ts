import { spawnSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import * as path from "node:path";
import { env, platform } from "node:process";
import { fileURLToPath } from "node:url";
import ts from "typescript";
import { describe, expect, it } from "vitest";

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url));
const CLIENT_DIR = path.resolve(THIS_DIR, "..", "..");
const SRC_DIR = path.join(CLIENT_DIR, "src");
const REPO_ROOT = path.resolve(CLIENT_DIR, "..", "..");
const RATCHET_PATH = path.join(CLIENT_DIR, ".quality", "frontend_ratchet.json");
const RATCHET_REPO_REL = "apps/client/.quality/frontend_ratchet.json";
const BIOME_STRICT_CONFIG = path.join(CLIENT_DIR, ".quality", "biome-strict.json");
const STANDARDS_DOC = "docs/engineering/standards.md";

const TRACKED_METRICS = [
  "as_type_cast",
  "biome_noArrayIndexKey",
  "biome_noExcessiveCognitiveComplexity",
  "biome_noNonNullAssertion",
  "biome_useAriaPropsSupportedByRole",
  "biome_useExhaustiveDependencies",
  "biome_useKeyWithClickEvents",
  "biome_useSemanticElements",
  "inline_style",
  "record_unknown",
  "use_effect",
] as const;

type MetricName = (typeof TRACKED_METRICS)[number];
type FileMetricCounts = Partial<Record<MetricName, number>>;

interface FrontendRatchetFile {
  schema_version: number;
  tracked_metrics: readonly string[];
  total_violations: number;
  metric_totals: Record<string, number>;
  files: Record<string, Record<string, number>>;
}

const TRACKED_METRIC_SET = new Set<string>(TRACKED_METRICS);

const BIOME_CATEGORY_TO_METRIC: Readonly<Record<string, MetricName>> = {
  "lint/a11y/useAriaPropsSupportedByRole": "biome_useAriaPropsSupportedByRole",
  "lint/a11y/useKeyWithClickEvents": "biome_useKeyWithClickEvents",
  "lint/a11y/useSemanticElements": "biome_useSemanticElements",
  "lint/complexity/noExcessiveCognitiveComplexity": "biome_noExcessiveCognitiveComplexity",
  "lint/correctness/useExhaustiveDependencies": "biome_useExhaustiveDependencies",
  "lint/style/noNonNullAssertion": "biome_noNonNullAssertion",
  "lint/suspicious/noArrayIndexKey": "biome_noArrayIndexKey",
};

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

function formatDiag(location: string, problem: string, fix: string): string {
  return `${location}: ${problem} HOW TO FIX: ${fix} See ${STANDARDS_DOC}.`;
}

function toPosix(filePath: string): string {
  return filePath.replaceAll("\\", "/");
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isTestSrcPath(rel: string): boolean {
  return rel.startsWith("src/__tests__/") || /\.(?:test|spec)\.(?:ts|tsx)$/.test(rel);
}

function isRatchetEligibleFile(rel: string): boolean {
  return (
    rel.startsWith("src/") &&
    (rel.endsWith(".ts") || rel.endsWith(".tsx")) &&
    !isTestSrcPath(rel) &&
    !GENERATED_SRC_FILES.has(rel)
  );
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
      node.arguments.length > 0 &&
      (ts.isStringLiteral(node.arguments[0]) ||
        ts.isNoSubstitutionTemplateLiteral(node.arguments[0]))
    ) {
      pushIfRelative(node.arguments[0]);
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
  const srcLayer = srcParts[0];
  const tgtLayer = tgtParts[0];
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
      if (tgtParts[0] === "workspaces" && tgtParts.length >= 3) {
        const domain = tgtParts[1];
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

const GLOBAL_HOST_IDENTIFIERS = new Set(["window", "globalThis", "self"]);
const AD_HOC_HISTORY_METHODS = new Set(["pushState", "replaceState"]);
const AD_HOC_ROUTING_EVENTS = new Set(["popstate", "hashchange"]);
const AD_HOC_ROUTING_HANDLERS = new Set(["onpopstate", "onhashchange"]);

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
  return (
    ts.isIdentifier(node.typeName) &&
    node.typeName.text === "Record" &&
    node.typeArguments?.length === 2 &&
    node.typeArguments[0].kind === ts.SyntaxKind.StringKeyword &&
    node.typeArguments[1].kind === ts.SyntaxKind.UnknownKeyword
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

function isInlineStyleAttribute(node: ts.JsxAttribute): boolean {
  if (!ts.isIdentifier(node.name) || node.name.text !== "style") return false;
  if (!node.initializer || !ts.isJsxExpression(node.initializer)) return false;
  if (!node.initializer.expression) return false;
  return ts.isObjectLiteralExpression(unwrapStyleExpression(node.initializer.expression));
}

function countAstStructuralDebt(relFile: string, content: string): FileMetricCounts {
  const sf = parseTsSource(relFile, content);
  const counts: FileMetricCounts = {};
  const inc = (metric: MetricName) => {
    counts[metric] = (counts[metric] ?? 0) + 1;
  };

  const visit = (node: ts.Node) => {
    if (ts.isAsExpression(node)) {
      if (!isConstTypeNode(node.type)) inc("as_type_cast");
    } else if (ts.isTypeAssertionExpression(node)) {
      if (!isConstTypeNode(node.type)) inc("as_type_cast");
    } else if (ts.isTypeReferenceNode(node) && isRecordStringUnknown(node)) {
      inc("record_unknown");
    } else if (ts.isCallExpression(node) && isUseEffectCall(node)) {
      inc("use_effect");
    } else if (ts.isJsxAttribute(node) && isInlineStyleAttribute(node)) {
      inc("inline_style");
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return counts;
}

function mergeFileCounts(
  target: Record<string, FileMetricCounts>,
  relFile: string,
  additions: FileMetricCounts,
): void {
  for (const metric of TRACKED_METRICS) {
    const delta = additions[metric] ?? 0;
    if (delta <= 0) continue;
    const existing = target[relFile] ?? {};
    existing[metric] = (existing[metric] ?? 0) + delta;
    target[relFile] = existing;
  }
}

interface BiomeDiagnosticJson {
  category?: unknown;
  location?: {
    path?: unknown;
  };
}

interface BiomeLintJsonOutput {
  diagnostics?: BiomeDiagnosticJson[];
  summary?: {
    diagnosticsNotPrinted?: number;
  };
}

function collectBiomeStrictDebt(): Record<string, FileMetricCounts> {
  const biomeExecutable = platform === "win32" ? "biome.cmd" : "biome";
  const biomeBin = path.join(CLIENT_DIR, "node_modules", ".bin", biomeExecutable);
  const res = spawnSync(
    biomeBin,
    [
      "lint",
      `--config-path=${BIOME_STRICT_CONFIG}`,
      "--reporter=json",
      "--max-diagnostics=none",
      "src",
    ],
    {
      cwd: CLIENT_DIR,
      encoding: "utf8",
      maxBuffer: 32 * 1024 * 1024,
      timeout: 30_000,
    },
  );
  if (res.error) {
    throw new Error(`Failed to execute Biome strict scan: ${res.error.message}`);
  }
  if (res.status !== 0 && res.status !== 1) {
    throw new Error(`Biome strict scan exited with ${res.status}: ${res.stderr}`);
  }
  const parsed = JSON.parse(res.stdout) as BiomeLintJsonOutput;
  if (!Array.isArray(parsed.diagnostics)) {
    throw new Error("Biome strict JSON output did not contain a diagnostics array.");
  }
  if ((parsed.summary?.diagnosticsNotPrinted ?? 0) > 0) {
    throw new Error(
      `Biome strict scan truncated ${parsed.summary?.diagnosticsNotPrinted} diagnostic(s). Ensure --max-diagnostics=none is active.`,
    );
  }

  const out: Record<string, FileMetricCounts> = {};
  for (const diag of parsed.diagnostics) {
    const category = String(diag.category ?? "");
    const metric = BIOME_CATEGORY_TO_METRIC[category];
    if (!metric) {
      throw new Error(
        `Unexpected Biome strict diagnostic category '${category}'. Check ${BIOME_STRICT_CONFIG}.`,
      );
    }
    const rawPath = String(diag.location?.path ?? "");
    const rel = toPosix(path.isAbsolute(rawPath) ? path.relative(CLIENT_DIR, rawPath) : rawPath);
    mergeFileCounts(out, rel, { [metric]: 1 });
  }
  return out;
}

function collectActualStructuralDebt(): Record<string, FileMetricCounts> {
  const totals = collectBiomeStrictDebt();
  for (const relFile of walkSrcTsFiles({ includeTests: false })) {
    const content = readFileSync(path.join(CLIENT_DIR, relFile), "utf8");
    mergeFileCounts(totals, relFile, countAstStructuralDebt(relFile, content));
  }
  return totals;
}

function validateRatchetSchema(
  raw: unknown,
  label: string,
  options: { enforceExactMetrics?: boolean } = {},
): string[] {
  const enforceExactMetrics = options.enforceExactMetrics ?? true;
  const errors: string[] = [];

  if (!isPlainObject(raw)) {
    return [
      formatDiag(
        label,
        "ratchet document must be a JSON object.",
        `Restore canonical JSON structure in ${RATCHET_REPO_REL}.`,
      ),
    ];
  }

  if (raw.schema_version !== 1) {
    errors.push(
      formatDiag(
        label,
        `expected schema_version === 1, found ${String(raw.schema_version)}.`,
        `Set schema_version to 1 in ${RATCHET_REPO_REL}.`,
      ),
    );
  }

  const rawTracked = raw.tracked_metrics;
  const expectedMetrics = [...TRACKED_METRICS];
  let activeMetrics: string[] = expectedMetrics;
  if (!Array.isArray(rawTracked) || !rawTracked.every((m) => typeof m === "string")) {
    errors.push(
      formatDiag(
        label,
        "tracked_metrics must be an array of metric names.",
        `Set tracked_metrics to ${JSON.stringify(expectedMetrics)} in ${RATCHET_REPO_REL}.`,
      ),
    );
  } else if (enforceExactMetrics) {
    if (JSON.stringify(rawTracked) !== JSON.stringify(expectedMetrics)) {
      errors.push(
        formatDiag(
          label,
          `tracked_metrics mismatch (found ${JSON.stringify(rawTracked)}).`,
          `Set tracked_metrics to ${JSON.stringify(expectedMetrics)} in ${RATCHET_REPO_REL}.`,
        ),
      );
    }
  } else {
    activeMetrics = rawTracked;
    if (activeMetrics.length === 0 || new Set(activeMetrics).size !== activeMetrics.length) {
      errors.push(
        formatDiag(
          label,
          "tracked_metrics must be a non-empty list of unique metric names.",
          `Repair tracked_metrics in ${RATCHET_REPO_REL}.`,
        ),
      );
    }
  }

  const allowedMetricSet = enforceExactMetrics ? TRACKED_METRIC_SET : new Set(activeMetrics);
  const computedMetricTotals: Record<string, number> = Object.fromEntries(
    activeMetrics.map((m) => [m, 0]),
  );
  let computedTotal = 0;

  if (!isPlainObject(raw.files)) {
    errors.push(
      formatDiag(
        label,
        "missing or invalid 'files' mapping.",
        `Record per-file positive metric counts under 'files' in ${RATCHET_REPO_REL}.`,
      ),
    );
  } else {
    for (const [file, metrics] of Object.entries(raw.files)) {
      if (!isRatchetEligibleFile(file)) {
        errors.push(
          formatDiag(
            `${label} (${file})`,
            `invalid file key '${file}' (must be a non-test, non-generated .ts/.tsx path under src/).`,
            `Remove '${file}' from ${RATCHET_REPO_REL}.`,
          ),
        );
      }
      if (!isPlainObject(metrics)) {
        errors.push(
          formatDiag(
            `${label} (${file})`,
            "file entry must map metric names to positive integer counts.",
            `Fix or remove '${file}' in ${RATCHET_REPO_REL}.`,
          ),
        );
        continue;
      }
      const entries = Object.entries(metrics);
      if (entries.length === 0) {
        errors.push(
          formatDiag(
            `${label} (${file})`,
            "empty file entry is forbidden once all debt is zeroed.",
            `Remove '${file}' from 'files' in ${RATCHET_REPO_REL}.`,
          ),
        );
        continue;
      }
      for (const [metric, count] of entries) {
        if (!allowedMetricSet.has(metric)) {
          errors.push(
            formatDiag(
              `${label} (${file} [${metric}])`,
              `unknown metric '${metric}'.`,
              `Use only tracked metrics from tracked_metrics in ${RATCHET_REPO_REL}.`,
            ),
          );
          continue;
        }
        if (typeof count !== "number" || !Number.isInteger(count) || count <= 0) {
          errors.push(
            formatDiag(
              `${label} (${file} [${metric}])`,
              `count must be a positive integer, got ${String(count)}.`,
              `Set positive integer counts and remove zeroed entries in ${RATCHET_REPO_REL}.`,
            ),
          );
          continue;
        }
        computedMetricTotals[metric] = (computedMetricTotals[metric] ?? 0) + count;
        computedTotal += count;
      }
    }
  }

  if (
    typeof raw.total_violations !== "number" ||
    !Number.isInteger(raw.total_violations) ||
    raw.total_violations !== computedTotal
  ) {
    errors.push(
      formatDiag(
        label,
        `total_violations checksum mismatch (declared ${String(raw.total_violations)}, computed ${computedTotal}).`,
        `Recompute total_violations and metric_totals to match per-file counts in ${RATCHET_REPO_REL}.`,
      ),
    );
  }

  if (!isPlainObject(raw.metric_totals)) {
    errors.push(
      formatDiag(
        label,
        "missing or invalid 'metric_totals' mapping.",
        `Keep metric_totals in exact sync with per-file entries in ${RATCHET_REPO_REL}.`,
      ),
    );
  } else {
    for (const key of Object.keys(raw.metric_totals)) {
      if (!allowedMetricSet.has(key)) {
        errors.push(
          formatDiag(
            `${label} (metric_totals['${key}'])`,
            `unknown metric_totals key '${key}'.`,
            `Remove '${key}' from metric_totals in ${RATCHET_REPO_REL}.`,
          ),
        );
      }
    }
    for (const metric of activeMetrics) {
      const declared = raw.metric_totals[metric];
      const computed = computedMetricTotals[metric];
      if (declared !== computed) {
        errors.push(
          formatDiag(
            `${label} (metric_totals['${metric}'])`,
            `metric_totals['${metric}'] checksum mismatch (declared ${String(declared)}, computed ${computed}).`,
            `Keep metric_totals in exact sync with per-file entries in ${RATCHET_REPO_REL}.`,
          ),
        );
      }
    }
  }

  return errors;
}

function evaluateWorkingTreeRatchet(
  actualByFile: Record<string, FileMetricCounts>,
  baseline: FrontendRatchetFile,
): string[] {
  const errors = validateRatchetSchema(baseline, RATCHET_REPO_REL, { enforceExactMetrics: true });
  if (!isPlainObject(baseline) || !isPlainObject(baseline.files)) {
    return errors;
  }

  const allFiles = new Set([...Object.keys(actualByFile), ...Object.keys(baseline.files)]);

  for (const file of [...allFiles].sort()) {
    const isListed = Object.hasOwn(baseline.files, file);
    const actualMetrics = actualByFile[file] ?? {};
    const rawBaseMetrics = baseline.files[file];
    const baseMetrics = isPlainObject(rawBaseMetrics) ? rawBaseMetrics : {};

    for (const metric of TRACKED_METRICS) {
      const actual = actualMetrics[metric] ?? 0;
      const expectedRaw = baseMetrics[metric];
      const expected = typeof expectedRaw === "number" ? expectedRaw : 0;

      if (!isListed && actual > 0) {
        errors.push(
          formatDiag(
            `${file} [${metric}]`,
            `REGRESSION (unlisted file): has ${actual} violation(s) (unlisted files MUST stay at 0).`,
            `Remove the ${metric} debt instead of adding ${file} to ${RATCHET_REPO_REL}.`,
          ),
        );
      } else if (actual > expected) {
        errors.push(
          formatDiag(
            `${file} [${metric}]`,
            `REGRESSION: increased from ${expected} to ${actual} (+${actual - expected}).`,
            `Fix the new ${metric} debt in ${file}; never raise ${RATCHET_REPO_REL}.`,
          ),
        );
      } else if (actual < expected) {
        errors.push(
          formatDiag(
            `${file} [${metric}]`,
            `STALE BASELINE (debt reduced!): dropped from ${expected} to ${actual} (-${expected - actual}).`,
            `Lower ${file} [${metric}] (and update metric_totals/total_violations, removing zeroed entries) in ${RATCHET_REPO_REL} to lock in the reduction.`,
          ),
        );
      }
    }
  }
  return errors;
}

function evaluateBaseBranchMonotonicity(
  current: FrontendRatchetFile,
  base: FrontendRatchetFile,
  baseRef: string,
): string[] {
  const errors = [
    ...validateRatchetSchema(current, "working-tree ratchet", { enforceExactMetrics: true }),
    ...validateRatchetSchema(base, `base ratchet (${baseRef})`, { enforceExactMetrics: false }),
  ];

  if (
    !isPlainObject(current) ||
    !isPlainObject(base) ||
    !isPlainObject(current.files) ||
    !isPlainObject(base.files)
  ) {
    return errors;
  }

  if (Array.isArray(base.tracked_metrics) && Array.isArray(current.tracked_metrics)) {
    const currentSet = new Set(current.tracked_metrics);
    const dropped = base.tracked_metrics.filter((m) => !currentSet.has(m)).sort();
    if (dropped.length > 0) {
      errors.push(
        formatDiag(
          RATCHET_REPO_REL,
          `BASELINE INFLATION vs ${baseRef}: dropped tracked metric(s) ${dropped.join(", ")}.`,
          `Restore all base-branch tracked_metrics in ${RATCHET_REPO_REL}; burn counts down to 0 instead.`,
        ),
      );
    }
  }

  for (const [file, metrics] of Object.entries(current.files)) {
    if (!isPlainObject(metrics)) continue;
    const baseFile = isPlainObject(base.files[file]) ? base.files[file] : undefined;
    if (!baseFile) {
      for (const [metric, currentCount] of Object.entries(metrics)) {
        if (typeof currentCount !== "number") continue;
        errors.push(
          formatDiag(
            `${file} [${metric}]`,
            `BASELINE INFLATION vs ${baseRef}: added new file '${file}' to ratchet with ${currentCount} violation(s).`,
            `New or moved files MUST have 0 structural debt; fix ${file} instead of adding it to ${RATCHET_REPO_REL}.`,
          ),
        );
      }
      continue;
    }
    for (const [metric, currentCount] of Object.entries(metrics)) {
      if (typeof currentCount !== "number") continue;
      const baseRaw = baseFile[metric];
      const baseCount = typeof baseRaw === "number" ? baseRaw : 0;
      if (currentCount > baseCount) {
        errors.push(
          formatDiag(
            `${file} [${metric}]`,
            `BASELINE INFLATION vs ${baseRef}: inflated from ${baseCount} to ${currentCount} (+${currentCount - baseCount}).`,
            `Never raise ${RATCHET_REPO_REL} above ${baseRef}; fix the structural debt in ${file} instead.`,
          ),
        );
      }
    }
  }

  if (
    typeof current.total_violations === "number" &&
    typeof base.total_violations === "number" &&
    current.total_violations > base.total_violations
  ) {
    errors.push(
      formatDiag(
        RATCHET_REPO_REL,
        `BASELINE INFLATION vs ${baseRef}: total_violations increased from ${base.total_violations} to ${current.total_violations}.`,
        `${RATCHET_REPO_REL} is strictly monotonic downward; revert any baseline inflation.`,
      ),
    );
  }
  return errors;
}

interface GitResolveOptions {
  repoRoot?: string;
  envMap?: Record<string, string | undefined>;
}

function resolveCommitSha(repoRoot: string, ref: string): string | null {
  const verify = spawnSync(
    "git",
    ["-C", repoRoot, "rev-parse", "--verify", "--quiet", `${ref}^{commit}`],
    {
      encoding: "utf8",
      timeout: 15_000,
    },
  );
  if (verify.error) {
    throw new Error(`Failed to invoke git rev-parse for '${ref}': ${verify.error.message}`);
  }
  if (verify.status !== 0) {
    return null;
  }
  const sha = verify.stdout.trim();
  return sha.length > 0 ? sha : null;
}

function ratchetMatchesHead(repoRoot: string, repoRelPath: string): boolean {
  const diff = spawnSync("git", ["-C", repoRoot, "diff", "--quiet", "HEAD", "--", repoRelPath], {
    encoding: "utf8",
    timeout: 15_000,
  });
  if (diff.error) {
    throw new Error(`Failed to invoke git diff for '${repoRelPath}': ${diff.error.message}`);
  }
  return diff.status === 0;
}

function resolveBaseRef(options: GitResolveOptions = {}): string | null {
  const repoRoot = options.repoRoot ?? REPO_ROOT;
  const envMap = options.envMap ?? env;

  const explicit = envMap.SOURDOUGH_RATCHET_BASE_REF?.trim();
  if (explicit) {
    if (!resolveCommitSha(repoRoot, explicit)) {
      throw new Error(`Explicit SOURDOUGH_RATCHET_BASE_REF '${explicit}' could not be resolved.`);
    }
    return explicit;
  }

  const baseSha = envMap.BASE_SHA?.trim();
  if (baseSha && !/^0+$/.test(baseSha) && resolveCommitSha(repoRoot, baseSha)) {
    return baseSha;
  }

  const headSha = resolveCommitSha(repoRoot, "HEAD");
  const cleanVsHead = headSha !== null && ratchetMatchesHead(repoRoot, RATCHET_REPO_REL);

  const rawFallbacks: string[] = [];
  const ghBase = envMap.GITHUB_BASE_REF?.trim();
  if (ghBase) {
    rawFallbacks.push(`origin/${ghBase}`, ghBase);
  }
  rawFallbacks.push("origin/main", "main", "HEAD^1");

  const seen = new Set<string>();
  for (const ref of rawFallbacks) {
    if (seen.has(ref)) continue;
    seen.add(ref);
    const sha = resolveCommitSha(repoRoot, ref);
    if (!sha) continue;
    if (cleanVsHead && sha === headSha) continue;
    return ref;
  }
  return null;
}

function readGitFileAtRef(
  baseRef: string,
  repoRelPath: string,
  repoRoot: string = REPO_ROOT,
): string | null {
  const lsTree = spawnSync(
    "git",
    ["-C", repoRoot, "ls-tree", "--name-only", baseRef, "--", repoRelPath],
    {
      encoding: "utf8",
      timeout: 15_000,
    },
  );
  if (lsTree.error) {
    throw new Error(
      `Failed to invoke git ls-tree for '${baseRef}:${repoRelPath}': ${lsTree.error.message}`,
    );
  }
  if (lsTree.status !== 0) {
    throw new Error(
      `git ls-tree failed for '${baseRef}:${repoRelPath}' (exit ${lsTree.status}): ${lsTree.stderr.trim()}`,
    );
  }
  if (lsTree.stdout.trim() === "") {
    return null;
  }

  const objectSpec = `${baseRef}:${repoRelPath}`;
  const show = spawnSync("git", ["-C", repoRoot, "show", objectSpec], {
    encoding: "utf8",
    maxBuffer: 16 * 1024 * 1024,
    timeout: 15_000,
  });
  if (show.error || show.status !== 0) {
    throw new Error(
      `Failed to read git object '${objectSpec}': ${show.error?.message ?? show.stderr.trim()}`,
    );
  }
  return show.stdout;
}

function loadBaseBranchRatchet(
  options: GitResolveOptions = {},
): { baseRef: string; ratchet: FrontendRatchetFile } | null {
  const repoRoot = options.repoRoot ?? REPO_ROOT;
  const baseRef = resolveBaseRef(options);
  if (!baseRef) return null;

  const content = readGitFileAtRef(baseRef, RATCHET_REPO_REL, repoRoot);
  if (content === null) {
    // Seeding PR: ratchet file does not yet exist on the target base branch.
    return null;
  }

  return {
    baseRef,
    ratchet: JSON.parse(content) as FrontendRatchetFile,
  };
}

function buildRatchetFixture(files: Record<string, Record<string, number>>): FrontendRatchetFile {
  const metricTotals: Record<string, number> = Object.fromEntries(
    TRACKED_METRICS.map((m) => [m, 0]),
  );
  let total = 0;
  for (const metrics of Object.values(files)) {
    for (const [metric, count] of Object.entries(metrics)) {
      metricTotals[metric] = (metricTotals[metric] ?? 0) + count;
      total += count;
    }
  }
  return {
    schema_version: 1,
    tracked_metrics: [...TRACKED_METRICS],
    total_violations: total,
    metric_totals: metricTotals,
    files,
  };
}

function runGit(repoRoot: string, args: readonly string[]): string {
  const res = spawnSync("git", ["-C", repoRoot, ...args], {
    encoding: "utf8",
    timeout: 15_000,
  });
  if (res.error || res.status !== 0) {
    throw new Error(
      `git ${args.join(" ")} failed: ${res.error?.message ?? res.stderr.trim() ?? res.status}`,
    );
  }
  return res.stdout.trim();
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

  it("enforces exact working-tree parity and target-branch monotonicity for frontend_ratchet.json", () => {
    expect(existsSync(RATCHET_PATH)).toBe(true);
    const baseline = JSON.parse(readFileSync(RATCHET_PATH, "utf8")) as FrontendRatchetFile;
    const actualByFile = collectActualStructuralDebt();

    const parityErrors = evaluateWorkingTreeRatchet(actualByFile, baseline);
    expect(parityErrors).toEqual([]);

    const baseInfo = loadBaseBranchRatchet();
    if (baseInfo) {
      const inflationErrors = evaluateBaseBranchMonotonicity(
        baseline,
        baseInfo.ratchet,
        baseInfo.baseRef,
      );
      expect(inflationErrors).toEqual([]);
    }
  });
});

describe("Frontend architecture guard & ratchet unit proofs", () => {
  it("fails with HOW TO FIX and standards pointer when a file regresses above baseline or an unlisted file adds debt", () => {
    const baseline = buildRatchetFixture({
      "src/api/client.ts": { as_type_cast: 2, record_unknown: 1 },
    });
    const actual: Record<string, FileMetricCounts> = {
      "src/api/client.ts": { as_type_cast: 3, record_unknown: 1 },
      "src/state/newHelper.ts": { use_effect: 1 },
    };

    const errors = evaluateWorkingTreeRatchet(actual, baseline);
    expect(errors.length).toBe(2);
    expect(
      errors.some(
        (e) => e.includes("REGRESSION:") && e.includes("HOW TO FIX:") && e.includes(STANDARDS_DOC),
      ),
    ).toBe(true);
    expect(
      errors.some(
        (e) =>
          e.includes("REGRESSION (unlisted file):") &&
          e.includes("src/state/newHelper.ts") &&
          e.includes("HOW TO FIX:") &&
          e.includes(STANDARDS_DOC),
      ),
    ).toBe(true);
  });

  it("fails prompting baseline reduction with HOW TO FIX and standards pointer whenever structural debt is lowered below baseline", () => {
    const baseline = buildRatchetFixture({
      "src/api/client.ts": { as_type_cast: 2, record_unknown: 1 },
      "src/components/OldPanel.tsx": { inline_style: 1 },
    });
    const actual: Record<string, FileMetricCounts> = {
      "src/api/client.ts": { as_type_cast: 1, record_unknown: 1 },
    };

    const errors = evaluateWorkingTreeRatchet(actual, baseline);
    expect(errors.length).toBe(2);
    expect(
      errors.every(
        (e) =>
          e.includes("STALE BASELINE") &&
          e.includes("Lower") &&
          e.includes("HOW TO FIX:") &&
          e.includes(STANDARDS_DOC),
      ),
    ).toBe(true);
  });

  it("rejects checksum tampering, empty file entries, extra metric_totals keys, and invalid test/generated file keys", () => {
    const tampered = buildRatchetFixture({
      "src/api/client.ts": { as_type_cast: 2 },
    });
    tampered.total_violations = 999;
    tampered.metric_totals.as_type_cast = 999;
    tampered.metric_totals.bogus_metric = 5;
    tampered.files["src/App.tsx"] = {};
    tampered.files["src/api/schema.d.ts"] = { as_type_cast: 1 };
    tampered.files["src/state/helper.test.ts"] = { use_effect: 1 };

    const errors = evaluateWorkingTreeRatchet(
      { "src/api/client.ts": { as_type_cast: 2 } },
      tampered,
    );
    expect(errors.some((e) => e.includes("total_violations checksum mismatch"))).toBe(true);
    expect(errors.some((e) => e.includes("metric_totals['as_type_cast'] checksum mismatch"))).toBe(
      true,
    );
    expect(errors.some((e) => e.includes("unknown metric_totals key 'bogus_metric'"))).toBe(true);
    expect(errors.some((e) => e.includes("empty file entry"))).toBe(true);
    expect(errors.some((e) => e.includes("src/api/schema.d.ts"))).toBe(true);
    expect(errors.some((e) => e.includes("src/state/helper.test.ts"))).toBe(true);
    expect(errors.every((e) => e.includes("HOW TO FIX:") && e.includes(STANDARDS_DOC))).toBe(true);
  });

  it("fails when current ratchet inflates counts, adds files, or drops tracked metrics relative to base branch, and passes on strict reduction", () => {
    const base = buildRatchetFixture({
      "src/api/client.ts": { as_type_cast: 3, record_unknown: 2 },
      "src/components/Card.tsx": { inline_style: 2 },
    });
    const inflated = buildRatchetFixture({
      "src/api/client.ts": { as_type_cast: 4, record_unknown: 2 },
      "src/components/Card.tsx": { inline_style: 2 },
      "src/state/fresh.ts": { use_effect: 1 },
    });

    const inflationErrors = evaluateBaseBranchMonotonicity(inflated, base, "origin/main");
    expect(inflationErrors.length).toBeGreaterThanOrEqual(3);
    expect(
      inflationErrors.some(
        (e) =>
          e.includes("BASELINE INFLATION vs origin/main") &&
          e.includes("src/api/client.ts") &&
          e.includes("HOW TO FIX:") &&
          e.includes(STANDARDS_DOC),
      ),
    ).toBe(true);
    expect(
      inflationErrors.some(
        (e) =>
          e.includes("BASELINE INFLATION vs origin/main") &&
          e.includes("src/state/fresh.ts") &&
          e.includes("added new file"),
      ),
    ).toBe(true);

    const droppedBase: FrontendRatchetFile = {
      ...base,
      tracked_metrics: [...TRACKED_METRICS, "legacy_metric"],
      metric_totals: { ...base.metric_totals, legacy_metric: 0 },
    };
    const droppedErrors = evaluateBaseBranchMonotonicity(base, droppedBase, "origin/main");
    expect(
      droppedErrors.some(
        (e) =>
          e.includes("dropped tracked metric(s) legacy_metric") &&
          e.includes("HOW TO FIX:") &&
          e.includes(STANDARDS_DOC),
      ),
    ).toBe(true);

    const reduced = buildRatchetFixture({
      "src/api/client.ts": { as_type_cast: 2, record_unknown: 2 },
    });
    expect(evaluateBaseBranchMonotonicity(reduced, base, "origin/main")).toEqual([]);
  });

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

    // Top-level workspace shell crossing into sibling shell or multiple domain subfolders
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

    // Dynamic template-literal import boundary violation
    const dynamicErrors = checkSourceImportBoundaries(
      "src/api/client.ts",
      "export const load = () => import(`../state/companyStore`);",
    );
    expect(dynamicErrors).toHaveLength(1);
    expect(dynamicErrors[0]).toContain("src/api/client.ts:1:");

    // Permitted edges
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

  it("enforces live git base-branch anti-inflation end-to-end across seeding, inflation, reduction, and error paths", () => {
    const tmpRepo = mkdtempSync(path.join(tmpdir(), "sd-fe-ratchet-"));
    try {
      runGit(tmpRepo, ["init", "-b", "main"]);
      const ratchetFull = path.join(tmpRepo, RATCHET_REPO_REL);
      mkdirSync(path.dirname(ratchetFull), { recursive: true });

      // Commit 1 (seeding base without ratchet file)
      writeFileSync(path.join(tmpRepo, "README.md"), "seed\n", "utf8");
      runGit(tmpRepo, ["add", "README.md"]);
      runGit(tmpRepo, [
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "seed without ratchet",
      ]);
      const seedSha = runGit(tmpRepo, ["rev-parse", "HEAD"]);

      expect(
        loadBaseBranchRatchet({
          repoRoot: tmpRepo,
          envMap: { BASE_SHA: seedSha },
        }),
      ).toBeNull();

      // Commit 2 (land base ratchet on main)
      const baseRatchet = buildRatchetFixture({
        "src/api/client.ts": { as_type_cast: 3, record_unknown: 2 },
      });
      writeFileSync(ratchetFull, `${JSON.stringify(baseRatchet, null, 2)}\n`, "utf8");
      runGit(tmpRepo, ["add", RATCHET_REPO_REL]);
      runGit(tmpRepo, [
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "add base frontend ratchet",
      ]);
      const baseSha = runGit(tmpRepo, ["rev-parse", "HEAD"]);

      // Commit 3 (feature branch inflates ratchet)
      runGit(tmpRepo, ["checkout", "-b", "feature/inflate"]);
      const inflatedRatchet = buildRatchetFixture({
        "src/api/client.ts": { as_type_cast: 4, record_unknown: 2 },
        "src/state/newFile.ts": { use_effect: 1 },
      });
      writeFileSync(ratchetFull, `${JSON.stringify(inflatedRatchet, null, 2)}\n`, "utf8");
      runGit(tmpRepo, ["add", RATCHET_REPO_REL]);
      runGit(tmpRepo, [
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "inflate ratchet",
      ]);

      // Verify resolution via BASE_SHA, GITHUB_BASE_REF, and HEAD^1 fallback
      const viaBaseSha = loadBaseBranchRatchet({
        repoRoot: tmpRepo,
        envMap: { BASE_SHA: baseSha },
      });
      expect(viaBaseSha?.baseRef).toBe(baseSha);

      const viaGhRef = loadBaseBranchRatchet({
        repoRoot: tmpRepo,
        envMap: { GITHUB_BASE_REF: "main" },
      });
      expect(viaGhRef?.baseRef).toBe("main");

      const viaParent = loadBaseBranchRatchet({
        repoRoot: tmpRepo,
        envMap: { SOURDOUGH_RATCHET_BASE_REF: "HEAD^1" },
      });
      expect(viaParent?.baseRef).toBe("HEAD^1");

      // Real git base vs inflated current MUST FAIL
      expect(viaGhRef).not.toBeNull();
      const loadedBase = viaGhRef!.ratchet;
      const inflationErrors = evaluateBaseBranchMonotonicity(inflatedRatchet, loadedBase, "main");
      expect(inflationErrors.length).toBeGreaterThanOrEqual(3);
      expect(inflationErrors.some((e) => e.includes("BASELINE INFLATION vs main"))).toBe(true);

      // Real git base vs reduced current MUST PASS
      const reducedRatchet = buildRatchetFixture({
        "src/api/client.ts": { as_type_cast: 2, record_unknown: 2 },
      });
      expect(evaluateBaseBranchMonotonicity(reducedRatchet, loadedBase, "main")).toEqual([]);

      // Invalid explicit ref or broken git target fails closed
      expect(() =>
        resolveBaseRef({
          repoRoot: tmpRepo,
          envMap: { SOURDOUGH_RATCHET_BASE_REF: "refs/heads/does-not-exist" },
        }),
      ).toThrow(/could not be resolved/);
      expect(() => readGitFileAtRef("nonexistent-ref", RATCHET_REPO_REL, tmpRepo)).toThrow(
        /git ls-tree failed/,
      );
    } finally {
      rmSync(tmpRepo, { recursive: true, force: true });
    }
  });

  it("reads base-branch git objects on the live repo when a base ref is present and handles missing seeding paths cleanly", () => {
    const baseRef = resolveBaseRef();
    if (!baseRef) return;

    const basePkg = readGitFileAtRef(baseRef, "apps/client/package.json");
    expect(basePkg).not.toBeNull();
    expect(basePkg).toContain("@openboa/sourdough-client");
    expect(
      readGitFileAtRef(baseRef, "apps/client/.quality/__nonexistent_ratchet__.json"),
    ).toBeNull();
  });

  it("compares push-to-main ratchets against pre-push BASE_SHA or HEAD^1 rather than HEAD itself", () => {
    const tmpRepo = mkdtempSync(path.join(tmpdir(), "sourdough-push-main-"));
    try {
      runGit(tmpRepo, ["init", "-b", "main"]);
      const ratchetFull = path.join(tmpRepo, RATCHET_REPO_REL);
      mkdirSync(path.dirname(ratchetFull), { recursive: true });

      const baseRatchet = buildRatchetFixture({
        "src/api/client.ts": { as_type_cast: 3, record_unknown: 2 },
      });
      writeFileSync(ratchetFull, `${JSON.stringify(baseRatchet, null, 2)}\n`, "utf8");
      runGit(tmpRepo, ["add", RATCHET_REPO_REL]);
      runGit(tmpRepo, [
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "base ratchet on main",
      ]);
      const prePushSha = runGit(tmpRepo, ["rev-parse", "HEAD"]);

      // Commit an inflated ratchet directly on main and move origin/main to HEAD (simulating push).
      const inflatedRatchet = buildRatchetFixture({
        "src/api/client.ts": { as_type_cast: 4, record_unknown: 2 },
      });
      writeFileSync(ratchetFull, `${JSON.stringify(inflatedRatchet, null, 2)}\n`, "utf8");
      runGit(tmpRepo, ["add", RATCHET_REPO_REL]);
      runGit(tmpRepo, [
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "inflate ratchet on main",
      ]);
      const pushedSha = runGit(tmpRepo, ["rev-parse", "HEAD"]);
      runGit(tmpRepo, ["update-ref", "refs/remotes/origin/main", pushedSha]);

      // 1. Explicit BASE_SHA (= github.event.before) catches push-time inflation.
      const viaBaseSha = loadBaseBranchRatchet({
        repoRoot: tmpRepo,
        envMap: { BASE_SHA: prePushSha },
      });
      expect(viaBaseSha?.baseRef).toBe(prePushSha);
      expect(
        evaluateBaseBranchMonotonicity(inflatedRatchet, viaBaseSha!.ratchet, prePushSha).length,
      ).toBeGreaterThan(0);

      // 2. Without BASE_SHA, clean HEAD skips origin/main & main (= HEAD) and compares against HEAD^1.
      const viaFallback = loadBaseBranchRatchet({
        repoRoot: tmpRepo,
        envMap: {},
      });
      expect(viaFallback?.baseRef).toBe("HEAD^1");
      expect(
        evaluateBaseBranchMonotonicity(inflatedRatchet, viaFallback!.ratchet, "HEAD^1").length,
      ).toBeGreaterThan(0);

      // 3. Uncommitted working-tree edit on main retains origin/main (= HEAD) as prior baseline.
      const dirtyRatchet = buildRatchetFixture({
        "src/api/client.ts": { as_type_cast: 5, record_unknown: 2 },
      });
      writeFileSync(ratchetFull, `${JSON.stringify(dirtyRatchet, null, 2)}\n`, "utf8");
      const viaDirty = loadBaseBranchRatchet({
        repoRoot: tmpRepo,
        envMap: {},
      });
      expect(viaDirty?.baseRef).toBe("origin/main");
      expect(
        evaluateBaseBranchMonotonicity(dirtyRatchet, viaDirty!.ratchet, "origin/main").length,
      ).toBeGreaterThan(0);
    } finally {
      rmSync(tmpRepo, { recursive: true, force: true });
    }
  });

  it("detects export default, enum, and counts AST structural debt accurately without false positives on as const", () => {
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

    const sampleTsx = `
      // Comment mentioning as Foo, Record<string, unknown>, useEffect(, style={{ color: "red" }}
      const LITERAL = ["a", "b"] as const;
      type MapLike = Record<string, unknown>;
      export function Demo(raw: unknown) {
        const val = raw as string;
        useEffect(() => {}, []);
        return <div style={{ display: "flex" }}>{val}{LITERAL[0]}</div>;
      }
    `;
    expect(countAstStructuralDebt("src/Demo.tsx", sampleTsx)).toEqual({
      as_type_cast: 1,
      inline_style: 1,
      record_unknown: 1,
      use_effect: 1,
    });

    const sampleTs = `
      const TUPLE = <const>["a", "b"];
      export function castIt(raw: unknown) {
        return <string>raw + TUPLE[0];
      }
    `;
    expect(countAstStructuralDebt("src/cast.ts", sampleTs)).toEqual({
      as_type_cast: 1,
    });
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
