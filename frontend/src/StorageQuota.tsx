import { useEffect, useState } from "react";
import { getStorageQuota } from "./api";
import { Button, Notice } from "./ui";

const bytes = (n: number) => `${(n / 1024 ** 3).toLocaleString("zh-CN", { maximumFractionDigits: 3 })} GiB`;
export function StorageQuota() {
  const [value, setValue] = useState<Awaited<ReturnType<typeof getStorageQuota>>>();
  const [error, setError] = useState("");
  const [revision, refresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setValue(undefined); setError("");
    void getStorageQuota(controller.signal).then(setValue).catch(e => {
      if (!controller.signal.aborted) setError(e instanceof Error ? e.message : "读取失败");
    });
    return () => controller.abort();
  }, [revision]);
  return <section>
    <h3>存储额度与保留期</h3>
    <Button onClick={() => refresh(v => v + 1)}>刷新占用</Button>
    {error && <Notice tone="red">存储状态未能确认：{error}</Notice>}
    {!value && !error && <p>正在读取…</p>}
    {value && <>
      <p>结果文件：{bytes(value.resultBytes)} / {bytes(value.resultLimit)}。新上传结果最多保留 {value.resultDays} 天；任务 YAML 指定更短期限时采用较短期限。</p>
      <p>镜像：{bytes(value.imageBytes)} / {bytes(value.imageLimit)}。未发布导入保留 {value.imageDays} 天；{value.reservedImages} 个导入尚未确认完成，{value.expiredImages} 个已过保留期。</p>
      <Notice>占用包含未完成传输的预留额度，到期后完成回收才核减。已发布版本引用的镜像继续保留，归档不会删除镜像。镜像额度按压缩内容计量，不能代表 Registry 磁盘实际占用；底层共享层由 Registry 回收。</Notice>
      <p className="muted">任务记录和评分继续保留，数据库元数据和内联答案不计入文件额度。本机模型、检查点和已下载文件由你管理，不计入这些额度。</p>
    </>}
  </section>;
}
