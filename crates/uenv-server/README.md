# UEnv Server

接收 Bridge 的统一 BatchRequest，持久化 RunSpec 和任务，安排 Worker 并接收结果。

- domain：调度实体与接口，不执行远程命令。
- application：提交、调度、取消、扩缩容和事务顺序。
- infrastructure：SQLite 仓储、Worker 注册、部署驱动与文件存储。
- interfaces：uenv.v1 gRPC、指标和 HTTP 运维接口。
- bootstrap/config：服务组装和管理员部署配置。

构建、运行与验证见仓库根 README 和 docs/development/unified_migration.md。
数据集业务、工具和评分不进入 Server。
