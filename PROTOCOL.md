# 公共协议

唯一人工维护源为 contracts/proto/uenv/v1/，协议包继续使用 uenv.v1。
执行 make contracts 生成 descriptor、schema、Python 类型及字段字典；Rust 类型由 uenv-contracts 的构建脚本从同一 descriptor 生成。
Server、Worker、Python SDK 与 Bridge 都使用这套协议。数据集新增业务字段在本包 Python models.py 定义并生成扩展 schema。

字段说明见 docs/generated/field_dictionary.md。包加载只能通过发布清单及精确身份校验，不另设部署级 Python 入口覆盖。
