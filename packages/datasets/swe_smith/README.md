# SWE-Smith：有题目描述的发布子集

原始数据保留 59,136 条。本次发布只选取 `problem_statement` 非空的 41,103 条，数据身份使用 `split=train`、`subset=with-problem-statement`。不改写空题目，不把这个子集称为完整原始数据。

## 发布前材料

```text
data/
  train-00000-of-00011.parquet
  ...
  train-00010-of-00011.parquet
  uenv-source-lock.json
  uenv-dspy-wheels-cp310-linux-x86_64.tar
```

先安装本包及 `parquet` 可选依赖，在发布机器上执行：

```bash
python -m swe_smith.prepare_source data/*.parquet \
  --source-revision ea6d7173829c7ec8fa16c22055699ff2e9188091 \
  --output data/uenv-source-lock.json
```

准备工具读取官方仓库的任务分支提交和 Docker Hub 镜像摘要，不下载镜像、不启动容器。锁文件由工具填写，Adapter 读取其中的 `repositories[].commits` 和 `repositories[].images`，写入标准任务的 `base_commit` 和 `runtime.image`。来源版本、子集名称和样本计数只用于说明与核对，不替代 RunSpec。

DSPy 和 MONAI 的固定镜像缺少部分测试依赖。发布前在数据文件同目录准备 `uenv-dspy-wheels-cp310-linux-x86_64.tar`：只包含与该镜像 Python 3.10、Linux x86_64 匹配的公开 `.whl` 普通文件，文件名平铺，不放入源码或测试。Adapter 通过 SDK 的 `store_file` 将其作为公开 `runtime_assets` 上传，按内容摘要复用。已提供同类型文件引用时直接复用；缺少材料会在数据准备阶段报错。此历史文件名继续用于这两个固定 profile 的同一公开 wheel 材料；其他仓库不需要该文件。

Environment 和评分器均通过既有文件接口读取材料，解压到各自 HOME 下的 `.uenv-dspy-wheels`；仓库基线与测试材料保持独立。DSPy 安装使用这些本地 wheel，不再查询 PyPI；LiteLLM 代理与测试所需的 MCP 版本分别安装，保留固定镜像中的核心依赖版本。此设置只影响 Python 依赖安装，不改变任务或评分的联网权限。 镜像版本约束通过禁用 user-site 的 Python 进程读取；环境准备与评分再次安装时，任务 HOME 中已经安装的测试依赖不会被误当作镜像固定版本。任务依赖的安装和使用仍保留原行为。

从 1.0.32 起，`word_cloud` 的数据文件同目录需提供 `uenv-word-cloud-build-wheels-cp310-linux-x86_64.tar`。通过同一公开依赖资产通道提供 Cython 3.0.11、setuptools-scm 8.1.0、setuptools 75.1.0、packaging 24.2、tomli 2.0.2 和 wheel 0.44.0。环境和评分均使用这些 wheel 完成隔离构建。

先用 `uenv package publish` 发布本包并保存引用；数据目录的 `dataset.yaml` 列出 11 个 Parquet，再执行 `uenv data publish 数据目录 --package 代码引用.json`。Hub 保存标准 JSONL；Worker 不再读取锁文件或原始 Parquet。

## 任务与评分

从 1.0.28 起，仓库准备、安装和测试恢复成功后，正式测试命令返回的 `PROCESS_TIMEOUT` 判为候选失败（reward 0）。`score-report.json` 保留原命令、退出码、超时类别和部分 stdout/stderr，并标记测试未完整结束、测试计数不可用；不把部分通过日志当作任务通过。准备阶段超时、平台错误、其他超时及测试开始前耗尽评分预算仍报错。原测试命令、随机种子和时间预算不变，历史版本及已有 null 结果不改写。

从 1.0.27 起，MONAI 也通过同一公开 wheel 资产通道补充 pytest，并在环境和评分安装前用 `python -s` 读取固定镜像的依赖版本约束。原 `python -m pip install -U -r requirements-dev.txt` 和 Git 依赖声明继续执行，已由镜像满足的 ITK 等依赖保持该镜像版本，不再从 PyPI 无界升级；当前源码仍可编辑安装，原测试、评分与资源预算保持不变。公开 Git 依赖仍按原声明获取，此设置不把任务改成无网络环境。旧组件和数据 revision 不覆盖，升级需要重新准备、发布和正式验收。

从 1.0.26 起，MONAI 的当前工作区可编辑安装复用固定镜像中已满足项目构建要求的 Torch、wheel、setuptools、ninja 和 packaging，不再由临时 PEP 517 构建环境重新解析另一套 Torch/CUDA 依赖。仍执行原 profile 的开发依赖安装、当前源码安装及 pytest 准备；环境与评分分别安装，原始测试、评分和资源预算不变。已发布的旧组件和数据 revision 保留，升级需重新准备并发布新版本。

从 1.0.4 起，默认官方任务在当前工作区复用固定官方 profile 的安装命令，Python 仓库激活镜像中的 `testbed` 环境。环境准备和应用候选补丁后的评分准备分别执行安装，避免复制仓库后 editable 安装仍指向镜像原始 `/testbed`，导致测试读取未修改的代码。安装失败属于基础设施错误；显式自定义准备命令和评分计划保持原契约。旧准备包不会自动改变，升级需要从相同原始数据重新准备并发布新 revision。

