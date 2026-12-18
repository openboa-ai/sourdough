import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

const CLIENT_ROOT = path.resolve(import.meta.dirname, "..");
const SRC_ROOT = path.join(CLIENT_ROOT, "src");

const LAYER_RANK = {
  api: 0,
  shared: 1,
  features: 2,
  app: 3,
};

function collectFiles(dir, exts) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...collectFiles(full, exts));
    } else if (exts.includes(path.extname(entry.name))) {
      out.push(full);
    }
  }
  return out;
}

function layerOf(filePath) {
  const rel = path.relative(SRC_ROOT, filePath).split(path.sep);
  const top = rel[0];
  if (top in LAYER_RANK) {
    return top;
  }
  return null;
}

function findLine(text, index) {
  return text.slice(0, index).split("\n").length;
}

function checkImportViolation(file, srcLayer, spec, line) {
  const resolved = path.resolve(path.dirname(file), spec);
  const dstLayer = layerOf(resolved);
  if (dstLayer === null) {
    return null;
  }
  const relFile = path.relative(CLIENT_ROOT, file);
  if (LAYER_RANK[dstLayer] > LAYER_RANK[srcLayer]) {
    return `${relFile}:${line}: [Principle #3] Layer '${srcLayer}' cannot import higher layer '${dstLayer}' (${spec}) -> HOW TO FIX: move shared contracts down to shared/ or api/.`;
  }
  if (srcLayer === "features" && dstLayer === "features") {
    const srcFeature = path.relative(SRC_ROOT, file).split(path.sep)[1];
    const dstFeature = path.relative(SRC_ROOT, resolved).split(path.sep)[1];
    if (srcFeature !== dstFeature) {
      return `${relFile}:${line}: [Principle #3] Cross-feature import from '${srcFeature}' to '${dstFeature}' -> HOW TO FIX: coordinate features in app/ or extract shared helpers to shared/.`;
    }
  }
  return null;
}

test("unidirectional dependency DAG (app -> features -> shared -> api)", () => {
  const files = collectFiles(SRC_ROOT, [".ts", ".tsx"]);
  const violations = [];
  const importRe = /from\s+["'](\.[^"']+)["']/g;

  for (const file of files) {
    const srcLayer = layerOf(file);
    if (srcLayer === null) {
      continue;
    }
    const text = fs.readFileSync(file, "utf8");
    for (const match of text.matchAll(importRe)) {
      const spec = match[1];
      if (!spec || spec.endsWith(".css")) {
        continue;
      }
      const hit = checkImportViolation(file, srcLayer, spec, findLine(text, match.index ?? 0));
      if (hit !== null) {
        violations.push(hit);
      }
    }
  }

  assert.deepEqual(violations, []);
});

test("transport isolation, zero escape hatches, and zero inline styles", () => {
  const files = collectFiles(SRC_ROOT, [".ts", ".tsx"]);
  const violations = [];

  const suppressionRe =
    /(?:@ts-(?:ignore|expect-error|nocheck)|\b(?:biome-ignore|eslint-disable))\b/g;
  assert.equal(
    [...`// @ts-ignore\n// @ts-expect-error\n// @ts-nocheck`.matchAll(suppressionRe)].length,
    3,
  );

  const forbidden = [
    {
      re: suppressionRe,
      msg: "[Principle #6] Inline suppression forbidden -> HOW TO FIX: resolve the underlying type or lint issue directly.",
    },
    {
      re: /\bstyle\s*=\s*\{\{/g,
      msg: "[Principle #5] Inline JSX style object forbidden -> HOW TO FIX: use Yogurt layout primitives or CSS classes in src/styles/app.css.",
    },
    {
      re: /\bdangerouslySetInnerHTML\b/g,
      msg: "[Principle #5] Raw HTML injection forbidden -> HOW TO FIX: render escaped React nodes.",
    },
    {
      re: /\bconsole\.(?:log|debug|info|warn|error)\s*\(/g,
      msg: "[Principle #4] Stray console logging forbidden -> HOW TO FIX: surface structured errors in UI state.",
    },
  ];

  for (const file of files) {
    const text = fs.readFileSync(file, "utf8");
    const relFile = path.relative(CLIENT_ROOT, file);
    for (const rule of forbidden) {
      for (const match of text.matchAll(rule.re)) {
        violations.push(`${relFile}:${findLine(text, match.index ?? 0)}: ${rule.msg}`);
      }
    }
    if (!relFile.startsWith(`src${path.sep}api${path.sep}`)) {
      for (const match of text.matchAll(/\bfetch\s*\(/g)) {
        violations.push(
          `${relFile}:${findLine(text, match.index ?? 0)}: [Principle #3] Direct fetch() outside src/api/ -> HOW TO FIX: route all HTTP/SSE transport through src/api/client.ts.`,
        );
      }
    }
  }

  assert.deepEqual(violations, []);
});
