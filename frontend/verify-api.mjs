import fs from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";
import ts from "typescript";
import { randomFillSync } from "node:crypto";

// Match the existing verify-resources/verify-flows setup: no new test framework.
const compiled = ts.transpileModule(fs.readFileSync("src/api.ts", "utf8"), {
  compilerOptions: {
    module: ts.ModuleKind.CommonJS,
    target: ts.ScriptTarget.ES2022,
  },
}).outputText;
let response;
let calls = [];
const context = {
  exports: {},
  crypto: { getRandomValues: (bytes) => randomFillSync(bytes) },
  URLSearchParams,
  fetch: async (url, options) => {
    calls.push({ url, options });
    return typeof response === "function" ? response(url, options) : response;
  },
};
vm.runInNewContext(compiled, context);
const api = context.exports;
const dataset = {
  id: "data/a &b",
  revision: "sha256:" + "a".repeat(64),
  split: "test",
  subset: "",
};
const component = {
  id: "agents/plain",
  version: "1.0.0",
  digest: "sha256:" + "b".repeat(64),
};
const plain = (value) => JSON.parse(JSON.stringify(value));
function reply(data, status = 200, type = "application/json; charset=utf-8") {
  response = {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => type },
    json: async () => data,
  };
  calls = [];
}
const tests = [];
const test = (name, action) => tests.push({ name, action });

test("training validation is authenticated, read-only and checks its receipt", async () => {
  api.setManagementToken("personal-test-token");
  const body = {run:{purpose:"training"},trainer:{uenv:{validation_run:{purpose:"training"}}},mode:"sync"};
  reply({valid:true});
  await api.validateTraining(body);
  assert.equal(calls[0].url, "/api/trainings/validate");
  assert.equal(calls[0].options.headers.Authorization, "Bearer personal-test-token");
  assert.equal(calls[0].options.headers["Idempotency-Key"], undefined);
  assert.deepEqual(JSON.parse(calls[0].options.body), body);
  reply({valid:false});
  await assert.rejects(api.validateTraining(body));
  reply({error:"TRAIN_VALIDATION_OVERLAP"},400);
  await assert.rejects(api.validateTraining(body), error => error.message.includes("重叠"));
  api.setManagementToken("");
});

