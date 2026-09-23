# SWE-Smith：有题目描述的发布子集

原始数据保留 59,136 条。本次发布只选取 `problem_statement` 非空的 41,103 条，数据身份使用 `split=train`、`subset=with-problem-statement`。不改写空题目，不把这个子集称为完整原始数据。

## 发布前材料

```text
data/
  train-00000-of-00011.parquet
  ...
  train-00010-of-00011.parquet
  uenv-source-lock.json
```

先安装本包及 `parquet` 可选依赖，在发布机器上执行：

```bash
python -m swe_smith.prepare_source data/*.parquet \
  --source-revision ea6d7173829c7ec8fa16c22055699ff2e9188091 \
  --output data/uenv-source-lock.json
```

准备工具读取官方仓库的任务分支提交和 Docker Hub 镜像摘要，不下载镜像、不启动容器。锁文件由工具填写，Adapter 读取其中的 `repositories[].commits` 和 `repositories[].images`，写入标准任务的 `base_commit` 和 `runtime.image`。来源版本、子集名称和样本计数只用于说明与核对，不替代 RunSpec。

先用 `uenv package publish` 发布本包并保存引用；数据目录的 `dataset.yaml` 列出 11 个 Parquet，再执行 `uenv data publish 数据目录 --package 代码引用.json`。Hub 保存标准 JSONL；Worker 不再读取锁文件或原始 Parquet。

## 任务与评分

- Agent 从固定的官方任务提交开始工作，该提交移除了隐藏测试。镜像里没有该提交时，Environment 只获取已经锁定的提交。
- 评分在隔离环境中验证任务提交确实只移除了测试，再恢复其父提交；先应用候选修复，再恢复测试文件，最后执行包内登记的测试命令。
- 各仓库的测试命令和日志解析由固定版本 `swesmith==0.0.9`、兼容依赖 `swebench==4.1.0` 提供，不假定所有仓库都是 Python/pytest。
- 官方原始 `patch` 是制造错误的补丁，不能作为参考修复。本包不把它当作答案上传；评分材料是目标测试和固定版本中的测试代码。

上传校验不代表 151 个镜像中的所有任务都已完成真实 Agent/评分运行验证。
