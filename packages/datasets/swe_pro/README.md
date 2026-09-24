# SWE-Pro 发布输入

发布完整官方数据需要 Parquet 和每道题配套的官方测试脚本：

```text
data/
  test-00000-of-00001.parquet
  official/
    run_scripts/
      <instance_id>/
        run_script.sh
        parser.py
```

先发布代码并保存固定引用，在数据目录的 `dataset.yaml` 声明原始文件，再执行 `uenv data publish 数据目录 --package 代码引用.json`。`SweProAdapter.read_rows()` 读取配套脚本，`normalize()` 将它们和测试补丁一起保存为私有附件。Hub 保存标准样本和附件；Worker 不读取上述本地目录。

测试脚本负责执行项目测试，解析脚本负责把项目日志转换为官方测试名及状态。评分时只用 Agent 的候选补丁，参考补丁不会应用。官方脚本中的 `/app` 在独立评分环境内映射到 `/workspace/repo`，避免误测镜像中的原始仓库。

已有明确 `evaluation_plan` 或 `test_cmd` 的自带样本继续使用其显式配置，不再读取官方配套目录。两种测试命令来源不能同时提供。

数据发布时，Hub 根据样本中的固定镜像引用拉取镜像并保存归档；Worker 在准备该数据集时下载并导入归档。发布成功表示数据及关联资源已保存，实际执行仍需 Worker 准备就绪，不能替代真实任务运行验证。
