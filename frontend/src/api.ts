// Browser transport for the existing Hub/Server JSON boundaries. No demo fallback.
// Schema validation remains in the SDK/Server; the guards below check fields
// consumed by the UI before treating an external response as a typed value.
export type Json =
  | null
  | boolean
  | number
  | string
  | Json[]
  | { [key: string]: Json };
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
  state: "missing_heartbeat" | "offline" | "draining" | "ready" | "unready";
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

export function createRequestId(): string {
  const entropy = globalThis.crypto;
  if (typeof entropy?.randomUUID === "function") return entropy.randomUUID();
  // Public HTTP origins lack randomUUID; getRandomValues retains secure entropy.
  if (typeof entropy?.getRandomValues !== "function")
    throw new Error("浏览器无法生成安全的请求编号，请使用支持 Web Crypto 的浏览器。");
  const bytes = entropy.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}
const invalid = (): never => {
  throw new ApiError("返回的数据暂时无法读取，请刷新重试；若持续出现，请联系平台管理员。", 502);
};
function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value))
    return invalid();
  return value as Record<string, unknown>;
}
function json(value: unknown): Json {
  if (value === null || typeof value === "string" || typeof value === "boolean")
    return value;
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (Array.isArray(value)) return value.map(json);
  const result: JsonObject = Object.create(null);
  for (const [key, child] of Object.entries(object(value)))
    result[key] = json(child);
  return result;
}
function jsonObject(value: unknown): JsonObject {
  object(value);
  return json(value) as JsonObject;
}
function text(value: unknown, allowEmpty = false): string {
  return typeof value === "string" && (allowEmpty || value.length > 0)
    ? value
    : invalid();
}
function integer(value: unknown, minimum = 0): number {
  return typeof value === "number" &&
    Number.isSafeInteger(value) &&
    value >= minimum
    ? value
    : invalid();
}
function finite(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0
    ? value
    : invalid();
}
function boolean(value: unknown): boolean {
  return typeof value === "boolean" ? value : invalid();
}
function array<T>(value: unknown, read: (value: unknown) => T): T[] {
  return Array.isArray(value) ? value.map(read) : invalid();
}
function dataset(value: unknown): DatasetRef {
  const v = object(value);
  return {
    id: text(v.id),
    revision: text(v.revision),
    split: text(v.split),
    subset: text(v.subset, true),
  };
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
function cursor(
  value: unknown,
  offset: number,
  size: number,
): number | undefined {
  if (value === undefined) return undefined;
  const next = integer(value);
  if (!size || next !== offset + size) return invalid();
  return next;
}
function pagination(offset: number, limit: number) {
  if (
    !Number.isSafeInteger(offset) ||
    offset < 0 ||
    !Number.isSafeInteger(limit) ||
    limit < 1 ||
    limit > 100
  ) {
    throw new ApiError("分页参数无效。", 400);
  }
}
// Personal/operator authorization is tab-memory only, never a draft or localStorage.
let managementToken = "";
export function setManagementToken(value: string): void {
  managementToken = value.trim();
}
function authorization(): Record<string, string> {
  return managementToken ? { Authorization: "Bearer " + managementToken } : {};
}
async function request(
  path: string,
  signal?: AbortSignal,
  body?: unknown,
  headers: Record<string, string> = {},
): Promise<unknown> {
  const response = await fetch("/api" + path, {
    method: body === undefined ? "GET" : "POST",
    credentials: "same-origin",
    cache: "no-store",
    signal,
    headers: {
      Accept: "application/json",
      ...authorization(),
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
      ...headers,
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    if (
      path === "/packages/source" &&
      response.status === 404 &&
      (await response.text()) === "PUBLISHED_SOURCE_NOT_AVAILABLE"
    ) {
      throw new ApiError(
        "此版本未提供源码文件，仍可在任务中使用已发布版本。",
        404,
      );
    }
    // Translate only known contract codes; arbitrary upstream text stays private.
    if (["/trainings", "/trainings/validate"].includes(path) && response.status === 400 &&
        (response.headers.get("Content-Type") || "").includes("application/json")) {
      const reasons: Record<string, string> = {
        HELD_OUT_VALIDATION_INPUT_REQUIRED: "请选择独立验证集，不能使用训练集代替。",
        INVALID_VALIDATION_INPUT: "验证集尚未配置，请在选择数据步骤选择独立验证集。",
        VALIDATION_RUN_MISMATCH: "验证集的模型或执行配置与训练不一致。",
        TRAIN_VALIDATION_OVERLAP: "训练集与验证集存在重叠，请重新选择验证集。",
        TRAINING_MODEL_REQUIRED: "请填写训练模型目录。",
        TRAINING_MODEL_MISMATCH: "训练模型目录与任务配置中的模型不一致。",
        UNKNOWN_TRAINING_SETTING: "训练参数包含当前配方不支持的字段。",
        INVALID_TRAINING_SETTING_TYPE: "训练参数的值类型不正确。",
        INVALID_TRAINING_RESOURCES: "训练节点数、GPU 数和训练轮数必须是正整数。",
      };
      try {
        const body: unknown = await response.json();
        const code = body && typeof body === "object" && "error" in body
          ? (body as { error: unknown }).error : undefined;
        if (typeof code === "string" && Object.hasOwn(reasons, code))
          throw new ApiError(reasons[code], response.status);
      } catch (error) {
        if (error instanceof ApiError) throw error;
      }
    }
    // Do not echo an arbitrary upstream response (HTML, server paths or secrets).
    throw new ApiError(
      response.status === 401
        ? "请重新登录；凭据可能已过期或被撤销。"
        : response.status === 403
        ? "当前账号无权执行此操作，或此功能尚未向该工作空间开放。"
        : `请求未完成（HTTP ${response.status}），请稍后重试；若持续出现，请联系平台管理员。`,
      response.status,
    );
  }
  if (
    !(response.headers.get("Content-Type") || "")
      .toLowerCase()
      .includes("application/json")
  ) {
    throw new ApiError("收到非 JSON 响应，请检查 /api 代理目标。", 502);
  }
  try {
    return await response.json();
  } catch (error) {
    if (signal?.aborted) throw error;
    return invalid();
  }
}
export async function listDatasets(
  search: string,
  offset = 0,
  limit = 20,
  signal?: AbortSignal,
): Promise<DatasetPage> {
  pagination(offset, limit);
  const query = new URLSearchParams({
    search,
    offset: String(offset),
    limit: String(limit),
  });
  const page = object(await request("/datasets?" + query, signal));
  const datasets = array(page.datasets, (value) => {
    const item = object(value);
    return {
      dataset: dataset(item.dataset),
      sample_count: integer(item.sample_count),
    };
  });
  if (
    datasets.length > limit ||
    new Set(datasets.map((item) => datasetKey(item.dataset))).size !==
      datasets.length
  )
    return invalid();
  return {
    datasets,
    next_offset: cursor(page.next_offset, offset, datasets.length),
  };
}
export interface DatasetCatalogPage {
  datasets: { id: string; version_count: number }[];
  next_offset?: number;
}
export interface DatasetVersion {
  id: string;
  revision: string;
  dataset_package: ResolvedComponent;
  publication_status: "complete" | "publishing" | "legacy_unknown";
  expected_partitions?: number;
  partitions: DatasetSummary[];
}
export interface DatasetVersionPage {
  versions: DatasetVersion[];
  next_offset?: number;
}
export async function listDatasetCatalog(
  search = "",
  offset = 0,
  signal?: AbortSignal,
  view: HubView = "all",
): Promise<DatasetCatalogPage> {
  pagination(offset, 20);
  const page = object(
    await request(
      "/datasets/catalog?" +
        new URLSearchParams({ ...(view === "all" ? {} : { view }), search, offset: String(offset), limit: "20" }),
      signal,
    ),
  );
  const datasets = array(page.datasets, (value) => {
    const row = object(value);
    return { id: text(row.id), version_count: integer(row.version_count, 1) };
  });
  if (
    datasets.length > 20 ||
    new Set(datasets.map((r) => r.id)).size !== datasets.length
  )
    return invalid();
  return {
    datasets,
    next_offset: cursor(page.next_offset, offset, datasets.length),
  };
}
export async function listDatasetVersions(
  id: string,
  offset = 0,
  signal?: AbortSignal,
  view: HubView = "all",
): Promise<DatasetVersionPage> {
  pagination(offset, 20);
  const page = object(
    await request(
      "/datasets/catalog?" +
        new URLSearchParams({ ...(view === "all" ? {} : { view }), id, offset: String(offset), limit: "20" }),
      signal,
    ),
  );
  const versions = array(page.versions, (value) => {
    const row = object(value);
    const revision = text(row.revision);
    const status = text(
      row.publication_status,
    ) as DatasetVersion["publication_status"];
    if (
      row.id !== id ||
      !["complete", "publishing", "legacy_unknown"].includes(status)
    )
      return invalid();
    const partitions = array(row.partitions, (value) => {
      const part = object(value),
        ref = dataset(part.dataset);
      if (ref.id !== id || ref.revision !== revision) return invalid();
      return { dataset: ref, sample_count: integer(part.sample_count) };
    });
    const expected =
      row.expected_partitions === undefined
        ? undefined
        : integer(row.expected_partitions, 1);
    if (
      new Set(partitions.map((p) => datasetKey(p.dataset))).size !==
        partitions.length ||
      (status === "legacy_unknown"
        ? expected !== undefined
        : expected === undefined ||
          (status === "complete"
            ? partitions.length !== expected
            : partitions.length >= expected))
    )
      return invalid();
    return {
      id,
      revision,
      dataset_package: component(row.dataset_package),
      publication_status: status,
      expected_partitions: expected,
      partitions,
    };
  });
  if (
    versions.length > 20 ||
    new Set(versions.map((v) => v.revision)).size !== versions.length
  )
    return invalid();
  return {
    versions,
    next_offset: cursor(page.next_offset, offset, versions.length),
  };
}
export async function getDatasetManifest(
  reference: DatasetRef,
  signal?: AbortSignal,
): Promise<JsonObject> {
  const manifest = jsonObject(
    await request("/datasets/resolve", signal, reference),
  );
  if (datasetKey(dataset(manifest.dataset)) !== datasetKey(reference))
    return invalid();
  component(manifest.dataset_package);
  return manifest;
}
export async function getDatasetComponent(
  reference: DatasetRef,
  signal?: AbortSignal,
): Promise<ResolvedComponent> {
  return component(
    (await getDatasetManifest(reference, signal)).dataset_package,
  );
}
export async function getSamples(
  reference: DatasetRef,
  offset = 0,
  limit = 20,
  signal?: AbortSignal,
): Promise<PublicSample[]> {
  pagination(offset, limit);
  const samples = array(
    await request("/datasets/samples", signal, {
      dataset: reference,
      offset,
      limit,
    }),
    (value) => {
      const row = object(value);
      if (Object.keys(row).some((key) => key !== "task")) return invalid();
      const task = object(row.task);
      const identity = dataset(task.dataset);
      if (datasetKey(identity) !== datasetKey(reference)) return invalid();
      return {
        task: {
          sample_id: text(task.sample_id),
          dataset: identity,
          input: jsonObject(task.input),
        },
      };
    },
  );
  if (samples.length > limit) return invalid();
  return samples;
}
export async function listPackageReleases(
  id: string,
  offset = 0,
  limit = 20,
  signal?: AbortSignal,
  view: HubView = "all",
): Promise<ReleasePage> {
  pagination(offset, limit);
  const query = new URLSearchParams({
    ...(view === "all" ? {} : { view }),
    kind: "package",
    id,
    offset: String(offset),
    limit: String(limit),
  });
  const page = object(await request("/releases?" + query, signal));
  const releases = array(page.releases, (value) => {
    const manifest = jsonObject(value);
    if (manifest.id !== id) return invalid();
    return { id, version: text(manifest.version), manifest };
  });
  if (
    releases.length > limit ||
    new Set(releases.map((item) => item.version)).size !== releases.length
  )
    return invalid();
  return {
    releases,
    next_offset: cursor(page.next_offset, offset, releases.length),
  };
}
export async function getWorkers(
  signal?: AbortSignal,
): Promise<WorkerStatus[]> {
  return readWorkers(await request("/workers", signal));
}
function readWorkers(value: unknown): WorkerStatus[] {
  const workers = array(value, (value) => {
    const row = object(value),
      r = object(row.registration),
      resources = object(r.resource_capacity);
    const registration: WorkerStatus["registration"] = {
      worker_id: text(r.worker_id),
      endpoint: text(r.endpoint),
      capacity: integer(r.capacity, 1),
      components: array(r.components, component),
      capabilities: array(r.capabilities, (value) => text(value)),
      datasets: array(r.datasets, jsonObject),
      resource_capacity: {
        cpu_cores: finite(resources.cpu_cores),
        memory_bytes: integer(resources.memory_bytes, 1),
        disk_bytes: integer(resources.disk_bytes, 1),
        process_limit: integer(resources.process_limit, 1),
      },
    };
    let heartbeat: WorkerStatus["heartbeat"];
    if (row.heartbeat !== undefined) {
      const h = object(row.heartbeat);
      heartbeat = {
        worker_id: text(h.worker_id),
        timestamp_ms: integer(h.timestamp_ms),
        available_slots: integer(h.available_slots),
        preparation_ready: boolean(h.preparation_ready),
        draining: boolean(h.draining),
        active_leases: array(h.active_leases, (value) => text(value)),
        ready_preparations:
          h.ready_preparations === undefined
            ? undefined
            : array(h.ready_preparations, (value) => text(value)),
      };
      if (
        heartbeat.worker_id !== registration.worker_id ||
        heartbeat.available_slots > registration.capacity
      )
        return invalid();
    }
    return {
      registration,
      heartbeat,
      state: workerState(row.state),
      ready: row.ready === undefined ? undefined : boolean(row.ready),
      seen_at_ms: integer(row.seen_at_ms),
      draining: boolean(row.draining),
      reservations: array(row.reservations, (value) => {
        const r = object(value);
        return {
          episode_id: text(r.episode_id),
          attempt_id: integer(r.attempt_id, 1),
          run_id: text(r.run_id),
          deadline_at_ms: integer(r.deadline_at_ms),
        };
      }),
    };
  });
  if (
    new Set(workers.map((w) => w.registration.worker_id)).size !==
    workers.length
  )
    return invalid();
  return workers;
}

export interface WorkerPage {
  workers: WorkerStatus[];
  next_offset?: number;
  matched_count: number;
  total_workers: number;
  ready_workers: number;
  missing_heartbeat: number;
  capacity: number;
  online_workers: number;
  offline_workers: number;
  ready_capacity: number;
}
function workerState(value: unknown): WorkerStatus["state"] {
  if (
    typeof value !== "string" ||
    !["missing_heartbeat", "offline", "draining", "ready", "unready"].includes(
      value,
    )
  )
    return invalid();
  return value as WorkerStatus["state"];
}
export async function getWorkerPage(
  search = "",
  state = "all",
  offset = 0,
  limit = 20,
  signal?: AbortSignal,
): Promise<WorkerPage> {
  pagination(offset, limit);
  if (
    ![
      "all",
      "ready",
      "unready",
      "draining",
      "online",
      "offline",
      "missing_heartbeat",
    ].includes(state) ||
    search.length > 256
  )
    throw new ApiError("节点筛选参数无效。", 400);
  const value = object(
    await request(
      "/workers/page?" +
        new URLSearchParams({
          search,
          state,
          offset: String(offset),
          limit: String(limit),
        }),
      signal,
    ),
  );
  const workers = readWorkers(value.workers);
  const page = {
    workers,
    next_offset: cursor(value.next_offset, offset, workers.length),
    matched_count: integer(value.matched_count),
    total_workers: integer(value.total_workers),
    ready_workers: integer(value.ready_workers),
    missing_heartbeat: integer(value.missing_heartbeat),
    capacity: integer(value.capacity),
    online_workers: integer(value.online_workers),
    offline_workers: integer(value.offline_workers),
    ready_capacity: integer(value.ready_capacity),
  };
  if (
    workers.length > limit ||
    page.matched_count > page.total_workers ||
    page.ready_workers > page.total_workers ||
    page.ready_workers > page.online_workers ||
    page.online_workers + page.offline_workers + page.missing_heartbeat !==
      page.total_workers ||
    page.ready_capacity > page.capacity ||
    page.missing_heartbeat > page.total_workers ||
    workers.length > Math.max(0, page.matched_count - offset) ||
    (page.next_offset !== undefined && page.next_offset >= page.matched_count)
  )
    return invalid();
  return page;
}

// These interfaces name protocol fields consumed by the run UI. Opaque JSON is
// retained only for existing package configuration / result documents.
export type RunState =
  | "queued"
  | "dispatched"
  | "pause_requested"
  | "paused"
  | "resuming"
  | "cancel_requested"
  | "completed"
  | "failed"
  | "cancelled"
  | "timeout";
const runStates: readonly RunState[] = [
  "queued",
  "dispatched",
  "pause_requested",
  "paused",
  "resuming",
  "cancel_requested",
  "completed",
  "failed",
  "cancelled",
  "timeout",
];
export interface RunStatus {
  run_id: string;
  cancellation_requested: boolean;
  counts: { state: RunState; episode_count: number }[];
  preparation_counts?: { state: "waiting" | "preparing" | "ready" | "failed"; episode_count: number; error_code?: string; failure_count?: number }[];
}
export interface RunPage {
  runs: RunStatus[];
  next_offset?: number;
}
export interface BatchReceipt {
  batch_id: string;
  episode_ids: string[];
}
export interface Submission {
  id: string;
  name: string;
  state: "preparing" | "submitting" | "accepted" | "failed" | "unknown";
  created_at_ms: number;
  run_id?: string;
  receipt?: BatchReceipt;
  error?: string;
}
export interface SubmissionPage {
  submissions: Submission[];
  next_offset?: number;
}
export interface RunConfiguration {
  run_spec: JsonObject;
  name?: string | null;
  can_cancel?: boolean;
}
export interface EpisodeResult {
  run_id: string;
  episode_id: string;
  attempt_id: number;
  dataset: DatasetRef;
  sample_id: string;
  execution_status: RunState;
  finished_at_ms: number;
  score?: { status: string; reward?: number; success?: boolean };
  trajectory_ref?: JsonObject;
  // Preserve the complete verified result for the existing trajectory endpoint.
  document: JsonObject;
}
export interface ResultEvent {
  files_expires_at_ms?: number;
  sequence: number;
  result: EpisodeResult;
}
export interface Trajectory {
  manifest: JsonObject;
  events: JsonObject[];
}

export function readRunStatus(value: unknown): RunStatus {
  const v = object(value);
  const counts = array(v.counts, (item) => {
    const c = object(item),
      state = text(c.state) as RunState;
    if (!runStates.includes(state)) return invalid();
    return { state, episode_count: integer(c.episode_count) };
  });
  if (new Set(counts.map((c) => c.state)).size !== counts.length)
    return invalid();
  const total = counts.reduce((sum, c) => sum + c.episode_count, 0);
  integer(total);
  return {
    run_id: text(v.run_id),
    cancellation_requested: boolean(v.cancellation_requested),
    counts,
    preparation_counts: v.preparation_counts === undefined ? [] : array(v.preparation_counts, item => {
      const entry = object(item), state = text(entry.state);
      if (state !== "waiting" && state !== "preparing" && state !== "ready" && state !== "failed") return invalid();
      return {state, episode_count: integer(entry.episode_count),
        error_code: entry.error_code === undefined ? undefined : text(entry.error_code),
        failure_count: entry.failure_count === undefined ? undefined : integer(entry.failure_count)};
    }),
  };
}
export function runProgress(run: RunStatus) {
  const counts = new Map(run.counts.map((c) => [c.state, c.episode_count]));
  const total = run.counts.reduce((sum, c) => sum + c.episode_count, 0);
  const ended = ["completed", "failed", "cancelled", "timeout"].reduce(
    (sum, state) => sum + (counts.get(state as RunState) || 0),
    0,
  );
  const active = total - ended;
  // Match the Server catalog's priority without turning a pause into completion.
  const activeStates: readonly RunState[] = [
    "cancel_requested", "pause_requested", "dispatched", "resuming", "queued", "paused",
  ];
  const activeState = activeStates.find((state) => (counts.get(state) || 0) > 0);
  const state =
    activeState
      ? run.cancellation_requested
        ? "cancel_requested"
        : activeState
      : (counts.get("failed") || 0) > 0
        ? "failed"
        : (counts.get("timeout") || 0) > 0
          ? "timeout"
          : (counts.get("cancelled") || 0) > 0
            ? "cancelled"
            : total > 0
              ? "completed"
              : "empty";
  return { total, active, ended, state };
}
function receipt(value: unknown): BatchReceipt {
  const v = object(value),
    ids = array(v.episode_ids, (x) => text(x));
  if (!ids.length || new Set(ids).size !== ids.length) return invalid();
  return { batch_id: text(v.batch_id), episode_ids: ids };
}
function submission(value: unknown): Submission {
  const v = object(value),
    state = text(v.state) as Submission["state"];
  if (
    !["preparing", "submitting", "accepted", "failed", "unknown"].includes(
      state,
    )
  )
    return invalid();
  const result: Submission = {
    id: text(v.id),
    name: text(v.name, true),
    state,
    created_at_ms: integer(v.created_at_ms),
  };
  if (v.run_id !== undefined) result.run_id = text(v.run_id);
  if (v.error !== undefined) result.error = text(v.error);
  if (v.receipt !== undefined) result.receipt = receipt(v.receipt);
  if (state === "accepted" && !result.run_id) return invalid();
  if (state !== "accepted" && result.receipt) return invalid();
  return result;
}
function resultDocument(
  value: unknown,
  runId: string,
  episodeId?: string,
): EpisodeResult {
  const v = object(value),
    document = jsonObject(v);
  if (
    v.run_id !== runId ||
    (episodeId !== undefined && v.episode_id !== episodeId)
  )
    return invalid();
  const execution_status = text(v.execution_status) as RunState;
  if (
    !["completed", "failed", "cancelled", "timeout"].includes(execution_status)
  )
    return invalid();
  let score: EpisodeResult["score"];
  if (v.score !== undefined) {
    const s = object(v.score);
    score = { status: text(s.status) };
    if (s.reward !== undefined) {
      if (typeof s.reward !== "number" || !Number.isFinite(s.reward))
        return invalid();
      score.reward = s.reward;
    }
    if (s.success !== undefined) score.success = boolean(s.success);
  }
  return {
    run_id: runId,
    episode_id: text(v.episode_id),
    attempt_id: integer(v.attempt_id, 1),
    dataset: dataset(v.dataset),
    sample_id: text(v.sample_id),
    execution_status,
    finished_at_ms: integer(v.finished_at_ms),
    score,
    trajectory_ref:
      v.trajectory_ref === undefined ? undefined : jsonObject(v.trajectory_ref),
    document,
  };
}
export interface CatalogRegistration {
  name: string;
  datasets: DatasetRef[];
  dataset_package: { id: string; version: string; digest?: string };
}
export interface CatalogObservation {
  state?: string;
  error?: string;
  started_at_ms?: number;
  finished_at_ms?: number;
  metrics?: { step: number; mean_reward?: number; loss?: number };
}
export type CatalogRecord =
  | {
      target: { kind: "run"; id: string };
      run: CatalogRegistration & {
        planned_episodes: number;
        purpose: string;
        training_id?: string;
      };
      created_at_ms?: number;
      observation?: CatalogObservation;
    }
  | {
      target: { kind: "training"; id: string };
      training: CatalogRegistration & { mode: string; total_steps?: number };
      created_at_ms?: number;
      observation?: CatalogObservation;
    };
export interface CatalogItem {
  record: CatalogRecord;
  purpose: string;
  state: string;
  accepted: number;
  ended: number;
  phase: string;
  termination_reason?: string;
  results: {
    scored: number;
    judged: number;
    passed: number;
    score_errors: number;
    trajectories: number;
    mean_reward?: number;
  };
  sampling_runs: number;
  stale: boolean;
}
export interface CatalogPage {
  items: CatalogItem[];
  total: number;
  next_offset?: number;
}
function readCatalogItem(value: unknown): CatalogItem {
  const v = object(value),
    r = object(v.record),
    t = object(r.target);
  const kind = text(t.kind);
  if (kind !== "run" && kind !== "training") return invalid();
  if (r[kind === "run" ? "training" : "run"] !== undefined) return invalid();
  const registration = object(r[kind]);
  text(registration.name, true);
  array(registration.datasets, dataset);
  const pkg = object(registration.dataset_package);
  text(pkg.id);
  text(pkg.version);
  if (pkg.digest !== undefined) component(pkg);
  if (kind === "run") {
    integer(registration.planned_episodes);
    text(registration.purpose);
  } else {
    text(registration.mode);
    if (registration.total_steps !== undefined)
      integer(registration.total_steps, 1);
  }
  text(t.id);
  if (r.created_at_ms !== undefined) integer(r.created_at_ms);
  if (r.observation !== undefined) {
    const o = object(r.observation);
    for (const k of ["started_at_ms", "finished_at_ms"])
      if (o[k] !== undefined) integer(o[k]);
    if (o.metrics !== undefined) {
      const m = object(o.metrics);
      integer(m.step);
      for (const k of ["mean_reward", "loss"])
        if (
          m[k] !== undefined &&
          (typeof m[k] !== "number" || !Number.isFinite(m[k]))
        )
          return invalid();
    }
  }
  const results = object(v.results);
  for (const key of [
    "scored",
    "judged",
    "passed",
    "score_errors",
    "trajectories",
  ])
    integer(results[key]);
  if (
    results.mean_reward !== undefined &&
    (typeof results.mean_reward !== "number" ||
      !Number.isFinite(results.mean_reward))
  )
    return invalid();
  const phase = text(v.phase),
    reason =
      v.termination_reason === undefined
        ? undefined
        : text(v.termination_reason);
  if (
    ![
      "preparing",
      "queued",
      "dispatched",
      "running",
      "pause_requested",
      "paused",
      "resuming",
      "ended",
      "unknown",
    ].includes(phase) ||
    (phase === "ended") !== (reason !== undefined) ||
    (reason !== undefined &&
      !["completed", "failed", "cancelled", "timeout"].includes(reason)) ||
    integer(v.ended) > integer(v.accepted) ||
    integer(results.passed) > integer(results.judged) ||
    integer(results.judged) > integer(results.scored)
  )
    return invalid();
  return {
    record: r as unknown as CatalogRecord,
    purpose: text(v.purpose),
    state: text(v.state),
    phase,
    termination_reason: reason,
    accepted: integer(v.accepted),
    ended: integer(v.ended),
    results: results as unknown as CatalogItem["results"],
    sampling_runs: integer(v.sampling_runs),
    stale: boolean(v.stale),
  };
}
export async function listCatalog(
  query: Record<string, string | number>,
  signal?: AbortSignal,
): Promise<CatalogPage> {
  pagination(Number(query.offset), Number(query.limit));
  const q = new URLSearchParams(
    Object.entries(query)
      .filter(([, v]) => v !== "")
      .map(([k, v]) => [k, String(v)]),
  );
  const page = object(await request("/run-catalog?" + q, signal));
  const items = array(page.items, readCatalogItem);
  if (
    items.length > Number(query.limit) ||
    integer(page.total) < items.length ||
    new Set(
      items.map(
        (item) => item.record.target.kind + ":" + item.record.target.id,
      ),
    ).size !== items.length
  )
    return invalid();
  return {
    items,
    total: integer(page.total),
    next_offset: cursor(page.next_offset, Number(query.offset), items.length),
  };
}

export async function listRuns(
  offset = 0,
  limit = 20,
  signal?: AbortSignal,
): Promise<RunPage> {
  pagination(offset, limit);
  const q = new URLSearchParams({
    offset: String(offset),
    limit: String(limit),
  });
  const page = object(await request("/runs?" + q, signal)),
    runs = array(page.runs, readRunStatus);
  if (
    runs.length > limit ||
    new Set(runs.map((r) => r.run_id)).size !== runs.length
  )
    return invalid();
  return { runs, next_offset: cursor(page.next_offset, offset, runs.length) };
}
export async function getRun(
  id: string,
  signal?: AbortSignal,
): Promise<RunStatus> {
  const run = readRunStatus(
    await request("/runs/" + encodeURIComponent(id), signal),
  );
  if (run.run_id !== id) return invalid();
  return run;
}
export async function getRunConfiguration(
  id: string,
  signal?: AbortSignal,
): Promise<RunConfiguration> {
  const v = object(
    await request("/runs/" + encodeURIComponent(id) + "/config", signal),
  );
  const run_spec = jsonObject(v.run_spec);
  if (run_spec.run_id !== id) return invalid();
  return {
    run_spec,
    name: v.name == null ? (v.name as null | undefined) : text(v.name, true),
    ...(v.can_cancel === undefined ? {} : { can_cancel: boolean(v.can_cancel) }),
  };
}
export async function validateRun(
  run: JsonObject,
  signal?: AbortSignal,
): Promise<JsonObject> {
  const v = object(await request("/runs/validate", signal, { run }));
  return jsonObject(v.run_spec);
}
export async function submitRun(
  run: JsonObject,
  name: string,
  key: string,
  signal?: AbortSignal,
): Promise<Submission> {
  if (!/^[A-Za-z0-9_-]{8,128}$/.test(key))
    throw new ApiError("提交身份无效。", 400);
  const v = submission(
    await request("/runs", signal, { run, name }, { "Idempotency-Key": key }),
  );
  if (v.id !== key) return invalid();
  return v;
}
export async function getSubmission(
  key: string,
  signal?: AbortSignal,
): Promise<Submission> {
  const v = submission(
    await request("/submissions/" + encodeURIComponent(key), signal),
  );
  if (v.id !== key) return invalid();
  return v;
}
export async function retrySubmission(key: string): Promise<Submission> {
  const v = submission(
    await request(
      "/submissions/" + encodeURIComponent(key) + "/retry",
      undefined,
      {},
    ),
  );
  if (v.id !== key) return invalid();
  return v;
}
export async function listSubmissions(
  offset = 0,
  limit = 20,
  signal?: AbortSignal,
): Promise<SubmissionPage> {
  pagination(offset, limit);
  const v = object(
    await request(
      "/submissions?" +
        new URLSearchParams({ offset: String(offset), limit: String(limit) }),
      signal,
    ),
  );
  const submissions = array(v.submissions, submission);
  if (
    submissions.length > limit ||
    new Set(submissions.map((s) => s.id)).size !== submissions.length
  )
    return invalid();
  return {
    submissions,
    next_offset: cursor(v.next_offset, offset, submissions.length),
  };
}
export async function cancelRun(id: string): Promise<void> {
  const ack = object(
    await request("/runs/" + encodeURIComponent(id) + "/cancel", undefined, {}),
  );
  if (!boolean(ack.accepted))
    throw new ApiError("取消请求未被接受，请刷新任务状态后重试。", 409);
}
export async function getResults(
  id: string,
  after = 0,
  limit = 20,
  signal?: AbortSignal,
  episodeId?: string,
): Promise<ResultEvent[]> {
  pagination(0, limit);
  integer(after);
  const q = new URLSearchParams({
    after_sequence: String(after),
    limit: String(limit),
  });
  if (episodeId !== undefined) q.set("episode_id", episodeId);
  const events = array(
    await request("/runs/" + encodeURIComponent(id) + "/results?" + q, signal),
    (value) => {
      const v = object(value);
      return {
        sequence: integer(v.sequence, 1),
        files_expires_at_ms: v.files_expires_at_ms === undefined ? undefined : integer(v.files_expires_at_ms),
        result: resultDocument(v.result, id, episodeId),
      };
    },
  );
  if (events.length > limit) return invalid();
  for (const event of events) {
    if (event.sequence <= after) return invalid();
    after = event.sequence;
  }
  return events;
}
export async function getTrajectory(
  result: EpisodeResult,
  signal?: AbortSignal,
): Promise<Trajectory> {
  if (!result.trajectory_ref) throw new ApiError("这条结果没有轨迹文件。", 404);
  const v = object(
    await request("/trajectory", signal, { result: result.document }),
  );
  const manifest = jsonObject(v.manifest);
  if (
    manifest.episode_id !== result.episode_id ||
    manifest.run_id !== result.run_id ||
    manifest.attempt_id !== result.attempt_id
  )
    return invalid();
  return { manifest, events: array(v.events, jsonObject) };
}
export async function getPackage(
  reference: { id: string; version: string },
  signal?: AbortSignal,
) {
  const v = object(await request("/packages/resolve", signal, reference));
  const resolved = component(v.component);
  if (resolved.id !== reference.id || resolved.version !== reference.version)
    return invalid();
  return { component: resolved, manifest: jsonObject(v.manifest) };
}
async function exportArchive(
  kind: "runs" | "trainings",
  id: string,
  attachments: boolean,
  signal?: AbortSignal,
): Promise<{ blob: Blob; partial: boolean }> {
  const response = await fetch(
    "/api/" +
      kind +
      "/" +
      encodeURIComponent(id) +
      "/export?attachments=" +
      attachments,
    {
      credentials: "same-origin",
      cache: "no-store",
      signal,
      headers: authorization(),
    },
  );
  if (!response.ok)
    throw new ApiError(
      `导出失败（HTTP ${response.status}）。`,
      response.status,
    );
  if (
    !(response.headers.get("Content-Type") || "").startsWith("application/zip")
  )
    return invalid();
  const partial = response.headers.get("X-UEnv-Export-Partial");
  if (!["true", "false"].includes(partial || "")) return invalid();
  return { blob: await response.blob(), partial: partial === "true" };
}
export function exportRun(
  id: string,
  attachments: boolean,
  signal?: AbortSignal,
) {
  return exportArchive("runs", id, attachments, signal);
}
export function exportTraining(
  id: string,
  attachments: boolean,
  signal?: AbortSignal,
) {
  return exportArchive("trainings", id, attachments, signal);
}

export type PackageRole = "dataset" | "agent" | "tools";
export interface Capabilities {
  platform?: boolean;
  github_login?: boolean;
  session_authenticated?: boolean;
  local_training?: boolean;
  training_frameworks?: Record<string, string[]>;
  environment_publication?: boolean;
  submissions: boolean;
  management: boolean;
  publication: boolean;
  deployment: boolean;
  training: boolean;
  authorization_required: boolean;
}
export interface PlatformIdentity {
  github?: { login: string; avatar_url: string } | null;
  user_id: string;
  user_name: string;
  workspace_id: string;
  workspace_name: string;
  role: "reader" | "member" | "admin";
  personal: boolean;
  token_id: string;
  expires_at: number;
}
export async function getIdentity(signal?: AbortSignal): Promise<PlatformIdentity> {
  const v = object(await request("/identity", signal));
  const role = text(v.role);
  if (!["reader", "member", "admin"].includes(role)) return invalid();
  const github = v.github ? object(v.github) : null;
  const avatar = github ? text(github.avatar_url) : "";
  if (github && !/^https:\/\/avatars\.githubusercontent\.com\/u\/[0-9]+\?s=96$/.test(avatar)) return invalid();
  return { github: github ? {login: text(github.login, true), avatar_url: avatar} : null, user_id: text(v.user_id), user_name: text(v.user_name),
    workspace_id: text(v.workspace_id), workspace_name: text(v.workspace_name),
    role: role as PlatformIdentity["role"], personal: boolean(v.personal),
    token_id: text(v.token_id), expires_at: integer(v.expires_at) };
}
export async function revokeSession(): Promise<void> {
  const v = object(await request("/session/revoke", undefined, {}));
  if (v.revoked !== true) invalid();
}
export interface PersonalToken {
  id: string; name: string; purpose: string; created_at: number; expires_at: number;
}
export async function createPersonalToken(name = "CLI"): Promise<{token_id: string; token: string; expires_at: number}> {
  const v = object(await request('/session/token', undefined, {name}));
  return {token_id: text(v.token_id), token: text(v.token), expires_at: integer(v.expires_at)};
}
export async function listPersonalTokens(offset = 0, signal?: AbortSignal): Promise<{items: PersonalToken[]; total: number}> {
  const v = object(await request(`/session/tokens?offset=${offset}&limit=20`, signal));
  if (!Array.isArray(v.items)) return invalid();
  return {total: integer(v.total), items: v.items.map(raw => {
    const item = object(raw);
    return {id: text(item.id), name: text(item.name, true), purpose: text(item.purpose), created_at: integer(item.created_at), expires_at: integer(item.expires_at)};
  })};
}
export async function revokePersonalToken(token_id: string): Promise<void> {
  const v = object(await request('/session/tokens/revoke', undefined, {token_id}));
  if (v.revoked !== true) invalid();
}
export interface UploadedFile {
  id: string;
  name: string;
  size_bytes: number;
  digest: string;
}
export interface ManagedWorker {
  worker_id: string;
  node: string;
  process_profiles: string[];
}
export interface DeploymentTargets {
  workers: ManagedWorker[];
  server: string;
  hub: string;
}
export interface WorkerDelivery {
  workers: {
    worker_id: string;
    state: "succeeded" | "failed";
    error?: string;
  }[];
}
export interface PublishedPackage {
  component: ResolvedComponent;
  role: PackageRole;
  published: boolean;
}
export interface PublishedDataset {
  component: ResolvedComponent;
  datasets: DatasetRef[];
}
export interface RegisteredCredential extends WorkerDelivery {
  credential_ref: string;
}
export interface TrainingJob {
  submission_id: string;
  state: "PENDING" | "RUNNING" | "SUCCEEDED" | "FAILED" | "STOPPED";
  start_time_ms: number | null;
  end_time_ms: number | null;
  stop_requested?: boolean;
  sampling_cancelled?: boolean;
  resources_released?: boolean;
}
interface OperationFields {
  id: string;
  state: "running" | "succeeded" | "failed" | "partial_failed" | "unknown";
  stage: string;
  created_at_ms: number;
  updated_at_ms: number;
  error?: string;
}
export type Operation = OperationFields &
  (
    | {
        kind: "package_validate" | "package_publish";
        result?: PublishedPackage;
      }
    | { kind: "dataset_publish"; result?: PublishedDataset }
    | { kind: "resource_enable"; result?: WorkerDelivery }
    | { kind: "credential_register"; result?: RegisteredCredential }
    | { kind: "training"; result?: TrainingJob }
    | { kind: "local_training"; result?: { training_id: string; training_attempt_id: string } }
  );
export interface OperationPage {
  operations: Operation[];
  next_offset?: number;
}
export interface TrainingSummary {
  framework?: "verl" | "slime";
  operation: Operation & { kind: "training" | "local_training" };
  name: string;
  mode: "sync" | "async";
}
export interface TrainingDetails extends TrainingSummary {
  local_execution?: boolean;
  current_attempt_id?: string;
  attempts?: { request: { attempt_id: string; checkpoint_path?: string; checkpoint_step?: number }; created_at_ms: number; observation?: { state?: string; metrics?: { step: number } } }[];
  observation_error?: string;
  observed_at_ms?: number;
  execution_config?: { source: "saved_launch_recipe"; trainer: JsonObject };
  configuration_error?: string;
  run: JsonObject;
  trainer: JsonObject;
  job?: TrainingJob;
  status_error?: string;
}
export interface MetricRecord {
  step: number;
  data: JsonObject;
}
export interface OutputPage<T> {
  has_more: boolean;
  records: T[];
  next_offset: number;
  reset: boolean;
}
export interface Checkpoint {
  step: number;
  path: string;
}
export const operationLabels: Record<Operation["kind"], string> = {
  package_validate: "代码构建校验",
  package_publish: "代码发布",
  dataset_publish: "数据发布",
  resource_enable: "节点资源准备",
  credential_register: "模型凭据交付",
  training: "训练提交",
  local_training: "本机训练登记",
};
export const operationStates: Record<Operation["state"], string> = {
  running: "处理中",
  succeeded: "操作已完成",
  failed: "失败",
  partial_failed: "部分失败",
  unknown: "结果待核对",
};
function role(value: unknown): PackageRole {
  return ["dataset", "agent", "tools"].includes(text(value))
    ? (value as PackageRole)
    : invalid();
}
function workerDelivery(value: unknown): WorkerDelivery {
  const v = object(value);
  const workers = array(v.workers, (value) => {
    const w = object(value),
      state = text(w.state);
    if (!["succeeded", "failed"].includes(state)) return invalid();
    return {
      worker_id: text(w.worker_id),
      state: state as "succeeded" | "failed",
      error: w.error === undefined ? undefined : text(w.error),
    };
  });
  if (
    !workers.length ||
    new Set(workers.map((w) => w.worker_id)).size !== workers.length
  )
    return invalid();
  return { workers };
}
function trainingJob(value: unknown, id: string): TrainingJob {
  const v = object(value),
    state = text(v.state) as TrainingJob["state"];
  if (
    v.submission_id !== id ||
    !["PENDING", "RUNNING", "SUCCEEDED", "FAILED", "STOPPED"].includes(state)
  )
    return invalid();
  return {
    submission_id: id,
    state,
    start_time_ms: v.start_time_ms == null ? null : integer(v.start_time_ms),
    end_time_ms: v.end_time_ms == null ? null : integer(v.end_time_ms),
    ...(v.stop_requested === undefined
      ? {}
      : { stop_requested: boolean(v.stop_requested) }),
    ...(v.resources_released === undefined ? {} : { resources_released: boolean(v.resources_released) }),
    ...(v.sampling_cancelled === undefined
      ? {}
      : { sampling_cancelled: boolean(v.sampling_cancelled) }),
  };
}
export function readOperation(value: unknown): Operation {
  const v = object(value),
    id = text(v.id),
    state = text(v.state) as Operation["state"];
  if (
    !["running", "succeeded", "failed", "partial_failed", "unknown"].includes(
      state,
    )
  )
    return invalid();
  const base: OperationFields = {
    id,
    state,
    stage: text(v.stage),
    created_at_ms: integer(v.created_at_ms),
    updated_at_ms: integer(v.updated_at_ms),
    ...(v.error === undefined ? {} : { error: text(v.error) }),
  };
  if (state === "succeeded" && v.result === undefined) return invalid();
  switch (v.kind) {
    case "package_validate":
    case "package_publish": {
      let result: PublishedPackage | undefined;
      if (v.result !== undefined) {
        const r = object(v.result);
        result = {
          component: component(r.component),
          role: role(r.role),
          published: boolean(r.published),
        };
        if (result.published !== (v.kind === "package_publish"))
          return invalid();
      }
      return { ...base, kind: v.kind, result };
    }
    case "dataset_publish": {
      let result: PublishedDataset | undefined;
      if (v.result !== undefined) {
        const r = object(v.result);
        result = {
          component: component(r.component),
          datasets: array(r.datasets, dataset),
        };
        if (
          !result.datasets.length ||
          new Set(result.datasets.map(datasetKey)).size !==
            result.datasets.length
        )
          return invalid();
      }
      return { ...base, kind: v.kind, result };
    }
    case "resource_enable":
    case "credential_register": {
      const result =
        v.result === undefined ? undefined : workerDelivery(v.result);
      if (
        state === "succeeded" &&
        result?.workers.some((worker) => worker.state !== "succeeded")
      )
        return invalid();
      return v.kind === "resource_enable"
        ? { ...base, kind: v.kind, result }
        : {
            ...base,
            kind: v.kind,
            result: result && {
              ...result,
              credential_ref: text(object(v.result).credential_ref),
            },
          };
    }
    case "local_training": {
      let result;
      if (v.result !== undefined) {
        const receipt = object(v.result);
        if (text(receipt.training_id) !== id) return invalid();
        result = { training_id: id, training_attempt_id: text(receipt.training_attempt_id) };
      }
      return { ...base, kind: v.kind, result };
    }
    case "training":
      return {
        ...base,
        kind: v.kind,
        result: v.result === undefined ? undefined : trainingJob(v.result, id),
      };
    default:
      return invalid();
  }
}
function operationPage(
  value: unknown,
  offset: number,
  limit: number,
): OperationPage {
  const v = object(value),
    operations = array(v.operations, readOperation);
  if (
    operations.length > limit ||
    new Set(operations.map((o) => o.id)).size !== operations.length
  )
    return invalid();
  return {
    operations,
    next_offset: cursor(v.next_offset, offset, operations.length),
  };
}
export async function getCapabilities(
  signal?: AbortSignal,
): Promise<Capabilities> {
  const v = object(await request("/capabilities", signal));
  return {
    training_frameworks: v.training_frameworks === undefined ? { verl: ["sync", "async"] } : Object.fromEntries(Object.entries(object(v.training_frameworks)).map(([name, modes]) => [name, array(modes, item => text(item))])),
    submissions: boolean(v.submissions),
    management: boolean(v.management),
    publication: boolean(v.publication),
    deployment: boolean(v.deployment),
    training: boolean(v.training),
    authorization_required: boolean(v.authorization_required),
    platform: v.platform === undefined ? false : boolean(v.platform),
    github_login: v.github_login === undefined ? false : boolean(v.github_login),
    session_authenticated: v.session_authenticated === undefined ? false : boolean(v.session_authenticated),
    local_training: v.local_training === undefined ? false : boolean(v.local_training),
    environment_publication: v.environment_publication === undefined ? false : boolean(v.environment_publication),
  };
}
export async function listPackages(
  kind: PackageRole,
  search = "",
  offset = 0,
  limit = 20,
  signal?: AbortSignal,
): Promise<ReleasePage> {
  pagination(offset, limit);
  const v = object(
    await request(
      "/packages?" +
        new URLSearchParams({
          role: kind,
          search,
          offset: String(offset),
          limit: String(limit),
        }),
      signal,
    ),
  );
  const releases = array(v.releases, (value) => {
    const manifest = jsonObject(value);
    return { id: text(manifest.id), version: text(manifest.version), manifest };
  });
  if (
    releases.length > limit ||
    new Set(releases.map((r) => JSON.stringify([r.id, r.version]))).size !==
      releases.length
  )
    return invalid();
  return {
    releases,
    next_offset: cursor(v.next_offset, offset, releases.length),
  };
}
export async function getPackageSource(
  reference: ResolvedComponent,
  signal?: AbortSignal,
): Promise<Record<string, string>> {
  const v = object(await request("/packages/source", signal, reference)),
    actual = component(v.component);
  if (
    actual.id !== reference.id ||
    actual.version !== reference.version ||
    actual.digest !== reference.digest
  )
    return invalid();
  const source = object(v.files),
    files: Record<string, string> = Object.create(null);
  for (const [name, content] of Object.entries(source))
    files[name] = text(content, true);
  return files;
}
export async function uploadArchive(
  file: File,
  signal?: AbortSignal,
): Promise<UploadedFile> {
  if (!file.size || file.size > 256 * 1024 * 1024)
    throw new ApiError("请选择不超过 256 MiB 的 ZIP 文件。", 400);
  const response = await fetch("/api/uploads", {
    method: "POST",
    credentials: "same-origin",
    cache: "no-store",
    signal,
    headers: {
      ...authorization(),
      "Content-Type": "application/zip",
      "X-Filename": encodeURIComponent(file.name),
    },
    body: file,
  });
  if (!response.ok)
    throw new ApiError(
      `上传失败（HTTP ${response.status}），请检查管理权限和存储空间。`,
      response.status,
    );
  if (
    !(response.headers.get("Content-Type") || "").includes("application/json")
  )
    return invalid();
  const v = object(await response.json());
  if (
    v.size_bytes !== file.size ||
    !/^sha256:[a-f0-9]{64}$/.test(text(v.digest))
  )
    return invalid();
  return {
    id: text(v.id),
    name: text(v.name),
    size_bytes: integer(v.size_bytes, 1),
    digest: text(v.digest),
  };
}
export async function deleteUpload(id: string): Promise<void> {
  const response = await fetch("/api/uploads/" + encodeURIComponent(id), {
    method: "DELETE",
    credentials: "same-origin",
    headers: authorization(),
  });
  if (!response.ok)
    throw new ApiError(
      `上传文件仍被未完成操作引用，或删除失败（HTTP ${response.status}）。`,
      response.status,
    );
}
export async function getDeploymentTargets(
  signal?: AbortSignal,
): Promise<DeploymentTargets> {
  const v = object(await request("/deployment/targets", signal));
  const workers = array(v.workers, (value) => {
    const w = object(value);
    return {
      worker_id: text(w.worker_id),
      node: text(w.name),
      process_profiles: array(w.process_profiles, (v) => text(v)),
    };
  });
  if (new Set(workers.map((w) => w.worker_id)).size !== workers.length)
    return invalid();
  return { workers, server: text(v.server), hub: text(v.hub) };
}
async function operationRequest(
  path: string,
  kind: Operation["kind"],
  body: unknown,
  key: string,
  signal?: AbortSignal,
): Promise<Operation> {
  if (!/^[A-Za-z0-9_-]{8,128}$/.test(key))
    throw new ApiError("操作身份无效。", 400);
  const value = readOperation(
    await request(path, signal, body, { "Idempotency-Key": key }),
  );
  if (value.id !== key || value.kind !== kind) return invalid();
  return value;
}
export type AuthorInput = { role: PackageRole } & (
  | { files: Record<string, string> }
  | { upload_id: string }
);
export async function publishPackage(
  input: AuthorInput,
  key: string,
  validateOnly = false,
  signal?: AbortSignal,
): Promise<Operation> {
  return operationRequest(
    validateOnly ? "/packages/validate" : "/packages/publish",
    validateOnly ? "package_validate" : "package_publish",
    input,
    key,
    signal,
  );
}
export async function publishDataset(
  uploadId: string,
  reference: ResolvedComponent,
  key: string,
  signal?: AbortSignal,
): Promise<Operation> {
  return operationRequest(
    "/datasets/publish",
    "dataset_publish",
    { upload_id: uploadId, component: reference },
    key,
    signal,
  );
}
export async function enableResource(
  input: {
    role: PackageRole;
    component: ResolvedComponent;
    worker_ids: string[];
    dataset?: DatasetRef;
    process_profiles?: string[];
  },
  key: string,
): Promise<Operation> {
  return operationRequest("/resources/enable", "resource_enable", input, key);
}
export async function registerCredential(
  secret: string,
  key: string,
): Promise<Operation> {
  return operationRequest(
    "/credentials",
    "credential_register",
    { secret },
    key,
  );
}
export async function getOperation(
  id: string,
  signal?: AbortSignal,
): Promise<Operation> {
  const value = readOperation(
    await request("/operations/" + encodeURIComponent(id), signal),
  );
  if (value.id !== id) return invalid();
  return value;
}
export async function listOperations(
  offset = 0,
  limit = 20,
  signal?: AbortSignal,
): Promise<OperationPage> {
  pagination(offset, limit);
  return operationPage(
    await request(
      "/operations?" +
        new URLSearchParams({ offset: String(offset), limit: String(limit) }),
      signal,
    ),
    offset,
    limit,
  );
}
export async function retryOperation(id: string): Promise<Operation> {
  const value = readOperation(
    await request(
      "/operations/" + encodeURIComponent(id) + "/retry",
      undefined,
      {},
    ),
  );
  if (value.id !== id) return invalid();
  return value;
}
export async function getTrainingTemplate(
  mode: "sync" | "async",
  signal?: AbortSignal,
  framework: "verl" | "slime" = "verl",
): Promise<JsonObject> {
  return jsonObject(
    object(await request("/trainings/templates?mode=" + mode + "&framework=" + framework, signal)).trainer,
  );
}
export async function createTraining(
  body: {
    name: string;
    run: JsonObject;
    trainer: JsonObject;
    mode: "sync" | "async";
    validation_run?: JsonObject;
    framework?: "verl" | "slime";
  },
  key: string,
): Promise<Operation> {
  return operationRequest("/trainings", "training", body, key);
}
export async function validateTraining(body: {
  run: JsonObject; trainer: JsonObject; mode: "sync" | "async";
  framework?: "verl" | "slime";
}): Promise<void> {
  const value = object(await request("/trainings/validate", undefined, body));
  if (value.valid !== true) invalid();
}
export async function getTraining(
  id: string,
  signal?: AbortSignal,
): Promise<TrainingDetails> {
  const v = object(
      await request("/trainings/" + encodeURIComponent(id), signal),
    ),
    operation = readOperation(v.operation),
    localExecution = v.local_execution === undefined ? false : boolean(v.local_execution),
    mode = text(v.mode);
  if (
    operation.kind !== (localExecution ? "local_training" : "training") ||
    operation.id !== id ||
    !["sync", "async"].includes(mode)
  )
    return invalid();
  return {
    operation,
    name: text(v.name, true),
    framework: v.framework === undefined ? undefined : (["verl", "slime"].includes(text(v.framework)) ? text(v.framework) as "verl" | "slime" : invalid()),
    mode: mode as "sync" | "async",
    run: jsonObject(v.run),
    trainer: jsonObject(v.trainer),
    local_execution: localExecution,
    current_attempt_id: v.current_attempt_id == null ? undefined : text(v.current_attempt_id),
    attempts: v.attempts === undefined ? [] : array(v.attempts, item => {
      const a = object(item), req = object(a.request), obs = a.observation == null ? undefined : object(a.observation);
      return { request: { attempt_id: text(req.attempt_id), checkpoint_path: req.checkpoint_path == null ? undefined : text(req.checkpoint_path), checkpoint_step: req.checkpoint_step == null ? undefined : integer(req.checkpoint_step) },
        created_at_ms: integer(a.created_at_ms), observation: obs ? { state: obs.state == null ? undefined : text(obs.state), metrics: obs.metrics == null ? undefined : { step: integer(object(obs.metrics).step) } } : undefined };
    }),
    execution_config:
      v.execution_config == null
        ? undefined
        : (() => {
            const cfg = object(v.execution_config);
            if (cfg.source !== "saved_launch_recipe") return invalid();
            return {
              source: "saved_launch_recipe" as const,
              trainer: jsonObject(cfg.trainer),
            };
          })(),
    configuration_error:
      v.configuration_error === undefined
        ? undefined
        : text(v.configuration_error),
    job: v.job === undefined ? undefined : trainingJob(v.job, id),
    observation_error:
      v.observation_error === undefined ? undefined : text(v.observation_error),
    observed_at_ms:
      v.observed_at_ms == null ? undefined : integer(v.observed_at_ms),
    status_error:
      v.status_error === undefined ? undefined : text(v.status_error),
  };
}
export async function stopTraining(
  id: string,
  cancelSampling: boolean,
): Promise<TrainingJob> {
  return trainingJob(
    await request("/trainings/" + encodeURIComponent(id) + "/stop", undefined, {
      cancel_sampling: cancelSampling,
    }),
    id,
  );
}
export async function getTrainingOutput(
  id: string,
  kind: "metrics",
  offset?: number,
  signal?: AbortSignal,
): Promise<OutputPage<MetricRecord>>;
export async function getTrainingOutput(
  id: string,
  kind: "logs",
  offset?: number,
  signal?: AbortSignal,
): Promise<OutputPage<string>>;
export async function getTrainingOutput(
  id: string,
  kind: "metrics" | "logs",
  offset = 0,
  signal?: AbortSignal,
): Promise<OutputPage<MetricRecord | string>> {
  integer(offset);
  const v = object(
    await request(
      "/trainings/" +
        encodeURIComponent(id) +
        "/" +
        kind +
        "?offset=" +
        offset +
        "&limit=100",
      signal,
    ),
  );
  const records = array(v.records, (value) => {
    if (kind === "logs") return text(value, true);
    const r = object(value);
    return { step: integer(r.step), data: jsonObject(r.data) };
  });
  const next = integer(v.next_offset),
    reset = boolean(v.reset);
  if (
    records.length > 100 ||
    (!reset && next < offset) ||
    (records.length > 0 && !reset && next === offset)
  )
    return invalid();
  const has_more = boolean(v.has_more);
  if (has_more && (!records.length || next <= (reset ? 0 : offset)))
    return invalid();
  return { records, next_offset: next, reset, has_more };
}
export async function getTrainingRuns(
  id: string,
  offset = 0,
  signal?: AbortSignal,
): Promise<{ run_ids: string[]; next_offset?: number }> {
  pagination(offset, 100);
  const v = object(
      await request(
        "/trainings/" +
          encodeURIComponent(id) +
          "/runs?offset=" +
          offset +
          "&limit=100",
        signal,
      ),
    ),
    run_ids = array(v.run_ids, (value) => text(value));
  if (run_ids.length > 100 || new Set(run_ids).size !== run_ids.length)
    return invalid();
  return {
    run_ids,
    next_offset: cursor(v.next_offset, offset, run_ids.length),
  };
}
export async function getTrainingCheckpoints(
  id: string,
  signal?: AbortSignal,
): Promise<Checkpoint[]> {
  const v = object(
    await request(
      "/trainings/" + encodeURIComponent(id) + "/checkpoints",
      signal,
    ),
  );
  return array(v.checkpoints, (value) => {
    const c = object(value);
    return { step: integer(c.step), path: text(c.path) };
  });
}

export async function readTrainingMetrics(
  id: string,
  offset: number,
  signal: AbortSignal,
  onPage: (page: OutputPage<MetricRecord>) => void,
  read: typeof getTrainingOutput = getTrainingOutput,
) {
  for (;;) {
    const page = await read(id, "metrics", offset, signal);
    if (signal.aborted) return;
    onPage(page);
    offset = page.next_offset;
    if (!page.has_more) return;
  }
}

export type PackageCatalogPage = {
  packages: { id: string; version_count: number }[];
  next_offset?: number;
};
export async function packageCatalog(
  role: PackageRole,
  search: string,
  offset: number,
  limit: number,
  signal?: AbortSignal,
  view: HubView = "all",
): Promise<PackageCatalogPage> {
  pagination(offset, limit);
  const v = object(
    await request(
      "/packages/catalog?" +
        new URLSearchParams({
          ...(view === "all" ? {} : { view }),
          role,
          search,
          offset: String(offset),
          limit: String(limit),
        }),
      signal,
    ),
  );
  const packages = array(v.packages, (value) => {
    const row = object(value);
    return { id: text(row.id), version_count: integer(row.version_count, 1) };
  });
  if (
    packages.length > limit ||
    new Set(packages.map((row) => row.id)).size !== packages.length
  )
    return invalid();
  return {
    packages,
    next_offset: cursor(v.next_offset, offset, packages.length),
  };
}

export type HubView = "all" | "public" | "mine";

export async function getStorageQuota(signal?: AbortSignal) {
  const v = object(await request("/quota", signal)), policy = object(v.policy), images = object(v.image_storage);
  return {
    resultBytes: integer(v.result_charged_bytes), resultLimit: integer(policy.max_result_bytes, 1),
    imageBytes: integer(images.charged_bytes), imageLimit: integer(policy.max_image_bytes, 1),
    resultDays: integer(policy.result_retention_days, 1), imageDays: integer(policy.image_retention_days, 1),
    reservedImages: integer(images.reserved_images), expiredImages: integer(images.expired_images),
  };
}
