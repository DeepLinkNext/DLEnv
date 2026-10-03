import * as api from "./api";

export interface DatasetGroup {
  id: string;
  versions: {
    key: string;
    id: string;
    revision: string;
    partitions: api.DatasetSummary[];
  }[];
  splits: string[];
}

// Immutable fixed references can reuse validated package identities across refreshes.
const bindings = new Map<string, string>();
export async function readDatasetCatalog(
  signal: AbortSignal,
  onProgress?: (
    groups: DatasetGroup[],
    resolved: number,
    total: number,
  ) => void,
): Promise<DatasetGroup[]> {
  const rows: api.DatasetSummary[] = [];
  const seen = new Set<string>();
  let offset: number | undefined = 0;
  while (offset !== undefined) {
    const page = await api.listDatasets("", offset, 100, signal);
    if (signal.aborted) throw new DOMException("Aborted", "AbortError");
    for (const row of page.datasets) {
      const key = api.datasetKey(row.dataset);
      if (seen.has(key)) throw Error("目录在读取时发生变化，请刷新重试。");
      seen.add(key);
      rows.push(row);
    }
    offset = page.next_offset;
  }
  const report = () =>
    onProgress?.(
      groupRows(rows),
      rows.filter((row) => bindings.has(api.datasetKey(row.dataset))).length,
      rows.length,
    );
  report();
  // Resolve explicit package ownership; similar publication names are not evidence.
  let next = 0;
  let failed = false;
  await Promise.all(
    Array.from({ length: Math.min(4, rows.length) }, async () => {
      while (next < rows.length && !failed) {
        if (signal.aborted) throw new DOMException("Aborted", "AbortError");
        const row = rows[next++];
        const key = api.datasetKey(row.dataset);
        if (!bindings.has(key)) {
          try {
            const component = await api.getDatasetComponent(
              row.dataset,
              signal,
            );
            if (signal.aborted) throw new DOMException("Aborted", "AbortError");
            bindings.set(key, component.id);
            report();
          } catch (e) {
            failed = true;
            throw e;
          }
        }
      }
    }),
  );
  return groupRows(rows);
}

function groupRows(rows: api.DatasetSummary[]): DatasetGroup[] {
  const groups = new Map<string, DatasetGroup>();
  const versions = new Map<
    string,
    Map<string, DatasetGroup["versions"][number]>
  >();
  for (const row of rows) {
    const owner = bindings.get(api.datasetKey(row.dataset)) || row.dataset.id;
    const { id, revision, split } = row.dataset;
    if (!groups.has(owner)) {
      groups.set(owner, { id: owner, versions: [], splits: [] });
      versions.set(owner, new Map());
    }
    const group = groups.get(owner)!;
    const releases = versions.get(owner)!;
    const key = JSON.stringify([id, revision]);
    if (!releases.has(key)) {
      const version = {
        key,
        id,
        revision,
        partitions: [] as api.DatasetSummary[],
      };
      releases.set(key, version);
      group.versions.push(version);
    }
    releases.get(key)!.partitions.push(row);
    if (!group.splits.includes(split)) group.splits.push(split);
  }
  return [...groups.values()];
}

export type DatasetCategory = "unclassified" | "regular" | "validation";
export const categoryLabels: Record<DatasetCategory, string> = {
  unclassified: "未分类",
  regular: "常用数据",
  validation: "临时验证",
};
const preferenceKey = "uenv.dataset-list.categories.v1";
export function readDatasetCategories(): Record<string, DatasetCategory> {
  try {
    const value: unknown = JSON.parse(
      localStorage.getItem(preferenceKey) || "{}",
    );
    if (!value || typeof value !== "object" || Array.isArray(value)) return {};
    return Object.fromEntries(
      Object.entries(value).filter(
        ([, category]) => category === "regular" || category === "validation",
      ),
    );
  } catch {
    return {};
  }
}
export function saveDatasetCategories(value: Record<string, DatasetCategory>) {
  localStorage.setItem(preferenceKey, JSON.stringify(value));
}
export const shortRevision = (revision: string) =>
  revision.replace(/^sha256:/, "").slice(0, 12);
