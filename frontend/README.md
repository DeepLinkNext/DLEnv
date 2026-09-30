# UEnv Console

`frontend/` 是完整 React 控制台。任务创建、取消、结果和轨迹导出，代码与数据发布，Worker 资源启用，模型凭据交付，以及 Ray／VeRL 训练管理均调用真实后端。操作中心读取服务端持久记录。连接失败、权限不足或未配置某项能力时显示错误，不使用演示数据代替。

## 构建与启动

在本仓库根目录执行：

```sh
cd frontend
npm ci
npm test
npm run build
npm run dev
```

项目锁定依赖；CI 使用 Node.js 22.16.0。开发地址为 `http://127.0.0.1:18766/#/runs`，`npm run preview` 使用本机 18767 端口。生产构建输出到 `dist/`，不需要在浏览器中安装 Python 或训练框架。

控制台 HTTP 服务在 Linux 管理节点运行，使用本次版本的 SDK／Bridge。Server、Hub 和受管节点安装器也需同步更新；旧 Server 没有新增的 `GetRunSpec`、Worker 分页，旧 Hub 没有全量代码目录接口时，将明确报错。

先准备私有管理目录和令牌：

```sh
umask 077
mkdir -p "$HOME/.config/uenv-console"
python -c 'import secrets; print(secrets.token_urlsafe(48))' \
  > "$HOME/.config/uenv-console/admin.token"
```

在同一目录创建 `console.yaml`。路径由管理员填写，相对路径以这个配置文件所在目录为基准。下面的 `/opt/...` 为需要替换的示例位置：

```yaml
token_file: ./admin.token
publication_enabled: true
# 完整发行目录或本版本源码目录，含 deploy/installer 和 examples/verl。
release_directory: /opt/uenv-release
# 已完成部署且由现有安装器管理的集群配置。
cluster_config: /opt/uenv-release/deploy/config/cluster-local.yaml
# 已装好现有安装器依赖的 Python，不由浏览器指定。
deployment_python: /opt/uenv-controller/bin/python
training:
  # 已按 examples/verl/README.md 准备的训练环境。
  python: /opt/verl-env/bin/python
  ray_endpoint: http://127.0.0.1:8265
  # 管理进程和训练节点必须以相同路径、兼容用户权限访问它。
  shared_directory: /shared/uenv-console-training
```

运行 HTTP 服务；以下端口来自仓库单机配置：

```sh
uenv-web --endpoint http://127.0.0.1:19100 \
  --hub http://127.0.0.1:19120 \
  --metrics-endpoint http://127.0.0.1:19130 \
  --state-dir "$HOME/.local/state/uenv/web" \
  --console-config "$HOME/.config/uenv-console/console.yaml"
```

默认监听 `127.0.0.1:8090`。Vite 将同域 `/api` 转发到它并保留 Host。开发代理目标可用 `UENV_WEB_TARGET` 配置；它不是浏览器任意访问服务器的入口。生产站点由静态服务器提供 `dist/`，同域代理 `/api/`，保留原始 Host，并配置 HTTPS、访问控制和上传大小上限。256 MiB 上传需要代理提供相应大小与超时预算。

在页面“工作空间设置”中输入 `admin.token` 的内容，应用到当前标签页。令牌只保留在内存；刷新后重新提供，不进入任务配置、浏览器存储或导出文件。管理令牌文件权限为 0600，支持原子替换后轮换。来源检查继续保留，但不代替身份认证。

只有当前要提供的管理能力才需配置：省略 `training` 关闭训练管理，省略集群配置关闭资源启用和凭据交付，`publication_enabled: false` 关闭构建／发布。查询已有任务与资源继续使用原客户端连接。未配置的能力返回明确错误，不执行本地模拟。

## 使用流程

### 创建任务、读取结果和导出

