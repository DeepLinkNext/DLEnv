// Development-only fixture. Does not read or write the app store/localStorage.
import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { WorkerTable, SlotUsage } from "../src/Workers";
import { Worker, initialWorkers, enableResource } from "../src/domain";
import { Button, Modal, Panel } from "../src/ui";
import "../src/styles.css";
const fixture: Worker[] = Array.from({length: 10000}, (_, index) => ({
  ...initialWorkers[index % 4],
  id: `worker-${String(index + 1).padStart(5, "0")}`,
  host: `compute-${String(index + 1).padStart(5, "0")}`,
  state: index % 100 === 99 ? "stale" : index % 50 === 49 ? "draining" : "ready",
  capacity: 10000,
  available: index % 10 === 9 ? 0 : 7500 - index % 5000,
}));
const resource = {kind: "tool" as const, id: "tools/workspace", version: "1.0.0"};
function ScalePreview() {
  const [workers, setWorkers] = useState(fixture);
  const [selecting, setSelecting] = useState(false);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [opened, setOpened] = useState("");
  const worker = workers.find((w) => w.id === opened);
  return <main style={{padding: "24px", margin: 0, width: "100%"}}>
    <h1>规模验收：10,000 Worker</h1>
    <p>每台 10,000 槽位 · 总容量 1 亿 · 独立测试数据，不写入工作空间。</p>
    <div className="actions" style={{marginBottom:16}}>
      <Button onClick={() => setSelecting(!selecting)}>{selecting ? "返回节点列表" : "切换为选择模式"}</Button>
      {selecting && <Button disabled={!selectedIds.length} onClick={() => {
        const ids = new Set(selectedIds);
        setWorkers((items) => items.map((w) => ids.has(w.id) ? enableResource(w, resource) : w));
        setSelectedIds([]);
      }}>启用所选节点</Button>}
    </div>
    <Panel><WorkerTable key={String(selecting)} workers={workers} onOpen={selecting ? undefined : setOpened} selection={selecting ? {resource,ids:selectedIds,onChange:setSelectedIds} : undefined}/></Panel>
    {worker && <Modal title={worker.id} onClose={() => setOpened("")}><SlotUsage worker={worker}/></Modal>}
  </main>;
}
createRoot(document.getElementById("root")!).render(<ScalePreview/>);
