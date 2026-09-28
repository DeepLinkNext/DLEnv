import { useMemo, useState } from "react";
import { Worker, ResourcePublication, hasResource, number } from "./domain";
import { Badge, Button, Empty, SearchBox } from "./ui";
const workerNames = new Intl.Collator(undefined, { numeric: true });

export function SlotUsage({ worker }: { worker: Worker }) {
  const capacity = Math.max(0, worker.capacity);
  const available = Math.max(0, Math.min(capacity, worker.available));
  const used = capacity - available;
  const percent = capacity ? Math.round((used / capacity) * 100) : 0;
  return (
    <div className="worker-slots">
      <div>
        <span>
          {number(used)} <span className="muted">/ {number(capacity)}</span>
        </span>
        <small>{percent}%</small>
      </div>
      <progress
        aria-label={`${worker.id} 槽位占用`}
        value={used}
        max={capacity || 1}
      />
      <small className="muted">空闲 {number(available)}</small>
    </div>
  );
}

// Cluster browsing and resource enablement share the same bounded row rendering.
export function WorkerTable({
  workers,
  initialBackend = "all",
  onOpen,
  selection,
}: {
  workers: Worker[];
  initialBackend?: string;
  onOpen?: (id: string) => void;
  selection?: {
    resource: ResourcePublication;
    ids: string[];
    onChange: (ids: string[]) => void;
    disabled?: boolean;
  };
}) {
  const [search, setSearch] = useState("");
  const [backend, setBackend] = useState(initialBackend);
  const [state, setState] = useState("all");
  const [availability, setAvailability] = useState("all");
  const [sort, setSort] = useState("id");
  const [onlySelected, setOnlySelected] = useState(false);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [jump, setJump] = useState("");
  const selected = useMemo(
    () => new Set(selection?.ids || []),
    [selection?.ids],
  );
  const filtered = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return workers
      .filter(
        (w) =>
          (!needle || `${w.id} ${w.host}`.toLowerCase().includes(needle)) &&
          (backend === "all" ||
            w.backend.some((b) => b.toLowerCase() === backend)) &&
          (state === "all" || w.state === state) &&
          (availability === "all" ||
            (availability === "available"
              ? w.available > 0
              : w.available <= 0)) &&
          (!onlySelected || selected.has(w.id)),
      )
      .sort((a, b) => {
        const compare =
          sort === "capacity"
            ? b.capacity - a.capacity
            : sort === "available"
              ? b.available - a.available
              : sort === "usage"
                ? (b.capacity ? (b.capacity - b.available) / b.capacity : 0) -
                  (a.capacity ? (a.capacity - a.available) / a.capacity : 0)
                : 0;
        return compare || workerNames.compare(a.id, b.id);
      });
  }, [
    workers,
    search,
    backend,
    state,
    availability,
    sort,
    onlySelected,
    selected,
  ]);
  const pages = Math.max(1, Math.ceil(filtered.length / pageSize));
  const current = Math.min(page, pages);
  const rows = filtered.slice((current - 1) * pageSize, current * pageSize);
  const selectable = (w: Worker) =>
    !!selection && w.state === "ready" && !hasResource(w, selection.resource);
  const availableIds = rows.filter(selectable).map((w) => w.id);
  const allPageSelected =
    availableIds.length > 0 && availableIds.every((id) => selected.has(id));
  const filterChange = (update: () => void) => {
    update();
    setPage(1);
    setJump("");
  };
  const jumpPage = () => {
    const next = Number(jump);
    if (Number.isInteger(next) && next >= 1 && next <= pages) {
      setPage(next);
      setJump("");
    }
  };
  return (
    <div className="worker-browser">
      <div className="worker-filters">
        <SearchBox
          value={search}
          onChange={(v) => filterChange(() => setSearch(v))}
          placeholder="搜索 Worker 名称或主机"
        />
        <select
          aria-label="Worker 状态筛选"
          value={state}
          onChange={(e) => filterChange(() => setState(e.target.value))}
        >
          <option value="all">全部状态</option>
          <option value="ready">就绪</option>
          <option value="draining">排空中</option>
          <option value="stale">状态超时</option>
        </select>
        <select
          aria-label="执行后端筛选"
          value={backend}
          onChange={(e) => filterChange(() => setBackend(e.target.value))}
        >
          <option value="all">全部后端</option>
          <option value="process">Process</option>
          <option value="docker">Docker</option>
          <option value="podman">Podman</option>
        </select>
        <select
          aria-label="槽位筛选"
          value={availability}
          onChange={(e) => filterChange(() => setAvailability(e.target.value))}
        >
          <option value="all">全部槽位</option>
          <option value="available">有空闲槽位</option>
          <option value="full">无空闲槽位</option>
        </select>
        <select
          aria-label="Worker 排序"
          value={sort}
          onChange={(e) => filterChange(() => setSort(e.target.value))}
        >
          <option value="id">按名称排序</option>
          <option value="usage">占用比例从高到低</option>
          <option value="capacity">总槽位从多到少</option>
          <option value="available">空闲槽位从多到少</option>
        </select>
      </div>
      {selection && (
        <div className="worker-selection-bar">
          <span>已选 {number(selection.ids.length)} 个 Worker</span>
          <Button
            disabled={selection.disabled || !availableIds.length}
            onClick={() =>
              selection.onChange(
                allPageSelected
                  ? selection.ids.filter((id) => !availableIds.includes(id))
                  : [...new Set([...selection.ids, ...availableIds])],
              )
            }
          >
            {allPageSelected ? "取消本页选择" : "选择本页可用节点"}
          </Button>
          <Button
            disabled={selection.disabled || !selection.ids.length}
            onClick={() => selection.onChange([])}
          >
            清空选择
          </Button>
          <label>
            <input
              type="checkbox"
              checked={onlySelected}
              onChange={(e) =>
                filterChange(() => setOnlySelected(e.target.checked))
              }
            />
            仅看已选
          </label>
        </div>
      )}
      <div className="table-wrap worker-table-scroll">
        <table
          className="worker-table"
          aria-label={selection ? "选择 Worker" : "Worker 列表"}
        >
          <thead>
            <tr>
              {selection && <th>选择</th>}
              <th>Worker / 主机</th>
              <th>状态</th>
              <th>槽位占用 / 总量</th>
              <th>执行后端</th>
              {!selection && (
                <>
                  <th>已准备资源</th>
                  <th>最近更新</th>
                </>
              )}
              {selection && <th>启用状态</th>}
              {onOpen && <th>操作</th>}
            </tr>
          </thead>
          <tbody>
            {rows.map((w) => (
              <tr key={w.id}>
                {selection && (
                  <td>
                    <input
                      type="checkbox"
                      aria-label={`选择 ${w.id}`}
                      checked={selected.has(w.id)}
                      disabled={selection.disabled || !selectable(w)}
                      onChange={(e) =>
                        selection.onChange(
                          e.target.checked
                            ? [...selection.ids, w.id]
                            : selection.ids.filter((id) => id !== w.id),
                        )
                      }
                    />
                  </td>
                )}
                <td>
                  {onOpen ? (
                    <button
                      className="text-button"
                      onClick={() => onOpen(w.id)}
                    >
                      {w.id}
                    </button>
                  ) : (
                    <span>{w.id}</span>
                  )}
                  <small className="cell-sub">{w.host}</small>
                </td>
                <td>
                  <Badge value={w.state} />
                </td>
                <td>
                  <SlotUsage worker={w} />
                </td>
                <td>{w.backend.join(" / ")}</td>
                {!selection && (
                  <>
                    <td>
                      <div className="worker-resource-counts">
                        {(
                          [
                            ["dataset", "数据集"],
                            ["agent", "智能体"],
                            ["tool", "工具"],
                          ] as const
                        ).map(([kind, label]) => (
                          <span key={kind}>
                            {label}{" "}
                            <b>
                              {number(
                                w.components.filter((r) => r.kind === kind)
                                  .length,
                              )}
                            </b>
                          </span>
                        ))}
                      </div>
                    </td>
                    <td>{w.seen}</td>
                  </>
                )}
                {selection && (
                  <td>
                    {hasResource(w, selection.resource)
                      ? "已启用"
                      : w.state !== "ready"
                        ? "当前不可启用"
                        : "未启用"}
                  </td>
                )}
                {onOpen && (
                  <td>
                    <Button
                      aria-label={`查看 ${w.id} 详情`}
                      onClick={() => onOpen(w.id)}
                    >
                      详情
                    </Button>
                  </td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
        {!rows.length && <Empty title="没有符合条件的 Worker" />}
      </div>
      <div className="table-footer worker-pagination">
        <span>
          共 {number(filtered.length)} / {number(workers.length)} 个 ·{" "}
          {filtered.length ? number((current - 1) * pageSize + 1) : 0}–
          {number(Math.min(current * pageSize, filtered.length))}
        </span>
        <div>
          <select
            aria-label="每页 Worker 数量"
            value={pageSize}
            onChange={(e) =>
              filterChange(() => setPageSize(Number(e.target.value)))
            }
          >
            {[20, 50, 100].map((n) => (
              <option key={n} value={n}>
                {n} 条 / 页
              </option>
            ))}
          </select>
          <Button
            aria-label="Worker 上一页"
            disabled={current === 1}
            onClick={() => {
              setPage(current - 1);
              setJump("");
            }}
          >
            上一页
          </Button>
          <span>
            {current} / {number(pages)}
          </span>
          <Button
            aria-label="Worker 下一页"
            disabled={current >= pages}
            onClick={() => {
              setPage(current + 1);
              setJump("");
            }}
          >
            下一页
          </Button>
          <input
            aria-label="跳转到 Worker 页码"
            type="number"
            min={1}
            max={pages}
            placeholder="页码"
            value={jump}
            onChange={(e) => setJump(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") jumpPage();
            }}
          />
          <Button
            disabled={
              !jump ||
              !Number.isInteger(Number(jump)) ||
              Number(jump) < 1 ||
              Number(jump) > pages
            }
            onClick={jumpPage}
          >
            跳转
          </Button>
        </div>
      </div>
    </div>
  );
}
