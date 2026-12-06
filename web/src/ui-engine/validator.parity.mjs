import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire, registerHooks } from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, "../../..");
const IR_FIXTURES = path.join(REPO_ROOT, "ui-shared", "fixtures", "ir-v1");
const UI_CONTRACTS = path.join(REPO_ROOT, "contracts", "ui", "v1");

const require = createRequire(path.join(REPO_ROOT, "web", "package.json"));
const ts = require("typescript");

// Register an in-process TypeScript hook so extensionless imports ("./types", "./validator") load seamlessly in Node.
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      (specifier.startsWith("./") || specifier.startsWith("../")) &&
      !path.extname(specifier) &&
      context.parentURL?.startsWith("file:")
    ) {
      const parentDir = path.dirname(fileURLToPath(context.parentURL));
      const tsCandidate = path.join(parentDir, `${specifier}.ts`);
      if (fs.existsSync(tsCandidate)) {
        return {
          shortCircuit: true,
          url: pathToFileURL(tsCandidate).href,
        };
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".ts")) {
      const source = fs.readFileSync(fileURLToPath(url), "utf8");
      const transpiled = ts.transpileModule(source, {
        fileName: fileURLToPath(url),
        compilerOptions: {
          target: ts.ScriptTarget.ES2022,
          module: ts.ModuleKind.ESNext,
          isolatedModules: true,
        },
      });
      return {
        shortCircuit: true,
        format: "module",
        source: transpiled.outputText,
      };
    }
    return nextLoad(url, context);
  },
});

const typesMod = await import("./types.ts");
const validatorMod = await import("./validator.ts");
const queueMod = await import("./queue.ts");

const {
  ALLOWED_ACTION_KINDS,
  ALLOWED_COMPONENT_KINDS,
  MAX_ACTIVE_SURFACES,
  MAX_CHART_POINTS,
  MAX_CHILDREN_PER_NODE,
  MAX_DATA_MODEL_BYTES_UTF8,
  MAX_DEPTH,
  MAX_GLOBAL_QUEUED_UPDATES,
  MAX_NODES,
  MAX_SNAPSHOT_BYTES_UTF8,
  MAX_STRING_BYTES_UTF8,
  MAX_TABLE_ROWS,
  RejectCode,
} = typesMod;
const { validateSurface, validateTheme, validateActionIntent, contrastRatio } = validatorMod;
const { SurfaceUpdateQueue } = queueMod;

function loadJson(filePath) {
  return JSON.parse(fs.readFileSync(filePath, "utf8"));
}

