# 控制台验证入口

当前代码基于 main `6e84af4692f43a5662dc20ef4f9d75a30459957e`。本文件列出可重复执行的验证和边界，历史离线界面的通过记录不作为真实接入验收依据。

## 前端

```sh
cd frontend
npm ci
npm test
npm run build
```

`verify-resources.mjs` 检查模板与已发布库存分离、配置复制、已移除演示路径和网页开发模板不再打包。`verify-flows.mjs` 沿用项目原 React hook／DOM 树测试方式，覆盖开发入口移除、CLI 发布指引与源码查看保留、真实选择、后端校验、重复点击、刷新恢复、YAML 错误拒绝、发布等待 Hub、固定资源启用，以及训练请求和真实停止状态。`verify-api.mjs` 覆盖分页、身份、权限头、操作 kind、部分失败、结果游标与增量读取。

这些测试使用可控 HTTP 响应；它们不是生产环境浏览器操作记录。TypeScript 和生产构建单独执行。

## Python 与现有业务边界

在安装了仓库 SDK、Bridge Web 依赖和现有安装器依赖的环境执行：

```sh
python -m unittest discover -s python/uenv_sdk/tests
python -m unittest \
  tests.test_web_bridge tests.test_web_catalog tests.test_web_runs \
  tests.test_web_management tests.test_verl_jobs tests.test_console_deployment \
  tests.test_dataset_publication tests.test_public_config_export \
  tests.test_bridge_dataset_selection tests.test_component_boundaries \
  tests.test_client_settings tests.test_installer_operations tests.test_configuration_update
```

发布用例生成真实 wheel、schema、源码与数据产物，检查固定产物重试和源码／wheel 同源。HTTP 用例启动真实 aiohttp 传输和私有 SQLite；Hub、节点维护和 Ray 外部边界使用替身，检查实际调用参数、权限、版本和恢复。VeRL 适配测试验证固定提交 ID、丢失回执、停止后采样取消、指标截断与检查点标记，不执行 GPU 参数更新。

## 原生协议与发行

```sh
python contracts/tools/build_contracts.py
git diff --check
cargo test --locked --workspace --lib --tests
```

协议由源定义生成；重复生成应一致。原生测试包含 GetRunSpec 的原记录读取、Worker 分页／筛选和 Hub 分类目录。另需检查实际安装后的 SDK／Bridge wheel 包含 `web_state.py`、VeRL `jobs.py` 和生成协议，而不是只从源码目录导入成功。发行构建脚本原本包含 deploy、examples 以及三个平台 wheel，新增文件沿原打包规则交付；本次不替代完整平台构建。

现有 `.github/workflows/unified.yml` 保留全仓回归，并扩展控制台专项。Rust 步骤放在大范围 Python 回归之前，避免无关 Python 依赖失败导致本次原生改动完全未执行。

## 必须分开报告的验收

真实 Hub／Server／Worker 联调应使用固定资源完成发布、启用、评测、取消及导出，核查刷新、部分失败和回执丢失。真实训练应至少完成两次参数更新，确认采样使用新参数版本，并验证停止、采样取消和检查点。

本次环境缺少 Rust 工具链，不能把原生测试源代码计作编译通过。Chromium 本地页面访问被环境策略返回 `ERR_BLOCKED_BY_ADMINISTRATOR`，未获得浏览器实测通过结果。无真实 GPU／集群验收，也未部署生产服务。最终交付日志分别记录实际执行的测试数、跳过项、构建与补丁检查，不把以上限制合并为“全部通过”。
