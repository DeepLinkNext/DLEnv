import * as api from "./api";

export interface DatasetGroup {
  id: string;
  versions: { revision: string; partitions: api.DatasetSummary[] }[];
  splits: string[];
}

// Group only complete catalog metadata, never a single page or similar names.
// Sample payloads and manifests remain lazy reads in the existing detail view.
export async function readDatasetCatalog(
  signal: AbortSignal,
): Promise<DatasetGroup[]> {
  const groups = new Map<string, DatasetGroup>();
  const versions = new Map<
    string,
    Map<string, DatasetGroup["versions"][number]>
  >();
  const seen = new Set<string>();
  let offset: number | undefined = 0;
  while (offset !== undefined) {
    const page = await api.listDatasets("", offset, 100, signal);
    if (signal.aborted) throw new DOMException("Aborted", "AbortError");
    for (const row of page.datasets) {
      const key = api.datasetKey(row.dataset);
      if (seen.has(key)) throw Error("目录在读取时发生变化，请刷新重试。");
      seen.add(key);
      const { id, revision, split } = row.dataset;
      if (!groups.has(id)) {
        groups.set(id, { id, versions: [], splits: [] });
        versions.set(id, new Map());
      }
      const group = groups.get(id)!;
      const releases = versions.get(id)!;
      if (!releases.has(revision)) {
        const version = { revision, partitions: [] as api.DatasetSummary[] };
        releases.set(revision, version);
        group.versions.push(version);
      }
      releases.get(revision)!.partitions.push(row);
      if (!group.splits.includes(split)) group.splits.push(split);
    }
    offset = page.next_offset;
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
