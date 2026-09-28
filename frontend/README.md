# UEnv Console

新版系统的前端代码，目录为仓库根目录下的 `frontend/`。使用 React、TypeScript 和 Vite，目前保留离线演示模式，尚未接入后端。

## 安装、开发和构建

需要 Node.js 20.19+ 或 22.12+，以及 npm。下面从仓库根目录执行：

```sh
cd frontend
npm ci
npm test
npm run build
npm run dev
```

开发地址为 `http://127.0.0.1:18766/#/runs`。预览生产构建使用：

```sh
npm run preview
```

预览地址为 `http://127.0.0.1:18767/#/runs`。两个服务默认仅监听本机；本目录的迁入不会自动启动服务或开放端口。Windows PowerShell 如限制脚本执行，可使用 `npm.cmd`。

`npm run build` 先检查 TypeScript，再生成 `dist/`。不要直接打开源码 `index.html`；应使用 Vite 开发或构建预览服务。普通安装、构建不需要 Python、Rust、GPU 或 UEnv 服务。

## 页面范围

- **运行**：统一展示任务概况、评测、轨迹采集和训练；创建任务、查询演示状态、查看结果和导出。任务类型在入口选择一次。
- **数据集、智能体、工具**：分别管理资源，查看完整包源码，从模板编辑和发布，在 Worker 启用。新发布资源可用于创建任务，数据导入会保存各划分的演示发布记录。
- **训练**：保存 VeRL 配方和 UEnv 任务配置，后续演示采样沿用已保存配置。
- **集群**：只读查看 Worker 状态、容量和分类资源；列表分页，槽位用数字和比例条展示。
- **使用指南**：新标签页打开 <https://uenv.io>。

不提供集群部署、高级维护、服务配置、独立预取、训练框架接入或结果导入操作。已有 Hub 资源直接启用，不要求重复发布。

## 源码与状态归属

| 文件 | 职责 |
| --- | --- |
| `src/main.tsx` | 路由、导航、搜索和操作中心 |
| `src/Runs.tsx` | 任务列表、任务配置、运行详情、轨迹和导出 |
| `src/Training.tsx` | 训练配方、会话和采样批次 |
| `src/Resources.tsx` | 资源列表、数据导入和项目编辑 |
| `src/ComponentSource.tsx` | 共享的完整源码查看器 |
| `src/ResourceDelivery.tsx` | 本地发布记录和 Worker 启用流程 |
| `src/Cluster.tsx`、`src/Workers.tsx` | 只读集群与共享分页表格 |
| `src/domain.ts` | 资源目录、配置检查、资源身份和演示数据 |
| `src/store.tsx` | 浏览器状态持久化和模拟操作进度 |
| `src/Workflows.tsx`、`src/ui.tsx` | 通用流程、表单及展示组件 |

任务、发布记录和 Worker 启用结果保存在当前浏览器的 localStorage；项目草稿单独保存。模型 API Key 仅用于当前表单演示，不写入任务配置、不导出、不发送。

## 更新源码快照

`src/generated/source.json` 和 `public/` 中的组件源码、手册及来源清单是已提交的静态快照，普通构建直接使用它们。首次迁入的快照来自 2026-09-27 审阅的系统源码，不代表实时 Hub 库存。

需要主动更新快照时，在 `frontend/` 中执行：

```sh
npm run extract-source
npm test
npm run build
```

提取脚本默认读取父目录中的 UEnv 源码。也可以指定另一个已审阅的源码根目录：

```sh
npm run extract-source -- /path/to/uenv_refactored
```

提取会更新生成文件；检查差异后与代码一起纳入版本管理。源码浏览覆盖包内文件，不展开第三方依赖；发布的新项目保存发布时的文件副本。已提交快照使前端构建不依赖原作者机器路径。

## 检查与边界

`npm test` 检查 Worker 资源追加、幂等和旧记录迁移，以及数据导入、资源选择、YAML 错误拒绝、数据集同步、训练配置保存与采样沿用。`verification/workers-scale.html` 在开发服务中使用独立内存数据检查一万台 Worker，不修改工作空间状态。

当前运行数量、评分、轨迹、训练指标和节点状态均为演示数据。按钮不会向真实 Hub 发布，不启用真实 Worker，不调用模型，也不启动训练。文件选择不会上传，导出不包含真实轨迹归档、附件或模型权重。前端检查不替代后端完整校验。

`DESIGN.md` 记录页面职责；`VERIFICATION.md` 保留各轮验证记录，其中历史功能不代表当前仍有入口。`node_modules/`、缓存和 `dist/` 由本目录 `.gitignore` 排除。
