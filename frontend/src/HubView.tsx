import type { HubView } from "./api";
import { Tabs } from "./ui";

export function HubViewTabs({ value, onChange, mineLabel }: { value: HubView; onChange: (view: HubView) => void; mineLabel: string }) {
  return <Tabs value={value} onChange={view => onChange(view as HubView)} items={[
    { id: "public", label: "公共 Hub" },
    { id: "mine", label: mineLabel },
  ]} />;
}
