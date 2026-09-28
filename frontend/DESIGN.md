# 页面职责与控制台排版（2026-09-27 修订）

## 导航职责

| 入口 | 管理内容 | 页面操作 |
|---|---|---|
| 运行 | 任务概况、异常摘要，以及评测、轨迹采集、训练的生命周期 | 创建、筛选、详情、停止/取消、结果与导出 |
| 数据集 | 数据版本、划分、样本，以及 Adapter/Environment/Scorer 代码 | 准备/发布数据、浏览样本、从模板开发数据集 |
| 智能体 | Agent 版本、配置与工具依赖 | 独立列表、声明、Agent 模板、验证与发布预览 |
| 工具 | 独立 Tool 包与调用声明 | 独立列表、声明、Tool 模板、验证与发布预览 |
| 集群 | 已有 Server/Hub/Worker | 只读节点状态、容量与已启用资源 |

训练不是独立一级导航。`/runs?type=training` 显示训练任务；`/runs/training/new` 创建；`/runs/training/:id` 展示训练详情。训练框架接入页已移除，旧链接回到运行的训练分类。旧 `/training` 及其详情/创建地址自动转到运行下的对应地址。

训练会话与 Run 仍使用现有独立类型和存储。列表根据 `Training.runIds` 隐藏已归属训练会话的采样批次，训练详情复用 `RunTable` 展示它们。Run 详情提供所属训练链接。不把训练会话虚构成后端 Run，也不修改 Bridge、VeRL、Server 的职责。

运行页成为首页，旧 `/overview` 自动转到 `/runs`。顶部概况与统一列表复用同一份顶层任务数据，训练会话的采样批次不重复计数；指标展示全部任务，不随列表筛选变化。异常提示默认收起，展开后可定位到失败样本所在运行或未就绪节点。节点容量和服务状态保留在集群页。

## 排版与文案

