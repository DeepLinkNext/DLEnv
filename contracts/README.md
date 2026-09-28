# 协议定义与生成

`proto/uenv/v1/` 是系统消息、服务和字段规则的定义源。`backends.json` 声明内置后端；`tools/` 维护生成器和编译依赖。生成结果包括本目录的 Schema、`generated/` 中的协议描述与 Python 代码，以及 SDK 资源、作者类型和字段文档。

在仓库根目录执行：

```bash
python -m pip install -r contracts/tools/requirements-contracts.txt
make contracts
```

`tools/build_contracts.py` 调用 `proto_contracts.load_contracts()` 编译并读取协议，再调用 `build_author_types.write_author_types()` 生成作者类型。修改定义后从这个入口重新生成，不手工修改产物。Rust 构建继续消费 `generated/uenv.pb`。
