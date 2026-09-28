import { useEffect, useState } from "react";
import { Download } from "lucide-react";
import { download } from "./domain";
import { Button, Notice } from "./ui";
type ComponentSourceFiles = {
  root: string;
  entry: string;
  files: Record<string, string>;
};
export function ComponentSource({
  id,
  files,
}: {
  id: string;
  files?: Record<string, string>;
}) {
  const [source, setSource] = useState<ComponentSourceFiles | null>(null);
  const [file, setFile] = useState("");
  const [error, setError] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setError(false);
    if (files) {
      const entry =
        Object.keys(files).find((p) => p.endsWith(".py")) ||
        Object.keys(files)[0] ||
        "";
      setSource({ root: "本地发布快照", entry, files });
      setFile(entry);
      return () => controller.abort();
    }
    setSource(null);
    fetch(`./component-sources/${id}.json`, {
      signal: controller.signal,
    })
      .then((response) => {
        if (!response.ok) throw new Error("Source unavailable");
        return response.json() as Promise<ComponentSourceFiles>;
      })
      .then((data) => {
        if (controller.signal.aborted) return;
        setSource(data);
        setFile(data.entry);
      })
      .catch(() => {
        if (!controller.signal.aborted) setError(true);
      });
    return () => controller.abort();
  }, [id, attempt, files]);
  if (error)
    return (
      <Notice>
        源码加载失败。
        <Button onClick={() => setAttempt(attempt + 1)}>重试</Button>
      </Notice>
    );
  if (!source)
    return (
      <p role="status" className="muted">
        正在加载源码…
      </p>
    );
  const content = source.files[file] ?? "";
  const lines = content
    ? content.split("\n").length - (content.endsWith("\n") ? 1 : 0)
    : 0;
  return (
    <>
      <p className="list-note">
        仓库快照 · {source.root} · {Object.keys(source.files).length}{" "}
        个文件。包含本包源码，外部依赖不在此展开。
      </p>
      <div className="component-source">
        <select
          className="component-source-select"
          aria-label="选择源码文件"
          value={file}
          onChange={(event) => setFile(event.target.value)}
        >
          {Object.keys(source.files)
            .sort()
            .map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
        </select>
        <nav className="component-source-files" aria-label="源码文件">
          {Object.keys(source.files)
            .sort()
            .map((name) => (
              <button
                key={name}
                className={file === name ? "active" : ""}
                aria-current={file === name ? "true" : undefined}
                onClick={() => setFile(name)}
                title={name}
              >
                {name}
              </button>
            ))}
        </nav>
        <section className="component-source-content">
          <div className="component-source-toolbar">
            <span title={file}>{file}</span>
            <Button onClick={() => download(file.split("/").pop()!, content)}>
              <Download size={14} />
              下载文件
            </Button>
          </div>
          <pre
            className="component-source-code"
            tabIndex={0}
            aria-label="完整源码"
            key={file}
          >
            <code>{content}</code>
          </pre>
          <div className="component-source-status">
            {lines} 行 · 完整文件 · 只读
          </div>
        </section>
      </div>
    </>
  );
}