function buildGeneratedCase(spec) {
  const kind = spec.kind;
  if (kind === "flat_children") {
    const rootId = spec.rootId;
    const prefix = spec.childIdPrefix;
    const childCount = Number(spec.childCount);
    const children = Array.from({ length: childCount }, (_, i) => `${prefix}${i}`);
    const nodes = [{ id: rootId, kind: spec.rootKind, children }];
    for (const cid of children) {
      nodes.push({ id: cid, kind: spec.childKind, props: { text: "x" } });
    }
    return {
      input: {
        schemaVersion: 1,
        catalog: "aiagent.basic.v1",
        surfaceId: "gen-flat-children",
        revision: 1,
        root: rootId,
        fallbackText: "fallback",
        actions: [],
        nodes,
      },
      mode: "object",
    };
  }

  if (kind === "oversized_raw_json") {
    const target = Number(spec.targetUtf8Bytes);
    const fill = String(spec.fillChar);
    const base =
      '{"schemaVersion":1,"catalog":"aiagent.basic.v1","surfaceId":"gen-big",' +
      '"revision":1,"root":"r","fallbackText":"fb","actions":[],' +
      '"nodes":[{"id":"r","kind":"Text","props":{"text":"';
    const tail = '"}}]}';
    const unitBytes = Buffer.byteLength(fill, "utf8");
    const baseBytes = Buffer.byteLength(base, "utf8") + Buffer.byteLength(tail, "utf8");
    const repeat = Math.floor((target - baseBytes) / unitBytes) + 1;
    const raw = base + fill.repeat(repeat) + tail;
    assert.ok(Buffer.byteLength(raw, "utf8") >= target);
    return { input: raw, mode: "raw" };
  }

  if (kind === "oversized_single_string") {
    const target = Number(spec.targetUtf8Bytes);
    const fill = String(spec.fillChar);
    const unitBytes = Buffer.byteLength(fill, "utf8");
    const repeat = Math.floor(target / unitBytes) + 1;
    const s = fill.repeat(repeat);
    assert.ok(Buffer.byteLength(s, "utf8") >= target);
    return {
      input: {
        schemaVersion: 1,
        catalog: "aiagent.basic.v1",
        surfaceId: "gen-big-str",
        revision: 1,
        root: "r",
        fallbackText: "fallback",
        actions: [],
        nodes: [{ id: "r", kind: "Text", props: { text: s } }],
      },
      mode: "object",
    };
  }

  if (kind === "oversized_data_model") {
    const target = Number(spec.targetUtf8Bytes);
    const chunkCount = Math.floor(target / 8000) + 2;
    const dm = {};
    for (let i = 0; i < chunkCount; i++) {
      dm[`k${i}`] = "a".repeat(7900);
    }
    return {
      input: {
        schemaVersion: 1,
        catalog: "aiagent.basic.v1",
        surfaceId: "gen-big-dm",
        revision: 1,
        root: "r",
        fallbackText: "fallback",
        dataModel: dm,
        actions: [],
        nodes: [{ id: "r", kind: "Text", props: { text: "ok" } }],
      },
      mode: "object",
    };
  }

  if (kind === "oversized_table_rows") {
    const rowCount = Number(spec.rowCount);
    const rows = Array.from({ length: rowCount }, (_, i) => ({ c1: `r${i}` }));
    return {
      input: {
        schemaVersion: 1,
        catalog: "aiagent.basic.v1",
        surfaceId: "gen-big-table",
        revision: 1,
        root: "r",
        fallbackText: "fallback",
        actions: [],
        nodes: [
          {
            id: "r",
            kind: "Table",
            props: {
              columns: [{ key: "c1", label: "Col" }],
              rows,
            },
          },
        ],
      },
      mode: "object",
    };
  }

  if (kind === "oversized_chart_points") {
    const ptCount = Number(spec.pointCount);
    const points = Array.from({ length: ptCount }, (_, i) => ({ x: String(i), y: i }));
    return {
      input: {
        schemaVersion: 1,
        catalog: "aiagent.basic.v1",
        surfaceId: "gen-big-chart",
        revision: 1,
        root: "r",
        fallbackText: "fallback",
        actions: [],
        nodes: [
          {
            id: "r",
            kind: "Chart",
            props: {
              chartType: "line",
              series: [{ name: "s1", points }],
            },
          },
        ],
      },
      mode: "object",
    };
  }

  throw new Error(`Unknown generator kind: ${kind}`);
}

let passedTests = 0;

// 1. Catalog check
{
  const catalog = loadJson(path.join(UI_CONTRACTS, "catalog.v1.json"));
  assert.equal(catalog.schemaVersion, 1);
  assert.equal(catalog.catalog, "aiagent.basic.v1");
  assert.deepEqual(new Set(Object.keys(catalog.components)), new Set(ALLOWED_COMPONENT_KINDS));
  assert.deepEqual(new Set(catalog.allowedActionKinds), new Set(ALLOWED_ACTION_KINDS));
  passedTests++;
}

// 2. Valid surfaces (raw JSON + object) covering all 19 kinds + 5 action kinds + bindings
{
  const seenKinds = new Set();
  const seenActionKinds = new Set();
  let hasBinding = false;

  for (const fname of ["valid_usage_dashboard.json", "valid_travel_itinerary_widget.json"]) {
    const raw = fs.readFileSync(path.join(IR_FIXTURES, fname), "utf8");
    const obj = JSON.parse(raw);

    const resRaw = validateSurface(raw);
    assert.equal(resRaw.valid, true, `${fname} raw failed: ${resRaw.rejectCode} ${resRaw.message}`);

    const resObj = validateSurface(obj);
    assert.equal(resObj.valid, true, `${fname} obj failed: ${resObj.rejectCode} ${resObj.message}`);

    for (const n of obj.nodes) {
      seenKinds.add(n.kind);
      if (n.props && typeof n.props === "object" && "binding" in n.props) {
        hasBinding = true;
      }
    }
    for (const a of obj.actions) {
      seenActionKinds.add(a.kind);
    }
  }

  assert.deepEqual(seenKinds, new Set(ALLOWED_COMPONENT_KINDS));
  assert.deepEqual(seenActionKinds, new Set(ALLOWED_ACTION_KINDS));
  assert.equal(hasBinding, true);
  passedTests++;
}

