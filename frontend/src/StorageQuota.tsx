import { useEffect, useState } from "react";
import { RefreshCw, FileText, Box } from "lucide-react";
import { getStorageQuota } from "./api";
import { go } from "./domain";
import { Button, Notice, Progress } from "./ui";

const bytes = (n: number) => `${(n / 1024 ** 3).toLocaleString("zh-CN", { maximumFractionDigits: 3 })} GiB`;
export function StorageQuota({ onNavigate }: { onNavigate?: () => void }) {
  const [value, setValue] = useState<Awaited<ReturnType<typeof getStorageQuota>>>();
  const [error, setError] = useState("");
  const [revision, refresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setValue(undefined); setError("");
    void getStorageQuota(controller.signal).then(v => { if (!controller.signal.aborted) setValue(v); }).catch(e => {
      if (!controller.signal.aborted) setError(e instanceof Error ? e.message : "读取失败");
    });
    return () => controller.abort();
  }, [revision]);
  const navigate = (path: string) => { onNavigate?.(); go(path); };
  return <section className="settings-section">
    <div className="settings-row"><div className="settings-heading"><h3>用量与存储</h3><p>当前工作空间在平台保存的文件。</p></div>
      <Button disabled={!value && !error} aria-label="刷新用量" onClick={() => refresh(v => v + 1)}><RefreshCw size={16} /></Button></div>
    {error && <Notice tone="red">存储状态未能确认：{error}</Notice>}
    {!value && !error && <p>正在读取…</p>}
    {value && <>
      <div className="storage-card"><div className="settings-row"><h4><FileText size={18} />结果文件</h4><span>{bytes(value.resultBytes)} / {bytes(value.resultLimit)}</span></div>
        <Progress value={value.resultBytes} total={value.resultLimit} label={false} />
        <p>结果文件最多保留 {value.resultDays} 天，到期后自动回收。</p>
        <Button onClick={() => navigate("/runs")}>查看任务结果</Button></div>
      <div className="storage-card"><div className="settings-row"><h4><Box size={18} />环境镜像</h4><span>{bytes(value.imageBytes)} / {bytes(value.imageLimit)}</span></div>
        <Progress value={value.imageBytes} total={value.imageLimit} label={false} />
        <p>已发布环境使用的镜像持续保留；未发布的导入最多保留 {value.imageDays} 天。</p>
        {(value.reservedImages > 0 || value.expiredImages > 0) && <p className="muted">{value.reservedImages} 个导入待确认 · {value.expiredImages} 个导入已到期</p>}
        <Button onClick={() => navigate("/datasets")}>查看环境数据</Button></div>
      <details className="storage-rules"><summary>了解存储规则</summary>
        <p>如果任务配置了更短的结果保留时间，则采用较短期限。文件到期后，任务记录和评分仍然保留。</p>
        <p>用量包含上传预留空间，完成回收后释放。已发布版本引用的镜像继续保留，归档环境不会删除镜像。</p>
        <p>镜像用量按压缩内容计算。本机模型、训练检查点和已下载文件由你管理，不占用平台额度。</p>
      </details>
    </>}
  </section>;
}