test("dataset queries encode identifiers and preserve the server cursor", async () => {
  reply({ datasets: [{ dataset, sample_count: 5 }], next_offset: 3 });
  const signal = new AbortController().signal;
  const page = await api.listDatasets("a & b/#", 2, 1, signal);
  const url = new URL(calls[0].url, "https://console.invalid");
  assert.equal(url.searchParams.get("search"), "a & b/#");
  assert.equal(url.searchParams.get("offset"), "2");
  assert.equal(calls[0].options.signal, signal);
  assert.equal(calls[0].options.cache, "no-store");
  assert.equal(calls[0].options.credentials, "same-origin");
  assert.equal(page.next_offset, 3);
  assert.deepEqual(plain(page.datasets[0].dataset), dataset);
});
test("a successful empty page is different from a failed request", async () => {
  reply({ datasets: [] });
  assert.equal((await api.listDatasets("")).datasets.length, 0);
  reply({ error: "SECRET_VALUE" }, 503);
  await assert.rejects(
    api.listDatasets(""),
    (error) => error.status === 503 && !error.message.includes("SECRET_VALUE"),
  );
  assert.equal(calls.length, 1, "no implicit retries");
});
test("an HTML proxy response or malformed JSON is not treated as an empty page", async () => {
  reply("<html>frontend</html>", 200, "text/html");
  await assert.rejects(api.listDatasets(""), (error) => error.status === 502);
  reply(null);
  response.json = async () => {
    throw new SyntaxError("invalid");
  };
  await assert.rejects(api.listDatasets(""), (error) => error.status === 502);
});
test("unsafe counts, duplicate identities and invalid cursors are rejected", async () => {
  for (const page of [
    { datasets: [{ dataset, sample_count: -1 }] },
    { datasets: [{ dataset, sample_count: Number.MAX_SAFE_INTEGER + 1 }] },
    { datasets: [{ dataset, sample_count: 1 }], next_offset: 0 },
    { datasets: [], next_offset: 1 },
    {
      datasets: [
        { dataset, sample_count: 1 },
        { dataset, sample_count: 1 },
      ],
    },
  ]) {
    reply(page);
    await assert.rejects(api.listDatasets(""), (error) => error.status === 502);
  }
});
test("invalid pagination is rejected before any network request", async () => {
  reply({ datasets: [] });
  await assert.rejects(
    api.listDatasets("", -1),
    (error) => error.status === 400,
  );
  await assert.rejects(
    api.listDatasets("", 0, 101),
    (error) => error.status === 400,
  );
  assert.equal(calls.length, 0);
});
test("public sample identity is fixed and private material is never accepted", async () => {
  const row = {
    task: {
      dataset,
      sample_id: "s1",
      input: { schema_ref: "example", data: { question: "2+2" } },
    },
  };
  reply([row]);
  assert.deepEqual(plain(await api.getSamples(dataset)), [row]);
  assert.deepEqual(JSON.parse(calls[0].options.body).dataset, dataset);
  reply([{ ...row, private_data: { answer: "secret" } }]);
  await assert.rejects(
    api.getSamples(dataset),
    (error) => error.status === 502,
  );
  reply([{ task: { ...row.task, dataset: { ...dataset, split: "train" } } }]);
  await assert.rejects(
    api.getSamples(dataset),
    (error) => error.status === 502,
  );
});
test("dataset manifests must preserve the selected data identity and pinned code", async () => {
  reply({ dataset, dataset_package: component });
  assert.deepEqual(
    plain(await api.getDatasetManifest(dataset)).dataset,
    dataset,
  );
  reply({
    dataset: { ...dataset, revision: "other" },
    dataset_package: component,
  });
  await assert.rejects(
    api.getDatasetManifest(dataset),
    (error) => error.status === 502,
  );
});
test("package queries preserve the requested ID without inventing a catalog", async () => {
  reply({
    releases: [
      { id: component.id, version: component.version, roles: ["agent"] },
    ],
  });
  const page = await api.listPackageReleases(component.id);
  assert.equal(page.releases[0].id, component.id);
  assert.equal(
    new URL(calls[0].url, "https://console.invalid").searchParams.get("kind"),
    "package",
  );
  reply({ releases: [{ id: "other", version: "1" }] });
  await assert.rejects(
    api.listPackageReleases(component.id),
    (error) => error.status === 502,
  );
});
const worker = {
  registration: {
    worker_id: "w1",
    endpoint: "http://worker:19110",
    capacity: 2,
    capabilities: [],
    components: [component],
    datasets: [],
    resource_capacity: {
      cpu_cores: 1,
      memory_bytes: 1024,
      disk_bytes: 1024,
      process_limit: 16,
    },
  },
  state: "missing_heartbeat",
  seen_at_ms: 0,
  draining: false,
  ready: false,
  reservations: [],
};
test("missing heartbeats are not converted to a fictitious zero load", async () => {
  reply([worker]);
  const result = await api.getWorkers();
  assert.equal(result[0].heartbeat, undefined);
  assert.equal(result[0].ready, false);
  assert.deepEqual(plain(result[0].registration.components), [component]);
});
test("worker readiness does not imply free slots", async () => {
  reply([
    {
      ...worker,
      state: "ready",
      ready: true,
      heartbeat: {
        worker_id: "w1",
        timestamp_ms: 9,
        available_slots: 0,
        preparation_ready: true,
        draining: false,
        active_leases: [],
      },
    },
  ]);
  const [result] = await api.getWorkers();
  assert.equal(result.ready, true);
  assert.equal(result.heartbeat.available_slots, 0);
});
test("duplicate workers and inconsistent heartbeat identity/capacity are rejected", async () => {
  reply([worker, worker]);
  await assert.rejects(api.getWorkers(), (error) => error.status === 502);
  for (const heartbeat of [
    {
      worker_id: "other",
      timestamp_ms: 9,
      available_slots: 0,
      preparation_ready: true,
      draining: false,
      active_leases: [],
    },
    {
      worker_id: "w1",
      timestamp_ms: 9,
      available_slots: 3,
      preparation_ready: true,
      draining: false,
      active_leases: [],
    },
  ]) {
    reply([{ ...worker, heartbeat }]);
    await assert.rejects(api.getWorkers(), (error) => error.status === 502);
  }
});
test("aborts propagate unchanged without a retry or fallback", async () => {
  const cancelled = new DOMException("aborted", "AbortError");
  response = () => {
    throw cancelled;
  };
  calls = [];
  await assert.rejects(
    api.getWorkers(new AbortController().signal),
    (error) => error === cancelled,
  );
  assert.equal(calls.length, 1);
});
const runStatus = {
  run_id: "run/a &b",
  cancellation_requested: false,
  counts: [
    { state: "queued", episode_count: 1 },
    { state: "completed", episode_count: 2 },
    { state: "timeout", episode_count: 1 },
  ],
};
const accepted = {
  id: "request-id-001",
  name: "Test",
  state: "accepted",
  created_at_ms: 12,
  run_id: runStatus.run_id,
  receipt: { batch_id: "batch-id", episode_ids: ["episode-1"] },
};
test("run progress includes timeout and cancellation never fabricates a terminal state", () => {
  const progress = api.runProgress(api.readRunStatus(runStatus));
  assert.equal(progress.total, 4);
  assert.equal(progress.ended, 3);
  assert.equal(progress.state, "queued");
  assert.equal(
    api.runProgress({ ...runStatus, cancellation_requested: true }).state,
    "cancel_requested",
  );
  assert.equal(
    api.runProgress({
      ...runStatus,
      counts: [{ state: "timeout", episode_count: 1 }],
    }).state,
    "timeout",
  );
  for (const counts of [
    [{ state: "invented", episode_count: 1 }],
    [{ state: "queued", episode_count: -1 }],
    [
      { state: "queued", episode_count: 1 },
      { state: "queued", episode_count: 2 },
    ],
  ]) {
    assert.throws(
      () => api.readRunStatus({ ...runStatus, counts }),
      (error) => error.status === 502,
    );
  }
});
test("run lists and details validate real identities and paginate without guessing metadata", async () => {
  reply({ runs: [runStatus], next_offset: 1 });
  assert.equal((await api.listRuns(0, 1)).next_offset, 1);
  reply(runStatus);
  assert.equal((await api.getRun(runStatus.run_id)).run_id, runStatus.run_id);
  assert.ok(calls[0].url.includes("run%2Fa%20%26b"));
  reply({ ...runStatus, run_id: "another" });
  await assert.rejects(
    api.getRun(runStatus.run_id),
    (error) => error.status === 502,
  );
  reply({ run_spec: { run_id: "another" } });
  await assert.rejects(
    api.getRunConfiguration(runStatus.run_id),
    (error) => error.status === 502,
  );
  reply({run_spec:{run_id:runStatus.run_id},can_cancel:false});
  assert.equal((await api.getRunConfiguration(runStatus.run_id)).can_cancel,false);
  reply({run_spec:{run_id:runStatus.run_id},can_cancel:"true"});
  await assert.rejects(api.getRunConfiguration(runStatus.run_id),error=>error.status===502);
});
test("pause and resume states remain unfinished and readable through the run API", async () => {
  for (const state of ["pause_requested", "paused", "resuming"]) {
    const status = {...runStatus, counts:[{state, episode_count:2}, {state:"completed",episode_count:1}]};
    reply(status);
    const progress = api.runProgress(await api.getRun(runStatus.run_id));
    assert.deepEqual(plain(progress), {total:3,active:2,ended:1,state});
    assert.equal(api.runProgress({...status,cancellation_requested:true}).state,"cancel_requested");
  }
  const priority = ["cancel_requested", "pause_requested", "dispatched", "resuming", "queued", "paused"];
  for (let index=0;index<priority.length;index++) {
    const status = {...runStatus, counts:priority.slice(index).map(state=>({state,episode_count:1}))};
    assert.equal(api.runProgress(api.readRunStatus(status)).state,priority[index]);
    assert.equal(api.runProgress(status).ended,0);
  }
});
test("submission sends the same idempotency key and full original public configuration once", async () => {
  const run = { purpose: "evaluation", dataset };
  reply(accepted, 202);
  const actual = await api.submitRun(run, "Test", accepted.id);
  assert.equal(actual.run_id, runStatus.run_id);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].options.headers["Idempotency-Key"], accepted.id);
  assert.deepEqual(JSON.parse(calls[0].options.body), { run, name: "Test" });
  reply({ ...accepted, id: "wrong-request" });
  await assert.rejects(
    api.getSubmission(accepted.id),
    (error) => error.status === 502,
  );
});
test("accepted management requires a run ID; any Server batch receipt is validated independently", async () => {
  for (const value of [
    { ...accepted, run_id: undefined },
    {
      ...accepted,
      receipt: { batch_id: "batch", episode_ids: ["duplicate", "duplicate"] },
    },
  ]) {
    reply(value);
    await assert.rejects(
      api.getSubmission(accepted.id),
      (error) => error.status === 502,
    );
  }
  reply({
    ...accepted,
    receipt: undefined,
    state: "unknown",
    error: "DEADLINE_EXCEEDED",
  });
  assert.equal((await api.retrySubmission(accepted.id)).state, "unknown");
  assert.ok(calls[0].url.endsWith("/retry"));
  assert.equal(calls[0].options.body, "{}");
});
test("cancellation requires accepted=true and does not rewrite run status", async () => {
  reply({ accepted: false });
  await assert.rejects(
    api.cancelRun(runStatus.run_id),
    (error) => error.status === 409,
  );
  reply({ accepted: true });
  await api.cancelRun(runStatus.run_id);
  assert.equal(calls.length, 1);
  assert.ok(calls[0].url.endsWith("/cancel"));
});
const episode = {
  run_id: runStatus.run_id,
  episode_id: "episode/a",
  attempt_id: 1,
  dataset,
  sample_id: "sample-1",
  execution_status: "timeout",
  finished_at_ms: 123,
  usage: {},
  cleanup_status: "completed",
};
test("result cursors are strictly increasing and preserve unscored results", async () => {
  reply([{ sequence: 5, result: episode }]);
  const events = await api.getResults(
    runStatus.run_id,
    4,
    20,
    undefined,
    episode.episode_id,
  );
  assert.equal(events[0].result.score, undefined);
  assert.deepEqual(plain(events[0].result.document), episode);
  assert.ok(calls[0].url.includes("episode_id=episode%2Fa"));
  for (const values of [
    [{ sequence: 4, result: episode }],
    [
      { sequence: 6, result: episode },
      { sequence: 5, result: episode },
    ],
    [{ sequence: 5, result: { ...episode, run_id: "wrong" } }],
    ...["pause_requested", "paused", "resuming"].map(execution_status =>
      [{sequence:5,result:{...episode,execution_status}}]),
  ]) {
    reply(values);
    await assert.rejects(
      api.getResults(runStatus.run_id, 4),
      (error) => error.status === 502,
    );
  }
});
test("trajectory retrieval sends the complete result and verifies attempt identity", async () => {
  const result = { ...episode, trajectory_ref: { uri: "uenv-file://x" } };
  reply([{ sequence: 1, result }]);
  const item = (await api.getResults(runStatus.run_id))[0].result;
  reply({
    manifest: {
      run_id: result.run_id,
      episode_id: result.episode_id,
      attempt_id: 1,
    },
    events: [],
  });
  await api.getTrajectory(item);
  assert.deepEqual(JSON.parse(calls[0].options.body), { result });
  reply({
    manifest: {
      run_id: result.run_id,
      episode_id: result.episode_id,
      attempt_id: 2,
    },
    events: [],
  });
  await assert.rejects(
    api.getTrajectory(item),
    (error) => error.status === 502,
  );
});
test("package manifests retain the selected version and refuse identity changes", async () => {
  reply({
    component,
    manifest: { id: component.id, entrypoints: { agent: "agents:run" } },
  });
  assert.equal(
    (await api.getPackage({ id: component.id, version: component.version }))
      .component.digest,
    component.digest,
  );
  reply({ component: { ...component, version: "other" }, manifest: {} });
  await assert.rejects(
    api.getPackage({ id: component.id, version: component.version }),
    (error) => error.status === 502,
  );
});
test("export keeps partial-failure metadata instead of reporting universal success", async () => {
  const blob = new Blob(["zip"]);
  response = {
    ok: true,
    status: 200,
    headers: {
      get: (name) => (name === "Content-Type" ? "application/zip" : "true"),
    },
    blob: async () => blob,
  };
  const result = await api.exportRun(runStatus.run_id, true);
  assert.equal(result.partial, true);
  assert.equal(result.blob, blob);
  reply({}, 507);
  await assert.rejects(
    api.exportRun(runStatus.run_id, false),
    (error) => error.status === 507,
  );
});