参考火山引擎公开控制台说明和公开页面排布：
- [自定义控制台首页](https://www.volcengine.com/docs/6824/124696)：已查看公开文档及其控制台截图，该文档截图为历史版本，未声称登录或核验当前控制台。
- [查看任务状态、监控与日志](https://www.volcengine.com/docs/6459/72349)：已读取公开文档与页面，参考列表进入任务详情的组织方式。
- [Arco Design](https://arco.design/)：官方页面介绍其在火山引擎产品体验一致性上的应用。

以下为 UEnv 本轮采用的规则，并非声称从当前登录态火山控制台逐像素提取：

| 元素 | 规则 |
|---|---|
| 字体 | 系统无衬线字体，优先 PingFang SC / Microsoft YaHei；代码使用等宽字体 |
| 页面标题 | 20px / 28px，500 字重；手机保持 20px |
| 区块标题 | 桌面 16px，500 字重 |
| 正文与表格 | 14px；ID、日期、辅助说明 12px |
| 颜色 | 主文字 #1d2129，次要文字 #4e5969，辅助 #86909c，操作蓝 #165dff |
| 导航与间距 | 208px 侧栏（中等屏幕 200px），56px 顶栏，桌面主区域 24px 间距 |
| 控件 | 常规按钮最小 32px，4px 圆角，细边框；不使用装饰阴影 |

删除欢迎横幅、英文装饰标题、彩色快捷入口、宣传语和训练目录卡片。数据集改为表格。保留业务状态色和必要的操作说明。页面持续标识演示模式，不宣称已经连接后端。


## 智能体、工具与集群边界修订

导航分组为任务（运行）、资源（数据集、智能体、工具）、系统（集群）。`/agents` 与 `/tools` 各自有列表和 `/new` 开发入口；`ComponentCatalog(kind)` 和 `ComponentEditor(scope)` 仅在实现层复用，页面不再混用分类。旧 `/components` 默认转到智能体，旧工具开发链接按 kind 转到工具。

源码版本与声明分别从 packages/agents 和 packages/tools 的 YAML 提取。OpenHands 内置工具列表从包内 tools.py 的静态 `export_native_tool` 导出项提取，浏览器工具的动态导出不冒充已完整枚举。

运行的“执行资源”读取 `Run.config.backend.implementation` 和 `backend.resources`，显示 CPU、内存、磁盘和进程数。集群根据 Worker.backend 做能力筛选，支持返回原运行的资源页。数据结构没有 Run 到 Worker 的分配关系，因此明确显示实际执行位置尚未接入，不虚构调度结果。集群只读展示现有实例与容量，不提供配置变更。新集群部署及高级维护不在网页操作范围内；已移除安装、升级回退、源码构建、平台运行时准备、运行条件验证和卸载入口。


## 面向使用者的操作范围

资源发布和 Worker 启用归各自数据集、智能体、工具页面。`ResourceDelivery` 复用现有操作中心与 Worker 存储，仅追加资源；不暴露完整 Worker 配置或容量编辑。项目发布标识和版本从编辑器内的 package.yaml / agent.yaml / tools.yaml 读取。数据集发布区分代码包与数据名称、划分、子集及 revision，新建数据发布使用明确的 demo-revision 标识，不冒充 Hub 摘要。演示发布记录可从资源页重新进入启用流程。

模型 URL 对应 ModelSpec.endpoint，模型名对应 model_id。用户直接输入 API Key，界面不要求用户管理 credential_ref。按当前 run.proto 和 OpenAIModelProvider，密钥不能放入公共任务配置；前端单独存放在表单内存，不持久化、不导出、不发送。真实接入时需要后端完成密钥登记和 Worker 凭据交付；当前 web-task-model 仅为预览占位引用，不能作为已登记凭据使用。

集群页只读。服务配置、模型凭据引用、实例配置和训练环境准备等运维入口不再提供。源码手册中的部署章节保留为文档，不提供网页部署操作。

## 组件源码浏览职责

ComponentSource 负责实际包源码的加载、文件选择和只读查看，数据从 public/component-sources/{id}.json 获取。提取过程排除 build、dist、缓存和 egg-info，保留包的 Python、清单及文本文件，原文不截断。开发编辑器继续使用教程模板，两者来源独立。

## Worker 资源类型与启用交互

`ResourceDelivery` 继续负责发布后启用及已有资源直接启用，已有资源传入 published，跳过发布。`domain.ts` 的 WorkerResource 复用 ResourcePublication 数据结构并为旧未知记录保留类别；resourceKey 包含类型、代码版本和数据划分标识，hasResource / enableResource 共同保证状态识别、幂等与节点就绪约束。store.load 迁移旧字符串并去重，保留其他任务、节点和发布记录。Cluster 按类型分组显示名称、版本和数据划分。

## 大规模节点视图

Cluster 保留汇总指标和详情，移除逐节点卡片及逐槽位方格。WorkerTable 统一集群浏览与 ResourceDelivery 节点选择的过滤/分页/排序；默认 20 行、最多 100 行，DOM 数量不随全部节点数或槽位数增长。SlotUsage 对零容量及越界可用量做范围保护，保留精确已用/总量/空闲数字。

ResourceDelivery 用 Set 收集待启用节点，避免逐节点反复扫描整个已选数组；就绪和重复启用约束仍归 domain.enableResource。表头固定，表格独立滚动，窄屏过滤器换行。集群统计当前来自前端 store 全量快照，后端接入需要列表分页查询与独立聚合统计接口。

## 数据集源码与统一查看入口

数据集详情的“源码”页签复用 ComponentSource，默认打开 package.yaml 指定的 dataset_adapter 实现。提取九个实际数据集包的 84 个文件，包括实现、模型、声明和测试，不展示编译缓存或构建副本。智能体/工具详情移除“声明与配置”页签及重复生成的声明视图；用户在同一文件列表中选择 agent.yaml、tools.yaml 或模型实现。
