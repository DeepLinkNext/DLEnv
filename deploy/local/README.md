# 单机自动部署

入口为发行包中的 `install.sh`。当前实现的默认后端是 Process，运行配置名为 `tutorial`；同一个通用 Worker 加载 PlainAgent、Arithmetic、Workspace 与 GSM8K。它不会安装 VeRL、GPU 驱动、模型权重或推理服务，也不会调用收费模型。

**验收边界：**源码提供以下安装与维护入口。发行包构建、普通逻辑测试和完整主机部署是不同验收层级；具体发布版本必须附上实际运行报告。没有完成真实沙箱、三服务和任务验收的候选包不能声明为已验证的正式发行版。

## 发行包与前置条件

首版部署资源按 Ubuntu 24.04、CPython 3.12、glibc 构建版本或更高版本、Linux >= 5.15 打包；安装时还须匹配 CPU 架构。主机须已安装 systemd、bubblewrap，支持可委派的 cgroup v2 `cpu`、`memory`、`pids` 控制器。不会修改防火墙、AppArmor、容器引擎或主机隔离策略。

完整包包含四个默认组件、两条自建演示题、用户手册、配置样例、全部平台 wheel 和预制 rootfs。rootfs 由发行构建主机的明确系统工具、已解析共享库，以及维护者提供的 CPython 归档构建；来源和逐文件摘要在 `runtime/provenance.json`。组件经 SDK `build_release()`、`build_dataset_release()` 生成，GSM8K 代码和数据在同一次构建中固定身份。后端身份来自实际 Worker 可执行文件的 SHA-256。

“离线”指安装这些软件资源不依赖 pip 下载。默认 GSM8K 声明需要网络，安装后的真实驱动探测会解析并连接 `pypi.org:443`；隔离且完全无网络的机器不能据此声明默认网络能力就绪。在线模型、额外数据、容器镜像及浏览器资源不包含在默认包中。

从可信分发渠道取得发行包及独立验证过的摘要，再校验外层归档。包内 `SHA256SUMS` 校验完整性，不证明发布者身份；仅从与压缩包同一不可信来源取得摘要不能建立来源信任。

```bash
sha256sum -c uenv-VERSION-linux-x86_64-release.tar.gz.sha256
tar -xzf uenv-VERSION-linux-x86_64-release.tar.gz
cd uenv-VERSION-linux-x86_64-release
sudo ./install.sh --mode local --prefix /opt/uenv --plan
sudo ./install.sh --mode local --prefix /opt/uenv
```

第二条命令显示计划后要求确认；无人值守调用可显式传 `--yes`。可选择 `--name`、`--cpu`、`--memory-gib`、`--disk-gib`、`--process-limit`、四个 `--*-port`、`--bubblewrap` 和 `--client-user`。默认端口为 Server 19100、Worker 19110、Hub 19120、管理检查 19130，均使用回环地址。自动扩缩容保持关闭。

旧调用 `install.sh --bundle ARCHIVE --prefix NEW_DIRECTORY` 保持仅安装程序的语义，不启动服务。也可明确使用 `--mode program-only`；完整部署同时提供 bundle/prefix 时必须写 `--mode local`。

Server、Hub 使用两套独立的普通服务账号 `uenv-NAME-server`、`uenv-NAME-hub`。Worker 以 root 运行并使用自己 systemd 单元委派的 cgroup 子树；不会使用整个节点 cgroup 根目录。身份文件均为 0600，管理员、日常 Hub 读者、Server 客户端、Worker 和派发密钥分别保存。日常 Hub 令牌仅有默认内容命名空间的 reader 权限。

## 交付目录与首次运行

| 路径（相对 prefix） | 内容 |
|---|---|
| `releases/`、`current` | 校验后的版本目录与当前程序指针 |
| `generations/`、`configuration` | 版本对应的 rootfs、索引、Worker 安装记录与私有配置 |
| `credentials/` | 按服务身份分隔的凭据；重复执行复用原值 |
| `state/{hub,server,worker}` | 数据库、上传内容、结果和运行状态 |
| `experiments/config/`、`experiments/secrets/` | 指定用户可读的运行配置、Hub 选择、索引和调用脚本 |
| `deployment-state.json`、`report.json` | 可恢复步骤记录及分层检查报告 |
| `backups/` | 维护窗口中的配置和 SQLite 一致性备份；结果文件继续保留在原存储 |

`report.json` 分别记录角色导入、实际隔离驱动/文件/网络检查、服务状态、Worker 注册和 Hub 授权读取。组件加载与具体任务组合分别记录；模型任务及工具端到端检查不会因为安装成功就自动标成通过。

```bash
cd /opt/uenv/experiments
source env.sh
# 先编辑 config/run.yaml 中的真实模型 endpoint/model_id/credential_ref。
python evaluate.py --output results.jsonl --confirm-model-use
# 同样从 Hub 准备评测/采集/训练输入，但不提交模型任务：
python evaluate.py --output prepared.json --prepare-only
```

`--confirm-model-use` 表示已确认端点、任务和可能费用。脚本通过安装后的 `UEnvClient.prepare_hub()` 读取 `tutorial-gsm8k/demo-v1/test`，保留回答与评分，并经授权接口读取轨迹。模型凭据使用现有 Worker `model_credentials_file` 管理方式；带私有凭据的自定义配置需由管理员维护，自动维护遇到用户修改会保留并停止。