const operation = (kind, result, state = "succeeded") => ({
  id: "operation-abc",
  kind,
  state,
  stage: "finished",
  created_at_ms: 1,
  updated_at_ms: 2,
  ...(result === undefined ? {} : { result }),
});
test("management writes carry in-memory authorization and a fixed request identity", async () => {
  api.setManagementToken("token-for-test-only");
  reply(
    operation("package_publish", { component, role: "agent", published: true }),
  );
  const result = await api.publishPackage(
    { role: "agent", files: { "agent.py": "original" } },
    "operation-abc",
  );
  assert.equal(result.state, "succeeded");
  assert.equal(
    calls[0].options.headers.Authorization,
    "Bearer token-for-test-only",
  );
  assert.equal(calls[0].options.headers["Idempotency-Key"], "operation-abc");
  assert.equal(JSON.parse(calls[0].options.body).files["agent.py"], "original");
  api.setManagementToken("");
});
test("a write cannot accept another operation kind or identity", async () => {
  reply(operation("training", undefined, "running"));
  await assert.rejects(
    api.publishPackage({ role: "agent", files: {} }, "operation-abc"),
  );
  reply({
    ...operation("package_publish", {
      component,
      role: "agent",
      published: true,
    }),
    id: "other-operation",
  });
  await assert.rejects(
    api.publishPackage({ role: "agent", files: {} }, "operation-abc"),
  );
});
test("worker delivery distinguishes partial failure from success and rejects empty reports", () => {
  const workers = [{ worker_id: "one", state: "failed", error: "CONFLICT" }];
  assert.throws(() =>
    api.readOperation(operation("resource_enable", { workers })),
  );
  assert.throws(() =>
    api.readOperation(operation("resource_enable", { workers: [] })),
  );
  const result = api.readOperation(
    operation("resource_enable", { workers }, "partial_failed"),
  );
  assert.equal(result.result.workers[0].error, "CONFLICT");
});
test("published data must contain distinct fixed partitions", () => {
  assert.throws(() =>
    api.readOperation(
      operation("dataset_publish", { component, datasets: [dataset, dataset] }),
    ),
  );
  assert.throws(() =>
    api.readOperation(
      operation("dataset_publish", { component, datasets: [] }),
    ),
  );
  assert.deepEqual(
    plain(
      api.readOperation(
        operation("dataset_publish", { component, datasets: [dataset] }),
      ).result.datasets,
    ),
    [dataset],
  );
});
test("package source identity is pinned and does not fall back to a template", async () => {
  reply({ component, files: { "agent.py": "source" } });
  assert.equal((await api.getPackageSource(component))["agent.py"], "source");
  reply({
    component: { ...component, digest: "sha256:" + "c".repeat(64) },
    files: {},
  });
  await assert.rejects(api.getPackageSource(component));
});
test("package discovery paginates across ids without guessing roles from names", async () => {
  reply({
    releases: [
      { id: "unusual-name", version: "1", entrypoints: { agent: "x:Y" } },
    ],
    next_offset: 1,
  });
  const page = await api.listPackages("agent", "%", 0, 1);
  assert.equal(page.releases[0].id, "unusual-name");
  const url = new URL(calls[0].url, "https://console.invalid");
  assert.equal(url.searchParams.get("role"), "agent");
  assert.equal(url.searchParams.get("search"), "%");
});
test("operation pages reject duplicated identities and impossible cursors", async () => {
  const value = operation("training", undefined, "running");
  reply({ operations: [value, value] });
  await assert.rejects(api.listOperations());
  reply({ operations: [value], next_offset: 0 });
  await assert.rejects(api.listOperations());
});
test("Ray execution state is separate from training submission success", async () => {
  const job = {
    submission_id: "operation-abc",
    state: "RUNNING",
    start_time_ms: 1,
    end_time_ms: null,
  };
  reply({
    operation: operation("training", job),
    name: "actual",
    mode: "sync",
    run: { purpose: "training" },
    trainer: {},
    job,
  });
  const result = await api.getTraining("operation-abc");
  assert.equal(result.operation.state, "succeeded");
  assert.equal(result.job.state, "RUNNING");
});
test("Worker pages preserve global summaries and forward server-side filters", async () => {
  reply({
    workers: [],
    matched_count: 0,
    online_workers: 25,
    offline_workers: 20,
    ready_capacity: 40,
    total_workers: 50,
    ready_workers: 20,
    missing_heartbeat: 5,
    capacity: 100,
  });
  const page = await api.getWorkerPage("selected", "ready", 0, 20);
  assert.equal(page.total_workers, 50);
  assert.equal(page.ready_capacity, 40);
  assert.equal(page.offline_workers, 20);
  assert.equal(page.workers.length, 0);
  const url = new URL(calls[0].url, "https://console.invalid");
  assert.equal(url.pathname, "/api/workers/page");
  assert.equal(url.searchParams.get("state"), "ready");
  reply({
    workers: [],
    matched_count: 10,
    online_workers: 0,
    offline_workers: 5,
    ready_capacity: 0,
    total_workers: 5,
    ready_workers: 0,
    missing_heartbeat: 0,
    capacity: 10,
  });
  await assert.rejects(api.getWorkerPage());
  reply({
    workers: [],
    matched_count: 0,
    online_workers: 0,
    offline_workers: 0,
    ready_capacity: 0,
    total_workers: 0,
    ready_workers: 0,
    missing_heartbeat: 0,
    capacity: 0,
    next_offset: 1,
  });
  await assert.rejects(api.getWorkerPage());
});