// 3. Normal Japanese & RTL text
{
  const surface = {
    schemaVersion: 1,
    catalog: "aiagent.basic.v1",
    surfaceId: "surf-i18n-ok",
    revision: 1,
    root: "root",
    fallbackText: "日本語とRTLテキストの正常表示テスト",
    actions: [],
    nodes: [
      { id: "root", kind: "Column", children: ["jp", "ar", "he"] },
      { id: "jp", kind: "Text", props: { text: "北陸・雪道ドライブ計画（金沢〜白川郷〜富山）\n改行\tタブあり" } },
      { id: "ar", kind: "Text", props: { text: "مرحبا بكم في لوحة التحكم" } },
      { id: "he", kind: "Text", props: { text: "שלום עולם" } },
    ],
  };
  const res = validateSurface(JSON.stringify(surface));
  assert.equal(res.valid, true, `i18n rejected: ${res.rejectCode} ${res.message}`);
  passedTests++;
}

// 4. Exact boundary caps succeed
{
  const nodesD16 = Array.from({ length: MAX_DEPTH - 1 }, (_, i) => ({
    id: `d${i}`,
    kind: "Column",
    children: [`d${i + 1}`],
  }));
  nodesD16.push({ id: `d${MAX_DEPTH - 1}`, kind: "Text", props: { text: "leaf16" } });
  assert.equal(
    validateSurface({
      schemaVersion: 1,
      catalog: "aiagent.basic.v1",
      surfaceId: "bound-d16",
      revision: 1,
      root: "d0",
      fallbackText: "ok",
      actions: [],
      nodes: nodesD16,
    }).valid,
    true,
  );

  const groups = ["g0", "g1", "g2", "g3"];
  const nodes256 = [{ id: "root", kind: "Column", children: groups }];
  let leafIdx = 0;
  groups.forEach((gid, gi) => {
    const count = gi < 3 ? 63 : 62;
    const cids = Array.from({ length: count }, (_, j) => `l${leafIdx + j}`);
    leafIdx += count;
    nodes256.push({ id: gid, kind: "Column", children: cids });
    for (const cid of cids) {
      nodes256.push({ id: cid, kind: "Text", props: { text: "x" } });
    }
  });
  assert.equal(nodes256.length, MAX_NODES);
  assert.equal(
    validateSurface({
      schemaVersion: 1,
      catalog: "aiagent.basic.v1",
      surfaceId: "bound-256",
      revision: 1,
      root: "root",
      fallbackText: "ok",
      actions: [],
      nodes: nodes256,
    }).valid,
    true,
  );

  const c64 = Array.from({ length: MAX_CHILDREN_PER_NODE }, (_, i) => `c${i}`);
  assert.equal(
    validateSurface({
      schemaVersion: 1,
      catalog: "aiagent.basic.v1",
      surfaceId: "bound-c64",
      revision: 1,
      root: "root",
      fallbackText: "ok",
      actions: [],
      nodes: [{ id: "root", kind: "Column", children: c64 }, ...c64.map((id) => ({ id, kind: "Text", props: { text: "x" } }))],
    }).valid,
    true,
  );

  assert.equal(
    validateSurface({
      schemaVersion: 1,
      catalog: "aiagent.basic.v1",
      surfaceId: "bound-str8k",
      revision: 1,
      root: "r",
      fallbackText: "ok",
      actions: [],
      nodes: [{ id: "r", kind: "Text", props: { text: "a".repeat(MAX_STRING_BYTES_UTF8) } }],
    }).valid,
    true,
  );

  assert.equal(
    validateSurface({
      schemaVersion: 1,
      catalog: "aiagent.basic.v1",
      surfaceId: "bound-rows500",
      revision: 1,
      root: "r",
      fallbackText: "ok",
      actions: [],
      nodes: [
        {
          id: "r",
          kind: "Table",
          props: {
            columns: [{ key: "c", label: "C" }],
            rows: Array.from({ length: MAX_TABLE_ROWS }, (_, i) => ({ c: i })),
          },
        },
      ],
    }).valid,
    true,
  );

  assert.equal(
    validateSurface({
      schemaVersion: 1,
      catalog: "aiagent.basic.v1",
      surfaceId: "bound-pts1000",
      revision: 1,
      root: "r",
      fallbackText: "ok",
      actions: [],
      nodes: [
        {
          id: "r",
          kind: "Chart",
          props: {
            chartType: "line",
            series: [{ name: "s", points: Array.from({ length: MAX_CHART_POINTS }, (_, i) => ({ x: i, y: i })) }],
          },
        },
      ],
    }).valid,
    true,
  );
  passedTests++;
}