从运行页创建评测或轨迹采集，选择 Hub 中真实固定的数据 revision／split／subset、智能体和工具版本。填写模型端点、模型名、预算与执行参数，调用后端校验后提交。模板只提供配置起点，不能代替已发布资源或已准备的 Worker。

后端复用 `prepare_hub()`／`prepare()` 与 `submit_prepared()`。浏览器提交前保留请求身份；Bridge 在提交前保存完整 BatchRequest。回执丢失或 Web 重启后重用原 batch、episode 和 request 标识，由 Server 判断是否已接纳。同一键配不同输入返回 409，未知接纳状态不重新准备任务。

运行列表、状态、原配置和结果来自 Server；刷新不依赖浏览器任务库存。缺失元数据保持缺失。超时计入已结束，取消请求先保持取消中，实际终态来自 Server。轨迹使用结果中的完整 Episode／attempt 身份，并由原文件读取边界核验。

ZIP 导出复用已有导出器，可选包含授权附件；部分轨迹或附件失败记录在 `index.json` 并在页面提示。导出是读取期间的快照，运行中的后续结果可能不包含在本次文件中。网页目录输出预算为 256 MiB，大规模归档继续使用现有 CLI，不另造文件读取路径。

### 发布代码、发布数据与启用资源

代码目录按 Hub 包声明的角色发现所有版本，不根据 ID 前缀猜测类型。开发页使用仓库随附的教学模板，编辑 `pyproject.toml` 与对应 `package.yaml`、`agent.yaml` 或 `tools.yaml`，声明中的版本须保持一致。也可上传单个作者项目 ZIP。

构建和声明校验复用 SDK。SDK 将作者文件冻结后，在独立构建进程内生成 wheel、模型绑定和源码归档。两者来自同一份输入；缓存、`.env`、常见私钥文件和符号链接不作为可发布源码。发布版本不可变；同 ID／版本内容不同需要提升版本，不覆盖 Hub 记录。

已发布源码按固定摘要读取。旧版本缺少源码归档时明确显示缺失，不用当前仓库文件冒充旧版本源码。代码项目自身也不应包含凭据或无关原始数据。源码编辑器仅编辑文本；包含二进制包数据的项目应上传完整 ZIP，避免用文本视图重新发布而丢失文件。

数据发布单独选择已经发布的数据集代码，再上传包含 `dataset.yaml` 和原始数据文件的 ZIP。划分解析、Adapter 转换、schema 检查和固定 revision 生成复用现有 SDK。完成转换的分区产物在失败时保留，重试重新上传同一份数据，不重新执行已完成的转换。ZIP 不接受路径穿越、符号链接或重复文件名。

发布成功后，或在已有版本的详情中，选择目标 Worker 启用。请求只携带固定资源身份、受管 Worker ID 和已有 process profile。部署模块读取真实配置，复用预检、排空、配置更新及恢复；页面不提交完整节点配置或 shell 命令。共享配置会为被选实例建立独立配置来源，保留其他实例和容量。重复启用不重复追加资源，逐节点报告部分成功与失败。

集群应已经通过本版本安装器维护，SSH 主机密钥信任和 sudo 授权也应预先完成。Web 使用现有非交互部署连接；权限、运行时或 profile 缺失时返回准备条件错误，不自动安装新的集群或运行时。

### 模型凭据

模型表单可登记 API Key。密钥经单独接口交给安装器，由已有 `model_credentials_file` 路径交付执行侧；运行配置只使用真实 `credential_ref`。密钥不进入普通操作数据库、命令行参数或导出，受管私有凭据文件保留已有条目并原子更新。

所有候选 Worker 交付完成后才允许使用该控制台凭据提交。部分交付失败可在操作中心核对并重试。新节点由原安装启动流程在 Worker 启动前同步；已登记凭据也可再次同步确认覆盖。受管拓扑之外的节点不能被当作已交付成功。

### 训练