test("metric continuation uses explicit byte-budget pagination", async () => {
  reply({
    records: [{ step: 1, data: {} }],
    next_offset: 100,
    reset: false,
    has_more: true,
  });
  assert.equal(
    (await api.getTrainingOutput("train", "metrics")).has_more,
    true,
  );
  reply({ records: [], next_offset: 100, reset: false, has_more: true });
  await assert.rejects(api.getTrainingOutput("train", "metrics", 100));
  reply({ records: [], next_offset: 0, reset: false });
  await assert.rejects(
    api.getTrainingOutput("train", "metrics"),
    "missing continuation contract is not EOF",
  );
  const cursors = [],
    steps = [];
  await api.readTrainingMetrics(
    "train",
    0,
    new AbortController().signal,
    (page) => {
      steps.push(...page.records.map((r) => r.step));
    },
    async (_id, _kind, offset) => {
      cursors.push(offset);
      return {
        records: [{ step: offset ? 40 : 18, data: {} }],
        next_offset: offset ? 200 : 100,
        reset: false,
        has_more: !offset,
      };
    },
  );
  assert.deepEqual(cursors, [0, 100]);
  assert.deepEqual(steps, [18, 40]);
});

test("training separates submitted config from saved execution recipe", async () => {
  reply({
    operation: operation("training", undefined, "running"),
    name: "actual",
    mode: "sync",
    run: {},
    trainer: {},
    execution_config: {
      source: "saved_launch_recipe",
      trainer: { algorithm: { adv_estimator: "grpo" } },
    },
  });
  const value = await api.getTraining("operation-abc");
  assert.equal(value.trainer.algorithm, undefined);
  assert.equal(value.execution_config.trainer.algorithm.adv_estimator, "grpo");
});