## 复用 Hub 与新增 Worker

外部 Hub 模式只读取授权内容，不发布包、修改 ACL 或创建远端凭据。该 Hub 必须已经包含与当前发行包完全一致的默认组件与演示数据。远程地址必须使用 HTTPS；同机回环地址可用 HTTP。

```bash
sudo ./install.sh --mode local --prefix /opt/uenv \
  --hub-endpoint https://hub.example --hub-token-file /root/hub-reader.token
```

新增 Worker 的 Server 管理员先为它分配独立 Worker ID/令牌、Server epoch 和现有派发密钥，并在既有 Server 配置中授权该身份。Server 须加载同版后端和包索引；本机安装器不会越权修改远端 Server。以下 `join.json` 只描述已有连接，TLS 证书由管理员提供并使用系统信任的 CA：

```json
{
  "worker_id": "worker-2",
  "server_endpoint": "https://server.example:19100",
  "listen": "0.0.0.0:19110",
  "endpoint": "https://worker2.example:19110",
  "token_file": "/root/join/worker.token",
  "dispatch_key_file": "/root/join/dispatch.key",
  "epoch": 1,
  "tls": {"certificate": "/root/join/worker.crt", "private_key": "/root/join/worker.key"}
}
```

```bash
sudo ./install.sh --mode worker --prefix /opt/uenv-worker2 --name worker2 \
  --join-config /root/join.json --hub-endpoint https://hub.example \
  --hub-token-file /root/hub-reader.token
```

此模式只创建 Worker 单元、独立存储、运行资源与安装索引，复用原有 Server/Hub，读取其授权内容，最后通过 Worker 标准健康接口确认注册/恢复完成。

## 补装与维护

先使用现有 `uenv package fetch/install` 或 `uenv dataset build` 获得验证过的离线组件/数据发布目录，再在明确的维护窗口运行：

```bash
sudo ./install.sh --mode local --prefix /opt/uenv --action add-components \
  --component-bundle /root/packages/verified-release
sudo ./install.sh --mode local --prefix /opt/uenv --action check
sudo ./install.sh --mode local --prefix /opt/uenv --action upgrade --bundle /root/new-release.tar.gz
sudo ./install.sh --mode local --prefix /opt/uenv --action rollback
sudo ./install.sh --mode local --prefix /opt/uenv --action uninstall
```

补装保持原通用 Worker，在候选 rootfs 中校验精确身份、schema 冲突、实际角色导入，成功后才排空并切换。OpenHands 必须使用构建时带 `--with-openhands` 的发行包，再显式给安装/补装命令加同名参数；它的依赖在隔离角色 wheelhouse/rootfs 中准备。适配包导入成功不代表浏览器、原生工具或 SWE/DSCodeBench 任务镜像已就绪。新增代码数据集不自动填写未经验证的 `native_profiles`，需要按现有后端文档完成环境和小样本验收；测试报告中保持待验证状态。安装工具不会修改用户任务原有的空 `tools` 列表。

维护前需停止客户端提交新工作。Worker 的 Drain RPC 必须确认活动任务、未确认结果及清理全部结束；数据库备份使用 SQLite backup API 并检查完整性。升级要求发行包声明兼容当前数据 schema；回退不自动恢复旧数据库，不丢弃升级后新增结果。不兼容时要求单独的数据恢复方案。服务配置或单元被手动修改时自动流程会保留它们并报告冲突。

失败信息包含步骤名和恢复方法。补齐前置条件后重复相同命令会复核安装身份并复用已有凭据；半成品程序目录只允许同一校验清单恢复。卸载只移除清单记录的服务、程序和运行缓存，删除前核对进程及挂载；数据库、结果、配置、凭据、实验文件与备份默认保留。不提供隐含的数据清除选项。

```bash
sudo systemctl status uenv-local-{hub,server,worker}.service
sudo journalctl -u uenv-local-worker.service -n 100
# 计划性停机优先走安装器的排空维护流程。
```

## 构建与验收

维护者使用已经核对可信来源和摘要的 python-build-standalone CPython 3.12 `install_only` 归档构建；独立 CPython 用于角色沙箱，安装器本身仍要求主机 CPython 3.12。

```bash
python scripts/build_release.py --version VERSION --deployment \
  --python-archive /trusted/cpython-install-only.tar.gz --python-sha256 TRUSTED_SHA256 \
  --user-manual docs/user
```

Linux x86_64 与 aarch64 分别在对应架构构建。工作流 `.github/workflows/deployment-release.yml` 生成候选包和摘要；只有专用集成主机上的真实验收完成后才能认定可发布。

普通检查使用 `tests/test_auto_deployment.py`、现有发行包/运行库测试、Worker 元数据测试和 Hub 受限令牌集成测试。`tests/integration/test_auto_deployment.py` 通过 `UENV_DEPLOYMENT_TEST_HOME` 指向明确授权的隔离部署，使用真实三服务、已安装客户端和默认组件验证两条回答/评分/轨迹及算术、文件、终端、导出；仅 LLM 使用脚本响应，不能替代真实模型任务验收。再分别验证重复安装、升级/回退、补装和卸载的数据保留。
