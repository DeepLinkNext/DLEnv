# VeRL 全量训练尾批补丁

本目录保存当前全量训练候选相对 VeRL 0.9.0 安装源码的修改，不另存一份完整第三方框架。`manifest.json` 记录修改前后文件 SHA256；必须核对基线字节，不能只比较版本号。

补丁保留训练集最后不足整批的真实样本；actor 计算使用零损失传输填充并按真实样本数归一化，log-prob 结果移除填充行；独立 reference 使用自己的通信角色。填充不产生新任务、奖励或训练样本。

在隔离的 VeRL 副本根目录执行 `git apply --check full_epoch_tail_batches.patch` 后应用补丁，核对目标摘要。不要直接修改共享安装环境。将该副本放在 Python 模块搜索路径首位后，在已有 VeRL 依赖环境运行 `tests/integrations/verl/` 中两个 CPU 测试；`test_seven_gpu_cpu.py --config-directory <已验收训练配置目录>` 显式指定原配置，不把实验配置放入源码。测试验证尾批身份、掩码、归一化和 reference 角色，不启动 Ray 或 CUDA。

原候选的 11 项 CPU 检查已通过；全量 GPU 训练尚未验收。运行配置、数据、凭据和 checkpoint 保留在实验目录，不能将准备完成写成训练完成。
