import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
import ts from 'typescript';

// Match the existing verify-resources/verify-flows setup: no new test framework.
const compiled = ts.transpileModule(fs.readFileSync('src/api.ts', 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
let response;
let calls = [];
const context = {
  exports: {}, URLSearchParams,
  fetch: async (url, options) => { calls.push({ url, options }); return typeof response === 'function' ? response(url, options) : response; },
};
vm.runInNewContext(compiled, context);
const api = context.exports;
const dataset = { id: 'data/a &b', revision: 'sha256:' + 'a'.repeat(64), split: 'test', subset: '' };
const component = { id: 'agents/plain', version: '1.0.0', digest: 'sha256:' + 'b'.repeat(64) };
const plain = value => JSON.parse(JSON.stringify(value));
function reply(data, status = 200, type = 'application/json; charset=utf-8') {
  response = { ok: status >= 200 && status < 300, status, headers: { get: () => type }, json: async () => data };
  calls = [];
}
const tests = [];
const test = (name, action) => tests.push({ name, action });

test('dataset queries encode identifiers and preserve the server cursor', async () => {
  reply({ datasets: [{ dataset, sample_count: 5 }], next_offset: 3 });
  const signal = new AbortController().signal;
  const page = await api.listDatasets('a & b/#', 2, 1, signal);
  const url = new URL(calls[0].url, 'https://console.invalid');
  assert.equal(url.searchParams.get('search'), 'a & b/#');
  assert.equal(url.searchParams.get('offset'), '2');
  assert.equal(calls[0].options.signal, signal);
  assert.equal(calls[0].options.cache, 'no-store');
  assert.equal(calls[0].options.credentials, 'same-origin');
  assert.equal(page.next_offset, 3);
  assert.deepEqual(plain(page.datasets[0].dataset), dataset);
});
test('a successful empty page is different from a failed request', async () => {
  reply({ datasets: [] });
  assert.equal((await api.listDatasets('')).datasets.length, 0);
  reply({ error: 'SECRET_VALUE' }, 503);
  await assert.rejects(api.listDatasets(''), error => error.status === 503 && !error.message.includes('SECRET_VALUE'));
  assert.equal(calls.length, 1, 'no implicit retries');
});
test('an HTML proxy response or malformed JSON is not treated as an empty page', async () => {
  reply('<html>frontend</html>', 200, 'text/html');
  await assert.rejects(api.listDatasets(''), error => error.status === 502);
  reply(null);
  response.json = async () => { throw new SyntaxError('invalid'); };
  await assert.rejects(api.listDatasets(''), error => error.status === 502);
});
test('unsafe counts, duplicate identities and invalid cursors are rejected', async () => {
  for (const page of [
    { datasets: [{ dataset, sample_count: -1 }] },
    { datasets: [{ dataset, sample_count: Number.MAX_SAFE_INTEGER + 1 }] },
    { datasets: [{ dataset, sample_count: 1 }], next_offset: 0 },
    { datasets: [], next_offset: 1 },
    { datasets: [{ dataset, sample_count: 1 }, { dataset, sample_count: 1 }] },
  ]) {
    reply(page);
    await assert.rejects(api.listDatasets(''), error => error.status === 502);
  }
});
test('invalid pagination is rejected before any network request', async () => {
  reply({ datasets: [] });
  await assert.rejects(api.listDatasets('', -1), error => error.status === 400);
  await assert.rejects(api.listDatasets('', 0, 101), error => error.status === 400);
  assert.equal(calls.length, 0);
});
test('public sample identity is fixed and private material is never accepted', async () => {
  const row = { task: { dataset, sample_id: 's1', input: { schema_ref: 'example', data: { question: '2+2' } } } };
  reply([row]);
  assert.deepEqual(plain(await api.getSamples(dataset)), [row]);
  assert.deepEqual(JSON.parse(calls[0].options.body).dataset, dataset);
  reply([{ ...row, private_data: { answer: 'secret' } }]);
  await assert.rejects(api.getSamples(dataset), error => error.status === 502);
  reply([{ task: { ...row.task, dataset: { ...dataset, split: 'train' } } }]);
  await assert.rejects(api.getSamples(dataset), error => error.status === 502);
});
test('dataset manifests must preserve the selected data identity and pinned code', async () => {
  reply({ dataset, dataset_package: component });
  assert.deepEqual(plain(await api.getDatasetManifest(dataset)).dataset, dataset);
  reply({ dataset: { ...dataset, revision: 'other' }, dataset_package: component });
  await assert.rejects(api.getDatasetManifest(dataset), error => error.status === 502);
});
test('package queries preserve the requested ID without inventing a catalog', async () => {
  reply({ releases: [{ id: component.id, version: component.version, roles: ['agent'] }] });
  const page = await api.listPackageReleases(component.id);
  assert.equal(page.releases[0].id, component.id);
  assert.equal(new URL(calls[0].url, 'https://console.invalid').searchParams.get('kind'), 'package');
  reply({ releases: [{ id: 'other', version: '1' }] });
  await assert.rejects(api.listPackageReleases(component.id), error => error.status === 502);
});
const worker = {
  registration: { worker_id: 'w1', endpoint: 'http://worker:19110', capacity: 2,
    capabilities: [], components: [component], datasets: [],
    resource_capacity: { cpu_cores: 1, memory_bytes: 1024, disk_bytes: 1024, process_limit: 16 } },
  seen_at_ms: 10, draining: false, ready: true, reservations: [],
};
test('missing heartbeats are not converted to a fictitious zero load', async () => {
  reply([worker]);
  const result = await api.getWorkers();
  assert.equal(result[0].heartbeat, undefined);
  assert.equal(result[0].ready, true);
  assert.deepEqual(plain(result[0].registration.components), [component]);
});
test('worker readiness does not imply free slots', async () => {
  reply([{ ...worker, heartbeat: { worker_id: 'w1', timestamp_ms: 9, available_slots: 0, preparation_ready: true, draining: false, active_leases: [] } }]);
  const [result] = await api.getWorkers();
  assert.equal(result.ready, true);
  assert.equal(result.heartbeat.available_slots, 0);
});
test('duplicate workers and inconsistent heartbeat identity/capacity are rejected', async () => {
  reply([worker, worker]);
  await assert.rejects(api.getWorkers(), error => error.status === 502);
  for (const heartbeat of [
    { worker_id: 'other', timestamp_ms: 9, available_slots: 0, preparation_ready: true, draining: false, active_leases: [] },
    { worker_id: 'w1', timestamp_ms: 9, available_slots: 3, preparation_ready: true, draining: false, active_leases: [] },
  ]) {
    reply([{ ...worker, heartbeat }]);
    await assert.rejects(api.getWorkers(), error => error.status === 502);
  }
});
test('aborts propagate unchanged without a retry or fallback', async () => {
  const cancelled = new DOMException('aborted', 'AbortError');
  response = () => { throw cancelled; };
  calls = [];
  await assert.rejects(api.getWorkers(new AbortController().signal), error => error === cancelled);
  assert.equal(calls.length, 1);
});
for (const { name, action } of tests) {
  await action();
  console.log('PASS: ' + name);
}
console.log(`${tests.length} API boundary tests passed`);