训练环境按 [VeRL 接入指南](../examples/verl/README.md) 准备，Ray 集群由管理员启动。训练 Python 中的 SDK／Bridge 也需更新到本次代码；同版本 wheel 更新时须确认实际重装，而不是被 pip 当作已安装跳过。普通 Web 环境不安装 Torch、vLLM 或另一份 Ray。

页面编辑 UEnv 任务配置与现有同步／全异步 VeRL 配方。模型、AgentLoop 配置和共享输出路径必须从训练节点可达。多机训练的网关监听／公布地址和 TLS 仍使用现有 VeRL 配方字段。当前配方只选训练输入，保持验证关闭；不能把训练分区静默当作留出验证集。

后端用 `prepare_training()` 准备输入，使用固定提交 ID 调用 Ray Jobs，并启动原 VeRL 入口。提交操作完成只表示 Ray 接纳，不表示训练完成。回执丢失时查询原 ID；已经记录提交意图而 Ray 记录缺失时保持待核对，不自动再启动 GPU 作业。浏览器刷新只恢复原请求。

详情读取 Ray 状态、VeRL 原生文件指标和驱动日志，以增量游标读取，残缺末行等待后续写入。缺失指标不补零或生成曲线。采样批次来自 AgentLoop 的 `run-*.json`；检查点受 VeRL 保存完成标记约束，下载元数据只包含真实位置，不复制模型权重。

停止请求由 Ray 执行，并等待实际终态。勾选同时取消采样后，后端在训练停止产生新索引后核对采样 Run 并请求取消；该流程不依赖浏览器保持打开。训练轨迹导出与 CLI 共享索引读取和已有结果导出器。

## 状态归属、恢复与资源约束

Server 持有任务与执行状态，Hub 持有发布，Worker 上报资源准备，安装器持有配置与恢复，Ray／VeRL 持有训练进程和输出。控制台 SQLite 只记录幂等请求、必要关联、上传及操作结果，不复制调度账本或模型库存。

工作目录默认 `~/.local/state/uenv/web`，权限 0700，数据库权限 0600。一个目录只运行一个 Web 实例，并绑定 Server、Hub、部署和训练目标。变更目标使用新的工作目录，不通过删除旧记录解决未知操作。确认任务接纳后清除数据库中的 prepared 样本正文；成功发布的暂存产物清理，未确认操作保留固定产物用于重试。

操作中心的 `unknown` 表示外部结果尚未确认，和明确失败不同；按原身份核对，不自动重新执行所有写操作。原始 JSON 请求上限 16 MiB，单个 prepared 请求上限 64 MiB，数据库约 256 MiB；ZIP 上传及解压各上限 256 MiB，上传总额 1 GiB，源码归档上限 16 MiB／1024 文件。单实例并发操作有界。上传可在不再被未完成操作引用时显式删除。

集群页面向 Server 请求有界分页和筛选，汇总来自同一快照且覆盖全部节点。Server 仍扫描原节点投影来计算动态就绪信息；这不是新的数据库索引优化。就绪、最近心跳空闲和未释放预约分别展示，不能互相替代。

## 安全与验证边界

控制台面向可信内部团队。代码发布会执行作者构建代码，属于管理权限；依赖虚拟环境与精简环境变量不等于 OS 安全沙箱。Web 应以受控非 root 身份运行，节点维护继续通过管理员已授权的安装器连接取得权限，不为任意作者开放宿主机执行能力。

已移除本地模拟任务、发布、Worker 库存和定时器推进操作，以及不再被使用的预览流程组件。静态内容仅用于教学模板与手册；旧浏览器演示记录不迁移成真实任务。

职责与测试入口见 [DESIGN.md](DESIGN.md)、[VERIFICATION.md](VERIFICATION.md)。HTTP／SDK 模拟边界测试和前端构建不能替代原生 Rust 服务、真实节点维护和 GPU 训练验收；部署和生产操作需要使用实际运行环境验证。