test("catalog reads one complete page and rejects duplicate identities or mixed records", async () => {
  const item = {record:{target:{kind:"run",id:"run-1"},run:{name:"Test",datasets:[dataset],dataset_package:component,
    purpose:"evaluation",planned_episodes:10}},purpose:"evaluation",state:"completed",phase:"ended",termination_reason:"completed",
    accepted:10,ended:10,results:{scored:10,judged:10,passed:8,score_errors:0,trajectories:10},sampling_runs:0,stale:false};
  reply({items:[item],total:1001,next_offset:1});
  const page=await api.listCatalog({offset:0,limit:1,sort:"newest",search:"a & b"});
  assert.equal(calls.length,1);
  assert.equal(page.items[0].results.passed,8);
  assert.equal(new URL(calls[0].url,"https://console.invalid").searchParams.get("search"),"a & b");
  reply({items:[item,item],total:2});
  await assert.rejects(()=>api.listCatalog({offset:0,limit:2,sort:"newest"}));
  reply({items:[{...item,record:{...item.record,training:{}}}],total:1});
  await assert.rejects(()=>api.listCatalog({offset:0,limit:1,sort:"newest"}));
  reply({items:[{...item,termination_reason:undefined}],total:1});
  await assert.rejects(()=>api.listCatalog({offset:0,limit:1,sort:"newest"}));
  for (const state of ["pause_requested", "paused", "resuming"]) {
    const paused = {...item,state,phase:state,ended:3,termination_reason:undefined};
    reply({items:[paused],total:1});
    const page = await api.listCatalog({offset:0,limit:1,state});
    assert.equal(page.items[0].state,state);
    assert.equal(page.items[0].phase,state);
    assert.equal(page.items[0].ended,3);
    assert.equal(new URL(calls[0].url,"https://console.invalid").searchParams.get("state"),state);
    reply({items:[{...paused,termination_reason:"completed"}],total:1});
    await assert.rejects(()=>api.listCatalog({offset:0,limit:1,state}));
  }
});