// 5. Valid themes
{
  const themesDoc = loadJson(path.join(IR_FIXTURES, "valid_themes.json"));
  assert.equal(themesDoc.themes.length, 4);
  for (const theme of themesDoc.themes) {
    const res = validateTheme(theme);
    assert.equal(res.valid, true, `theme ${theme.id} failed: ${res.rejectCode} ${res.message}`);
    assert.ok(contrastRatio(theme.colors.text, theme.colors.background) >= 4.5);
  }
  passedTests++;
}

// 6. Action intent validation
{
  for (const kind of ALLOWED_ACTION_KINDS) {
    const res = validateActionIntent({
      surfaceId: "surface-usage-dashboard-v1",
      revision: 1,
      actionId: "act-1",
      kind,
      idempotencyKey: "idem-01940000-0001",
      payload: { selected: "7d" },
    });
    assert.equal(res.valid, true, `action intent ${kind} failed: ${res.rejectCode} ${res.message}`);
  }
  passedTests++;
}

// 7. Adversarial parity corpus
let adversarialCount = 0;
{
  const corpus = loadJson(path.join(IR_FIXTURES, "adversarial_cases.json"));
  assert.ok(corpus.cases.length >= 35);

  for (const c of corpus.cases) {
    const expectedCode = c.expectedRejectCode;
    assert.ok(expectedCode in RejectCode, `unknown RejectCode in fixture: ${expectedCode}`);

    if (c.inputMode === "raw_json_list") {
      for (let i = 0; i < c.rawJsonPayloads.length; i++) {
        const res = validateSurface(c.rawJsonPayloads[i]);
        assert.equal(res.valid, false, `${c.caseId}[${i}] unexpectedly passed`);
        assert.equal(res.rejectCode, expectedCode, `${c.caseId}[${i}] got ${res.rejectCode}, expected ${expectedCode}`);
        adversarialCount++;
      }
    } else if (c.inputMode === "generator") {
      const { input, mode } = buildGeneratedCase(c.generatorSpec);
      if (mode === "raw") {
        assert.ok(Buffer.byteLength(input, "utf8") > MAX_SNAPSHOT_BYTES_UTF8);
      }
      const res = validateSurface(input);
      assert.equal(res.valid, false, `${c.caseId} unexpectedly passed`);
      assert.equal(res.rejectCode, expectedCode, `${c.caseId} got ${res.rejectCode}, expected ${expectedCode}`);
      adversarialCount++;
    } else if (c.inputMode === "object") {
      let res;
      if (c.target === "surface") res = validateSurface(c.input);
      else if (c.target === "theme") res = validateTheme(c.input);
      else if (c.target === "action_intent") res = validateActionIntent(c.input);
      else throw new Error(`Unknown target ${c.target}`);
      assert.equal(res.valid, false, `${c.caseId} unexpectedly passed`);
      assert.equal(res.rejectCode, expectedCode, `${c.caseId} got ${res.rejectCode}, expected ${expectedCode}`);
      adversarialCount++;
    } else {
      throw new Error(`Unknown inputMode ${c.inputMode}`);
    }
  }

  const bigDmRaw = JSON.stringify(
    buildGeneratedCase({ kind: "oversized_data_model", targetUtf8Bytes: MAX_DATA_MODEL_BYTES_UTF8 + 1 }).input,
  );
  assert.equal(validateSurface(bigDmRaw).rejectCode, RejectCode.PAYLOAD_TOO_LARGE);
  passedTests++;
}

// 8. Stream patch cases & rollback
{
  const doc = loadJson(path.join(IR_FIXTURES, "stream_patch_cases.json"));
  for (const scenario of doc.scenarios) {
    const q = new SurfaceUpdateQueue();
    scenario.steps.forEach((step, idx) => {
      const res = q.applyFrame(step.frame);
      const expectedAccept = step.expectedDecision === "ACCEPT";
      assert.equal(res.accepted, expectedAccept, `${scenario.scenarioId} step ${idx}: ${res.rejectCode} ${res.message}`);
      assert.equal(res.revision, step.expectedRevision, `${scenario.scenarioId} step ${idx} rev mismatch`);
      assert.equal(res.lastSeq, step.expectedLastSeq, `${scenario.scenarioId} step ${idx} seq mismatch`);
      if (!expectedAccept) {
        assert.equal(res.rejectCode, step.expectedRejectCode, `${scenario.scenarioId} step ${idx} code mismatch`);
      }
      if ("expectedNeedsResync" in step) {
        assert.equal(res.needsResync, step.expectedNeedsResync);
      }
    });
  }
  passedTests++;
}

