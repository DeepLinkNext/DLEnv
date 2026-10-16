import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parse } from "yaml";
// In the repository this script lives at frontend/extract-source.mjs.
// An explicit source root also supports an independently reviewed snapshot.
const sourceArgument = process.argv.slice(2).find(value => !value.startsWith("--"));
const manualOnly = process.argv.includes("--manual-only");
const source = sourceArgument
  ? path.resolve(sourceArgument)
  : path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
if (!fs.existsSync(path.join(source, "packages/datasets/gsm8k/package.yaml"))) {
  throw new Error("找不到 UEnv 源码根目录；请在 frontend 下运行 npm run extract-source -- <源码根目录>");
}
const read = (p) => fs.readFileSync(path.join(source, p), "utf8").replaceAll("\r\n", "\n");
const yaml = (p) => parse(read(p));
const manual = {};
function walk(dir) {
  for (const item of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, item.name);
    if (item.isDirectory()) walk(p);
    else if (item.name.endsWith(".md"))
      manual[
        path.relative(path.join(source, "docs/user"), p).replaceAll("\\", "/")
      ] = fs
        .readFileSync(p, "utf8")
        .replaceAll("\r\n", "\n")
        .replaceAll("15 秒心跳期限", "节点状态超过 15 秒未更新即视为超时的规则")
        .replaceAll("心跳", "状态更新");
  }
}
walk(path.join(source, "docs/user"));
fs.writeFileSync("public/manual/content.json", JSON.stringify(manual));
if (manualOnly) {
  const generated = JSON.parse(fs.readFileSync("src/generated/source.json", "utf8"));
  generated.manual = Object.fromEntries(Object.keys(manual).map(key => [key, ""]));
  fs.writeFileSync("src/generated/source.json", JSON.stringify(generated, null, 2));
  console.log(`Extracted ${Object.keys(manual).length} manual pages.`);
  process.exit(0);
}
const datasets = [
  "gsm8k",
  "pubmedqa",
  "olymmath",
  "scitab",
  "dscodebench",
  "swe_verified",
  "swe_lite",
  "swe_pro",
  "swe_smith",
];
// Keep package implementations separate from developer tutorial templates.
fs.mkdirSync("public/component-sources", { recursive: true });
for (const [id, root, entry] of [
  ["plain", "packages/agents/plain_agent", "src/uenv_plain_agent/agent.py"],
  [
    "openhands",
    "packages/agents/openhands",
    "src/uenv_openhands_agent/agent.py",
  ],
  ["arithmetic", "packages/tools/arithmetic", "src/uenv_arithmetic/tools.py"],
  [
    "workspace",
    "packages/tools/workspace",
    "src/uenv_workspace_tools/tools.py",
  ],
  ...datasets.map((name) => {
    const root = `packages/datasets/${name}`;
    const entry = yaml(
      `${root}/package.yaml`,
    ).entrypoints.dataset_adapter.split(":")[0];
    return [`dataset-${name}`, root, `src/${entry.replaceAll(".", "/")}.py`];
  }),
]) {
  const files = {};
  function collect(dir = "") {
    for (const item of fs.readdirSync(path.join(source, root, dir), {
      withFileTypes: true,
    })) {
      const relative = dir ? `${dir}/${item.name}` : item.name;
      if (item.isDirectory()) {
        if (
          !/^(build|dist|__pycache__|\.git|\.venv)$/.test(item.name) &&
          !item.name.endsWith(".egg-info")
        )
          collect(relative);
      } else if (/\.(py|yaml|yml|toml|md|json|txt)$/.test(item.name)) {
        files[relative] = read(`${root}/${relative}`);
      }
    }
  }
  collect();
  if (!(entry in files))
    throw new Error(`Missing component entry: ${root}/${entry}`);
  fs.writeFileSync(
    `public/component-sources/${id}.json`,
    JSON.stringify({ root, entry, files }),
  );
}
const examples = {};
fs.mkdirSync("public/data-sources", { recursive: true });
for (const name of datasets) {
  const base = `examples/datasets/${name}`;
  examples[name] = {};
  examples[name].package = yaml(`packages/datasets/${name}/package.yaml`);
  for (const kind of ["evaluation", "collection", "train", "dataset"]) {
    const p = `${base}/${kind}.yaml`;
    if (fs.existsSync(path.join(source, p))) examples[name][kind] = yaml(p);
  }
  const p = `${base}/source.json`;
  if (fs.existsSync(path.join(source, p))) {
    const full = JSON.parse(read(p));
    fs.writeFileSync(
      `public/data-sources/${name}.json`,
      JSON.stringify(full, null, 2),
    );
    examples[name].source = {
      name: full.name,
      upstream: full.upstream,
      partitions: full.partitions,
      splits: full.splits,
      files_count: full.files?.length || 0,
      companions_count: full.companions?.length || 0,
    };
  }
}
const configs = {};
for (const name of fs
  .readdirSync(path.join(source, "deploy/config"))
  .filter((n) => n.endsWith(".yaml")))
  configs[name] = yaml(`deploy/config/${name}`);
