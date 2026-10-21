import type { HubView } from "./api";
import { Tabs } from "./ui";

export function HubViewTabs({ value, onChange, resourceLabel }: { value: HubView; onChange: (view: HubView) => void; resourceLabel: string }) {
  return <Tabs value={value} onChange={view => onChange(view as HubView)} items={[
    { id: "public", label: `公共${resourceLabel}` },
    { id: "mine", label: `我的${resourceLabel}` },
  ]} />;
}