test("offline Worker state stays authoritative despite its last draining heartbeat", async () => {
  reply([{...worker, state:"offline",ready:false,draining:true}]);
  const [result]=await api.getWorkers();
  assert.equal(result.state,"offline");
  assert.equal(result.draining,true);
  reply([{...worker,state:"invented"}]);
  await assert.rejects(api.getWorkers());
});

test("dataset directory preserves data identity and validates publication completeness", async () => {
  reply({datasets:[{id:dataset.id,version_count:2}]});
  assert.equal((await api.listDatasetCatalog("sample",0)).datasets[0].id,dataset.id);
  assert.equal(calls.length,1);assert.ok(calls[0].url.startsWith("/api/datasets/catalog?"));
  const version={id:dataset.id,revision:dataset.revision,dataset_package:component,publication_status:"complete",expected_partitions:1,partitions:[{dataset,sample_count:3}]};
  reply({versions:[version]});
  assert.equal((await api.listDatasetVersions(dataset.id)).versions[0].dataset_package.id,component.id);
  for(const row of [{...version,id:"wrong"},{...version,expected_partitions:2},{...version,publication_status:"legacy_unknown"},{...version,partitions:[...version.partitions,...version.partitions]}]) {
    reply({versions:[row]});await assert.rejects(api.listDatasetVersions(dataset.id));
  }
  reply({versions:[{...version,publication_status:"publishing",expected_partitions:2}]});
  assert.equal((await api.listDatasetVersions(dataset.id)).versions[0].publication_status,"publishing");
  reply({datasets:[{id:dataset.id,version_count:2},{id:dataset.id,version_count:2}]});
  await assert.rejects(api.listDatasetCatalog());
});

