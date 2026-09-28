// Browser transport for the existing Hub/Server JSON boundaries. No demo fallback.
// Schema validation remains in the SDK/Server; the guards below check fields
// consumed by the UI before treating an external response as a typed value.
export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
export type JsonObject = { [key: string]: Json };
export interface DatasetRef {
  id: string;
  revision: string;
  split: string;
  subset: string;
}
export interface ResolvedComponent {
  id: string;
  version: string;
  digest: string;
}
export interface DatasetSummary {
  dataset: DatasetRef;
  sample_count: number;
}
export interface DatasetPage {
  datasets: DatasetSummary[];
  next_offset?: number;
}
export interface PackageRelease {
  id: string;
  version: string;
  // The complete manifest is read-only, not an alternate execution configuration.
  manifest: JsonObject;
}
export interface ReleasePage {
  releases: PackageRelease[];
  next_offset?: number;
}
export interface PublicSample {
  task: {
    sample_id: string;
    dataset: DatasetRef;
    input: JsonObject;
  };
}
export interface WorkerStatus {
  registration: {
    worker_id: string;
    endpoint: string;
    capacity: number;
    components: ResolvedComponent[];
    capabilities: string[];
    datasets: JsonObject[];
    resource_capacity: {
      cpu_cores: number;
      memory_bytes: number;
      process_limit: number;
      disk_bytes: number;
    };
  };
  heartbeat?: {
    worker_id: string;
    timestamp_ms: number;
    available_slots: number;
    preparation_ready: boolean;
    draining: boolean;
    active_leases: string[];
    ready_preparations?: string[];
  };
  seen_at_ms: number;
  ready?: boolean;
  draining: boolean;
  reservations: {
    episode_id: string;
    attempt_id: number;
    run_id: string;
    deadline_at_ms: number;
  }[];
}

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
    this.name = 'ApiError';
  }
}
const invalid = (): never => { throw new ApiError('后端响应不符合已知协议，请检查服务版本。', 502); };
function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return invalid();
  return value as Record<string, unknown>;
}
function json(value: unknown): Json {
  if (value === null || typeof value === 'string' || typeof value === 'boolean') return value;
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (Array.isArray(value)) return value.map(json);
  const result: JsonObject = Object.create(null);
  for (const [key, child] of Object.entries(object(value))) result[key] = json(child);
  return result;
}
function jsonObject(value: unknown): JsonObject {
  object(value);
  return json(value) as JsonObject;
}
function text(value: unknown, allowEmpty = false): string {
  return typeof value === 'string' && (allowEmpty || value.length > 0) ? value : invalid();
}
function integer(value: unknown, minimum = 0): number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= minimum ? value : invalid();
}
function finite(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : invalid();
}
function boolean(value: unknown): boolean {
  return typeof value === 'boolean' ? value : invalid();
}
function array<T>(value: unknown, read: (value: unknown) => T): T[] {
  return Array.isArray(value) ? value.map(read) : invalid();
}
function dataset(value: unknown): DatasetRef {
  const v = object(value);
  return { id: text(v.id), revision: text(v.revision), split: text(v.split), subset: text(v.subset, true) };
}
function component(value: unknown): ResolvedComponent {
  const v = object(value);
  const digest = text(v.digest);
  if (!/^sha256:[0-9a-f]{64}$/.test(digest)) return invalid();
  return { id: text(v.id), version: text(v.version), digest };
}
export function datasetKey(value: DatasetRef): string {
  return JSON.stringify([value.id, value.revision, value.split, value.subset]);
}
function cursor(value: unknown, offset: number, size: number): number | undefined {
  if (value === undefined) return undefined;
  const next = integer(value);
  if (!size || next !== offset + size) return invalid();
  return next;
}
function pagination(offset: number, limit: number) {
  if (!Number.isSafeInteger(offset) || offset < 0 || !Number.isSafeInteger(limit) || limit < 1 || limit > 100) {
    throw new ApiError('分页参数无效。', 400);
  }
}
async function request(path: string, signal?: AbortSignal, body?: unknown): Promise<unknown> {
  const response = await fetch('/api' + path, {
    method: body === undefined ? 'GET' : 'POST',
    credentials: 'same-origin', cache: 'no-store', signal,
    headers: { Accept: 'application/json', ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    // Do not echo an arbitrary upstream response (HTML, server paths or secrets).
    throw new ApiError(`后端请求失败（HTTP ${response.status}）。请检查连接与服务配置。`, response.status);
  }
  if (!(response.headers.get('Content-Type') || '').toLowerCase().includes('application/json')) {
    throw new ApiError('收到非 JSON 响应，请检查 /api 代理目标。', 502);
  }
  try { return await response.json(); }
  catch (error) {
    if (signal?.aborted) throw error;
    return invalid();
  }
}
export async function listDatasets(search: string, offset = 0, limit = 20, signal?: AbortSignal): Promise<DatasetPage> {
  pagination(offset, limit);
  const query = new URLSearchParams({ search, offset: String(offset), limit: String(limit) });
  const page = object(await request('/datasets?' + query, signal));
  const datasets = array(page.datasets, value => {
    const item = object(value);
    return { dataset: dataset(item.dataset), sample_count: integer(item.sample_count) };
  });
  if (datasets.length > limit || new Set(datasets.map(item => datasetKey(item.dataset))).size !== datasets.length) return invalid();
  return { datasets, next_offset: cursor(page.next_offset, offset, datasets.length) };
}
export async function getDatasetManifest(reference: DatasetRef, signal?: AbortSignal): Promise<JsonObject> {
  const manifest = jsonObject(await request('/datasets/resolve', signal, reference));
  if (datasetKey(dataset(manifest.dataset)) !== datasetKey(reference)) return invalid();
  component(manifest.dataset_package);
  return manifest;
}
export async function getSamples(reference: DatasetRef, offset = 0, limit = 20, signal?: AbortSignal): Promise<PublicSample[]> {
  pagination(offset, limit);
  const samples = array(await request('/datasets/samples', signal, { dataset: reference, offset, limit }), value => {
    const row = object(value);
    if (Object.keys(row).some(key => key !== 'task')) return invalid();
    const task = object(row.task);
    const identity = dataset(task.dataset);
    if (datasetKey(identity) !== datasetKey(reference)) return invalid();
    return { task: { sample_id: text(task.sample_id), dataset: identity, input: jsonObject(task.input) } };
  });
  if (samples.length > limit) return invalid();
  return samples;
}
export async function listPackageReleases(id: string, offset = 0, limit = 20, signal?: AbortSignal): Promise<ReleasePage> {
  pagination(offset, limit);
  const query = new URLSearchParams({ kind: 'package', id, offset: String(offset), limit: String(limit) });
  const page = object(await request('/releases?' + query, signal));
  const releases = array(page.releases, value => {
    const manifest = jsonObject(value);
    if (manifest.id !== id) return invalid();
    return { id, version: text(manifest.version), manifest };
  });
  if (releases.length > limit || new Set(releases.map(item => item.version)).size !== releases.length) return invalid();
  return { releases, next_offset: cursor(page.next_offset, offset, releases.length) };
}
export async function getWorkers(signal?: AbortSignal): Promise<WorkerStatus[]> {
  const workers = array(await request('/workers', signal), value => {
    const row = object(value), r = object(row.registration), resources = object(r.resource_capacity);
    const registration: WorkerStatus['registration'] = {
      worker_id: text(r.worker_id), endpoint: text(r.endpoint), capacity: integer(r.capacity, 1),
      components: array(r.components, component), capabilities: array(r.capabilities, value => text(value)),
      datasets: array(r.datasets, jsonObject),
      resource_capacity: { cpu_cores: finite(resources.cpu_cores), memory_bytes: integer(resources.memory_bytes, 1),
        disk_bytes: integer(resources.disk_bytes, 1), process_limit: integer(resources.process_limit, 1) },
    };
    let heartbeat: WorkerStatus['heartbeat'];
    if (row.heartbeat !== undefined) {
      const h = object(row.heartbeat);
      heartbeat = { worker_id: text(h.worker_id), timestamp_ms: integer(h.timestamp_ms),
        available_slots: integer(h.available_slots), preparation_ready: boolean(h.preparation_ready), draining: boolean(h.draining),
        active_leases: array(h.active_leases, value => text(value)),
        ready_preparations: h.ready_preparations === undefined ? undefined : array(h.ready_preparations, value => text(value)),
      };
      if (heartbeat.worker_id !== registration.worker_id || heartbeat.available_slots > registration.capacity) return invalid();
    }
    return {
      registration, heartbeat, ready: row.ready === undefined ? undefined : boolean(row.ready),
      seen_at_ms: integer(row.seen_at_ms), draining: boolean(row.draining),
      reservations: array(row.reservations, value => {
        const r = object(value);
        return { episode_id: text(r.episode_id), attempt_id: integer(r.attempt_id, 1), run_id: text(r.run_id), deadline_at_ms: integer(r.deadline_at_ms) };
      }),
    };
  });
  if (new Set(workers.map(w => w.registration.worker_id)).size !== workers.length) return invalid();
  return workers;
}