// 9. SurfaceUpdateQueue bounds & coalescing
{
  const makeSnap = (surfaceId, seq, rev) => ({
    kind: "snapshot",
    surfaceId,
    seq,
    revision: rev,
    surface: {
      schemaVersion: 1,
      catalog: "aiagent.basic.v1",
      surfaceId,
      revision: rev,
      root: "r",
      fallbackText: `rev ${rev}`,
      actions: [],
      nodes: [{ id: "r", kind: "Text", props: { text: `v${rev}` } }],
    },
  });

  const q = new SurfaceUpdateQueue();
  for (let i = 0; i < MAX_ACTIVE_SURFACES; i++) {
    const r = q.enqueue(makeSnap(`surf-${i}`, 1, 1));
    assert.equal(r.ok, true);
  }
  const r17 = q.enqueue(makeSnap("surf-16", 1, 1));
  assert.equal(r17.ok, false);
  assert.equal(r17.rejectCode, RejectCode.MAX_ACTIVE_SURFACES_EXCEEDED);

  const qCoal = new SurfaceUpdateQueue();
  for (let s = 1; s < 50; s++) {
    assert.equal(qCoal.enqueue(makeSnap("surf-hot", s, s)).ok, true);
  }
  assert.equal(qCoal.queuedCount(), 1);
  assert.equal(qCoal.coalescedCount, 48);
  const drained = qCoal.drain(1000);
  assert.equal(drained.length, 1);
  assert.equal(drained[0].accepted, true);
  assert.equal(drained[0].revision, 49);

  const qCap = new SurfaceUpdateQueue();
  qCap.applyFrame(makeSnap("surf-0", 1, 1));
  for (let i = 0; i < MAX_GLOBAL_QUEUED_UPDATES; i++) {
    const res = qCap.enqueue({
      kind: "patch",
      surfaceId: "surf-0",
      seq: i + 2,
      baseRevision: i + 1,
      revision: i + 2,
      ops: [{ op: "set_fallback_text", fallbackText: `r${i + 2}` }],
    });
    assert.equal(res.ok, true);
  }
  const res33 = qCap.enqueue({
    kind: "patch",
    surfaceId: "surf-0",
    seq: 34,
    baseRevision: 33,
    revision: 34,
    ops: [{ op: "set_fallback_text", fallbackText: "overflow" }],
  });
  assert.equal(res33.ok, false);
  assert.equal(res33.rejectCode, RejectCode.QUEUE_OVERFLOW);

  const qPace = new SurfaceUpdateQueue();
  qPace.applyFrame(makeSnap("s1", 1, 1));
  for (const seq of [2, 3]) {
    qPace.enqueue({
      kind: "patch",
      surfaceId: "s1",
      seq,
      baseRevision: seq - 1,
      revision: seq,
      ops: [{ op: "set_fallback_text", fallbackText: `r${seq}` }],
    });
  }
  const p1 = qPace.drain(1000);
  assert.equal(p1.length, 1);
  assert.equal(p1[0].revision, 2);
  assert.equal(qPace.drain(1050).length, 0);
  const p3 = qPace.drain(1100);
  assert.equal(p3.length, 1);
  assert.equal(p3[0].revision, 3);

  const qAgg = new SurfaceUpdateQueue();
  for (let i = 0; i < 16; i++) {
    qAgg.enqueue(makeSnap(`a-${i}`, 1, 1));
  }
  assert.equal(qAgg.drain(1000).length, 16);
  for (let i = 0; i < 16; i++) {
    qAgg.enqueue(makeSnap(`a-${i}`, 2, 2));
  }
  assert.equal(qAgg.drain(1100).length, 14);
  assert.equal(qAgg.queuedCount(), 2);
  assert.equal(qAgg.drain(2000).length, 2);
  assert.equal(qAgg.getLastValidSurface("a-0")?.revision, 2);
  passedTests++;
}

console.log(
  `PASS TS validator parity: groups=${passedTests} adversarialAssertions=${adversarialCount}`,
);