const templates = {};
for (const p of [
  "examples/tutorial_qa/code_package/package.yaml",
  "examples/tutorial_qa/code_package/src/tutorial_qa/dataset_adapter.py",
  "examples/tutorial_qa/code_package/src/tutorial_qa/environment.py",
  "examples/tutorial_qa/code_package/src/tutorial_qa/scorer.py",
  "examples/tutorial_agent/agent.yaml",
  "examples/tutorial_agent/src/tutorial_agent/agent.py",
  "examples/tutorial_agent/src/tutorial_agent/models.py",
  "examples/tutorial_tools/tools.yaml",
  "examples/tutorial_tools/src/tutorial_tools/tools.py",
  "examples/framework/adapter.py",
])
  templates[p] = read(p);
for (const base of [
  "examples/tutorial_qa",
  "examples/tutorial_agent",
  "examples/tutorial_tools",
  "examples/framework",
]) {
  function projectWalk(dir) {
    for (const item of fs.readdirSync(path.join(source, dir), {
      withFileTypes: true,
    })) {
      const p = dir + "/" + item.name;
      if (item.isDirectory()) projectWalk(p);
      else if (/\.(py|yaml|toml)$/.test(item.name)) templates[p] = read(p);
    }
  }
  projectWalk(base);
}
const result = {
  examples,
  configs,
  templates,
  manual: Object.fromEntries(Object.keys(manual).map((k) => [k, ""])),
  verl: {
    sync: yaml("python/uenv_bridge/src/uenv/bridge/integrations/verl/recipes/verl_sync.yaml"),
    async: yaml("python/uenv_bridge/src/uenv/bridge/integrations/verl/recipes/verl_async.yaml"),
  },
  plainSchema: JSON.parse(
    read("contracts/extensions/PlainAgentConfig.schema.json"),
  ),
  agents: {
    plain: yaml("packages/agents/plain_agent/agent.yaml"),
    openhands: yaml("packages/agents/openhands/agent.yaml"),
  },
  tools: {
    arithmetic: yaml("packages/tools/arithmetic/tools.yaml"),
    workspace: yaml("packages/tools/workspace/tools.yaml"),
  },
  openhandsNativeTools: [
    ...read(
      "packages/agents/openhands/src/uenv_openhands_agent/tools.py",
    ).matchAll(/^(\w+)\s*=\s*export_native_tool\(/gm),
  ].map((match) => match[1]),
};
fs.writeFileSync("src/generated/source.json", JSON.stringify(result, null, 2));
console.log(
  `Extracted ${datasets.length} datasets, ${Object.keys(configs).length} deployment configs, ${Object.keys(manual).length} manual pages from reviewed source.`,
);