从 1.0.3 起，Environment 在固定任务提交准备完成后，根据公开题目中明确出现的文件名和标识符，从该提交的普通源码文件中检索最多 4 份摘录、合计最多 8000 字符。检索不读取 Git 历史、未跟踪文件、符号链接、私有测试或原始 bug patch；只扫描最多 16 MiB，单文件上限 256 KiB。摘录包含文件路径与行范围，未命中时明确告知，不假装已提供完整仓库。题目可能包含源码片段，但不代表模型可以看到整个容器文件系统。

这一有界上下文可供单轮 PlainAgent 使用，不等同于能主动检索、运行命令和反复修改的多轮智能体。多轮训练仍需训练入口支持相应工具轨迹，不能只增加 `max_generations` 冒充完成适配。

回答契约由 Environment 统一给出：输出使用仓库相对路径的 unified diff，保持原始源码上下文，hunk 行数准确，不使用占位符、解释或 Markdown 围栏。评分器只为缺少末尾 LF 的非空文本补一个 LF；不重写路径、修正 hunk、剥围栏或改变模型原始回答。格式错误仍返回 `candidate_patch_rejected` 和 0 奖励；必须应用成功并通过原始测试才算解决。评分基础设施错误保留稳定错误类别，不记为普通 0 奖励。新旧版本的评分结果分别报告。

- Agent 从固定的官方任务提交开始工作，该提交移除了隐藏测试。镜像里没有该提交时，Environment 只获取已经锁定的提交。
- 评分在隔离环境中验证任务提交确实只移除了测试，再恢复其父提交；先应用候选修复，再恢复测试文件，最后执行包内登记的测试命令。
- 各仓库的测试命令和日志解析由固定版本 `swesmith==0.0.9`、兼容依赖 `swebench==4.1.0` 提供，不假定所有仓库都是 Python/pytest。
- 官方原始 `patch` 是制造错误的补丁，不能作为参考修复。本包不把它当作答案上传；评分材料是目标测试和固定版本中的测试代码。

上传校验不代表 151 个镜像中的所有任务都已完成真实 Agent/评分运行验证。

从 1.0.5 起，初始说明同时明确工具提交模式：有文件编辑与 Git 导出工具时，以真实工作区变更生成补丁附件；无工具时仍接受直接 unified diff。PlainAgent 的 `final_answer_tool` 指向所选导出工具，使工具产物成为最终答案；模型生成与工具记录分别保留。评分器没有新增格式修补或宽松评分逻辑。配置见 `examples/datasets/swe_smith/train.yaml`。

从 1.0.9 起，准备流程将 `install_cmds` 作为官方 profile 的可选扩展读取。Python 仓库仍按原配置重新安装当前工作区；没有该字段的 Go 和 JavaScript profile 不额外生成 Python 安装命令，保留其固定镜像依赖、官方测试命令和原评分规则。显式提供但格式非法的安装命令仍拒绝准备。旧数据版本不改写；完整数据需按原数据集 ID 重新准备并发布版本。


## 仓库准备与失败诊断

Pandas 的固定镜像已包含 `95280573e15be59036f98d82a8792599c10c6603` 对应的 Git 历史、`v3.0.0.dev0` 标签和构建依赖。1.0.29 在既有仓库复制与安装流程中核对标签提交和版本描述，复用这些经过镜像摘要锁定的材料，不再重复执行 `git fetch upstream --tags`；缺失或不匹配时明确失败，不回退到可变上游。Pip 使用本地已安装依赖、不查询索引，仍重新构建当前工作区和应用补丁后的评分工作区，保留官方版本写入、隐藏测试和评分规则。Worker 的镜像准备、摘要验证与缓存机制保持不变；其他仓库的联网行为不受影响。旧组件和数据 revision 保留，升级通过原发布入口生成新版本。

Git 获取使用 HTTP/1.1 和 TLS 1.2 兼容参数，并最多尝试三次；最终失败仍作为基础设施错误退出，不改变提交或评分规则。1.0.18 在同一 Pandas 镜像的完整获取上验证了该参数；升级需重新发布对应数据版本，旧版本保持原样。
仓库准备命令失败时，评分结果的 evidence 会保留 `repository-preparation-error.json`，包含退出码、命令及有长度限制的脱敏输出。
评分测试准备失败时同样保留已有 `score-report.json`。通过 `uenv export --attachments` 获取这些证据；评分失败不等同于 reward 0。

从 1.0.14 起，评分器恢复隐藏测试时的 Git 清理显式保留 `*.egg-info`，避免仓库未忽略该目录时，删除当前工作区的 editable 安装元数据，导致再次安装与镜像 `/testbed` 中的包冲突。其他未跟踪文件仍清理，官方测试和评分规则保持不变。

从 1.0.15 起，仓库准备在本地 `.git/info/exclude` 中登记 `*.egg-info`。这类安装产物不会被常规 `git add` 混入候选补丁；不修改项目的 `.gitignore`，已跟踪文件仍按 Git 原语义处理。评分器继续保留安装元数据，候选补丁本身不被过滤或改写。

Pydantic 的系统依赖复用固定镜像；镜像中 uv 位于 root 私有目录，因此任务在自己的 HOME 内通过 pipx 安装固定的 `uv==0.13.0`，然后执行原 Makefile 的 `uv sync --frozen --group all --all-extras`，不重复执行系统包或开发钩子安装。测试使用同一任务内的 uv 可执行文件。正式测试命令、锁文件和测试目标保持不变。测试的完整输出经 Workspace 文件接口读取，仍受文件大小及评分时间预算约束，避免正常的大型测试日志触发单次命令的输出上限。

复制后的仓库不重新执行固定官方镜像已完成的 `apt-get` 构建步骤；Scrapy profile 已排除的两个测试文件按原排除规则幂等删除，测试命令和目标测试列表不变。