test("package catalog aggregates identities without choosing a version", async () => {
  reply({packages:[{id:"datasets/example",version_count:3}],next_offset:1});
  assert.equal(JSON.stringify((await api.packageCatalog("dataset","example",0,1)).packages),JSON.stringify([{id:"datasets/example",version_count:3}]));
  assert.ok(calls[0].url.startsWith("/api/packages/catalog?"));
  for (const bad of [{packages:[{id:"x",version_count:0}]},{packages:[{id:"x",version_count:1},{id:"x",version_count:2}]},{packages:[{id:"x",version_count:1}],next_offset:2}]) {
    reply(bad);await assert.rejects(api.packageCatalog("dataset","",0,20));
  }
});

test("HTTP request identities use secure random bytes without randomUUID", () => {
  const ids = new Set();
  for (let i = 0; i < 1000; i++) {
    const id = api.createRequestId();
    assert.match(id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    ids.add(id);
  }
  assert.equal(ids.size, 1000);
});
test("HTTPS request identities keep native randomUUID", () => {
  const saved = context.crypto;
  context.crypto = { randomUUID: () => "native-request-identity" };
  try { assert.equal(api.createRequestId(), "native-request-identity"); }
  finally { context.crypto = saved; }
});
test("missing secure entropy fails explicitly before any request", () => {
  const saved = context.crypto, count = calls.length;
  context.crypto = {};
  try { assert.throws(() => api.createRequestId(), /安全的请求编号/); }
  finally { context.crypto = saved; }
  assert.equal(calls.length, count);
});

test("training validation codes explain the rejected configuration", async () => {
  reply({error:"HELD_OUT_VALIDATION_INPUT_REQUIRED"},400);
  await assert.rejects(api.createTraining({},"request-heldout"), error => error.status===400 && error.message.includes("验证"));
  assert.equal(calls.length,1,"no automatic training retry");
  reply({error:"TRAIN_VALIDATION_OVERLAP"},400);
  await assert.rejects(api.createTraining({},"request-overlap"), error => error.message.includes("重叠"));
});
test("training never echoes private or proxy error payloads", async () => {
  reply({error:"PRIVATE_MODEL_PAYLOAD_SECRET"},400);
  await assert.rejects(api.createTraining({},"request-private"), error => error.status===400 && !error.message.includes("PRIVATE_MODEL_PAYLOAD_SECRET"));
  reply("<html>PRIVATE_PROXY_PAYLOAD</html>",400,"text/html");
  await assert.rejects(api.createTraining({},"request-proxy"), error => !error.message.includes("PRIVATE_PROXY_PAYLOAD"));
});

test("platform identity is validated and credentials stay in the request header", async () => {
  api.setManagementToken("personal-secret");
  reply({user_id:"alice",user_name:"Alice",workspace_id:"team",workspace_name:"Research",role:"member",personal:false,token_id:"one",expires_at:123456789});
  assert.equal((await api.getIdentity()).workspace_id, "team");
  assert.equal(calls[0].options.headers.Authorization, "Bearer personal-secret");
  assert.equal(calls[0].options.body, undefined);
  reply({user_id:"alice",user_name:"Alice",workspace_id:"team",workspace_name:"Research",role:"operator",personal:false,token_id:"one",expires_at:123456789});
  await assert.rejects(api.getIdentity());
  api.setManagementToken("");
});
test("platform logout requires confirmed revocation", async () => {
  reply({revoked:true});
  await api.revokeSession();
  assert.equal(calls[0].url, "/api/session/revoke");
  assert.equal(calls[0].options.body, "{}");
  reply({revoked:false});
  await assert.rejects(api.revokeSession());
});
test("invalid platform credentials are distinguished from insufficient permissions", async () => {
  reply({}, 401);
  await assert.rejects(api.getIdentity(), error => error.status === 401 && error.message.includes("登录"));
  reply({}, 403);
  await assert.rejects(api.getIdentity(), error => error.status === 403 && error.message.includes("无权"));
});

test("Hub view is carried to original catalog and version routes", async () => {
  for (const [call, page] of [
    [() => api.listDatasetCatalog("", 0, undefined, "public"), {datasets:[]}],
    [() => api.listDatasetVersions("data", 0, undefined, "mine"), {versions:[]}],
    [() => api.packageCatalog("agent", "", 0, 20, undefined, "public"), {packages:[]}],
    [() => api.listPackageReleases("agent", 0, 20, undefined, "mine"), {releases:[]}],
  ]) {
    reply(page); await call();
    assert.match(calls[0].url, /view=(public|mine)/);
  }
});

test("storage quota requires measured usage and preserves failures", async () => {
  const value = {result_charged_bytes:7,policy:{max_result_bytes:100,max_image_bytes:200,result_retention_days:30,image_retention_days:7},image_storage:{charged_bytes:11,reserved_images:1,expired_images:0}};
  reply(value);
  assert.equal((await api.getStorageQuota()).imageBytes,11);
  assert.equal(calls[0].url,"/api/quota");
  reply({...value,image_storage:{...value.image_storage,charged_bytes:-1}});
  await assert.rejects(api.getStorageQuota());
  reply({...value,result_charged_bytes:undefined});
  await assert.rejects(api.getStorageQuota());
  reply({},503);
  await assert.rejects(api.getStorageQuota());
});

test("local training detail preserves registration independently of execution state", async () => {
  const operation = {id:"local-training",kind:"local_training",state:"succeeded",stage:"received",
    created_at_ms:1,updated_at_ms:2,result:{training_id:"local-training",training_attempt_id:"first-attempt"}};
  const detail = {operation,name:"local",mode:"sync",local_execution:true,run:{},trainer:{},
    current_attempt_id:"resumed-attempt",attempts:[]};
  for (const state of [undefined,"PENDING","RUNNING","SUCCEEDED","FAILED","STOPPED"]) {
    reply({...detail,...(state ? {job:{submission_id:operation.id,state,start_time_ms:null,end_time_ms:null}} : {})});
    const parsed = await api.getTraining(operation.id);
    assert.equal(parsed.operation.kind,"local_training");
    assert.equal(parsed.operation.state,"succeeded");
    assert.equal(parsed.operation.result.training_attempt_id,"first-attempt");
    assert.equal(parsed.current_attempt_id,"resumed-attempt");
    assert.equal(parsed.job?.state,state);
  }
  for (const result of [undefined,{training_id:"other",training_attempt_id:"first"},
    {training_id:operation.id}, {training_id:operation.id,training_attempt_id:""}]) {
    reply({...detail,operation:{...operation,result}});
    await assert.rejects(api.getTraining(operation.id));
  }
  for (const bad of [{...detail,local_execution:false},{...detail,operation:{...operation,kind:"training"}},
    {...detail,operation:{...operation,id:"other"}}]) {
    reply(bad); await assert.rejects(api.getTraining(operation.id));
  }
  reply({...detail,local_execution:false,operation:{...operation,kind:"training",result:undefined}});
  await assert.rejects(api.getTraining(operation.id));
});

for (const { name, action } of tests) {
  await action();
  console.log("PASS: " + name);
}
console.log(`${tests.length} API boundary tests passed`);
