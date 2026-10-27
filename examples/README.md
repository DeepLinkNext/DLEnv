# UEnv 代码示例

- [数据集示例](datasets/README.md)：按原始训练/评测划分使用完整数据。
- [slime 训练入口](slime/README.md)：原生同步训练、正式 UEnv 评分与独立验证。
- [VeRL 训练入口](verl/README.md)：真实模型采样、UEnv 评分与参数更新，默认完整 epoch。
- `quickstart/`：评测、轨迹采集和训练的配置模板，数据身份需填写实际准备结果。
- `tutorial_qa/`：数据集开发模板，`code_package/` 放代码与测试，`data_package/` 放数据与附件。
- `tutorial_agent/`、`tutorial_tools/`：智能体和工具的开发模板。
- [自定义训练框架](framework/README.md)：输入转换、真实采样回调和结果消费。
- `scripts/`：任务配置、执行和结果导出脚本。

正式数据集示例不使用 `tests/fixtures/manual_examples/` 中的原创小样本；这些内容仅用于快速离线回归测试。程序发行构建包含本目录，源码和发行版本必须与运行服务匹配。

评测、采集和训练配置都在各自的运行 YAML 中声明 `dataset`；不再使用单独的数据选择文件。

## 目录边界

这里只保留公开接口的使用示例、可填写配置和教学组件。正式模块不得从本目录导入实现或读取必需资源。
数据源定义、官方划分和专用准备入口随各 `packages/datasets/` 包交付；通用准备发布使用 `uenv data prepare/publish`。
旧 `full_dataset.py` 发布入口已移除；已有发布和运行身份不改写。VeRL 正式配方由安装的 Bridge 导出，维护补丁位于 `scripts/integrations/verl/`。
