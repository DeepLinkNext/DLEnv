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

使用统一 `uenv data publish --source data/test-00000-of-00001.parquet` 入口，并填写包目录、数据身份和 Hub 连接参数。`SweProAdapter.read_rows()` 读取配套脚本，`normalize()` 将它们和测试补丁一起保存为私有附件。Hub 保存标准样本和附件；Worker 不读取上述本地目录。

测试脚本负责执行项目测试，解析脚本负责把项目日志转换为官方测试名及状态。评分时只用 Agent 的候选补丁，参考补丁不会应用。官方脚本中的 `/app` 在独立评分环境内映射到 `/workspace/repo`，避免误测镜像中的原始仓库。

已有明确 `evaluation_plan` 或 `test_cmd` 的自带样本继续使用其显式配置，不再读取官方配套目录。两种测试命令来源不能同时提供。

发布完成仅表示样本、schema、包和附件已保存。实际执行仍需可用且固定到 digest 的任务镜像；发布不会下载容器镜像，也不能替代真实任务运行验证。
