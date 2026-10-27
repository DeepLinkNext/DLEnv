# VeRL 原生版本适配

VeRL 0.9.0 的 AgentLoop 选择、异步检查点及尾批适配统一由 Bridge wheel 中的 `integrations/verl/compat.json` 和 `setup` 管理。使用[正式安装入口](../../../examples/verl/README.md#准备与运行)完成安装和源码核验，无需另行应用补丁或调整模块搜索路径。

补丁保留训练集最后不足整批的真实样本；actor 计算使用零损失传输填充并按真实样本数归一化，log-prob 结果移除填充行；独立 reference 使用自己的通信角色。填充不产生新任务、奖励或训练样本。

在已安装并通过 `setup --check` 的独立环境运行 `tests/integrations/verl/` 中两个 CPU 测试；`test_seven_gpu_cpu.py --config-directory <已验收训练配置目录>` 显式指定原配置。测试验证尾批身份、掩码、归一化和 reference 角色，不启动 Ray 或 CUDA。

原候选的 11 项 CPU 检查已通过；全量 GPU 训练尚未验收。运行配置、数据、凭据和 checkpoint 保留在实验目录，不能将准备完成写成训练完成。
