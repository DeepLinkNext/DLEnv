import type { HubView } from "./api";
import { Tabs } from "./ui";

export function HubViewTabs({ value, onChange }: { value: HubView; onChange: (view: HubView) => void }) {
  return <Tabs value={value} onChange={view => onChange(view as HubView)} items={[
    { id: "all", label: "可用资源" },
    { id: "public", label: "公共 Hub" },
    { id: "mine", label: "当前空间" },
  ]} />;
}
