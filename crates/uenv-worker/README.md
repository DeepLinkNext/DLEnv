# UEnv Worker

执行 Server 已锁定的计划，不再次选择数据集、Agent、Backend 或采样参数。

- application/episode_service.rs：任务接收、持久化、取消、恢复和结果确认。
- application/package_installation.rs：统一安装与校验数据集、Agent、工具代码包。
- application/managed_executor.rs：组装实际后端与隔离的 Python 角色。
- interfaces/worker_grpc.rs：任务 RPC、心跳、结果与清理确认上报。
- main.rs：读取部署配置并启动服务。

共享后端、进程管理、轨迹与评分控制在 crates/uenv-runtime。
作者接口与 Python 角色在 python/uenv_sdk，具体实现位于 packages。
构建和启动只使用根 Workspace，详见仓库 README。
