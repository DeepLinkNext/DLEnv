import { useState } from "react";
import { Download } from "lucide-react";
import { download } from "./domain";
import { Button, Empty } from "./ui";

// Callers provide either an explicit author draft or a verified fixed-version
// archive. A failed Hub query never falls back to the current repository files.
export function ComponentSource({
  id,
  files,
  origin = "作者项目文件",
}: {
  id: string;
  files: Record<string, string>;
  origin?: string;
}) {
  const [selected, setSelected] = useState("");
  const names = Object.keys(files).sort(),
    file = selected in files ? selected : names[0];
  if (!file) return <Empty title="这个版本没有可展示的文本源码" />;
  return (
    <div className="source-browser">
      <div className="code-head">
        <span>
          {origin} · {id}
        </span>
        <Button
          onClick={() =>
            download(file.split("/").pop() || "source.txt", files[file])
          }
        >
          <Download size={14} />
          导出文件
        </Button>
      </div>
      <select
        aria-label="源码文件"
        value={file}
        onChange={(e) => setSelected(e.target.value)}
      >
        {names.map((name) => (
          <option key={name}>{name}</option>
        ))}
      </select>
      <pre className="source-code">{files[file]}</pre>
    </div>
  );
}
