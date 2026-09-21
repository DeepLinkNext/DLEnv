# 安装后任务验收材料

两条自建题目和运行配置仅供维护者验证真实 Hub、Server、Worker 的任务链路，不是完整数据集，也不是默认部署内容。

先完成不带数据集的安装检查：设置 `UENV_DEPLOYMENT_TEST_HOME` 为独立测试安装目录，以已安装的 Python 运行 `python -m unittest tests.integration.test_auto_deployment -v`。它检查服务与注册、默认组件、空数据发布和未创建实验目录。

任务验收另用明确声明测试数据的隔离部署。在仓库根目录使用具备构建依赖的 SDK 环境准备发布：

```python
from pathlib import Path
import os
from uenv.sdk.data_publication import build_dataset_release

build_dataset_release(
    Path("packages/datasets/gsm8k"),
    {"id": "tutorial-gsm8k", "revision": "demo-v1", "split": "test", "subset": ""},
    Path("tests/fixtures/deployment/questions.jsonl"),
    Path(os.environ["UENV_TEST_DATA_RELEASE"]),
)
```

在测试用 `worker.yaml` 的 `components.datasets` 填入上述数据身份、输出目录的绝对路径 `source` 和 `process_profiles: [tutorial]`，再安装到独立目录。安装器使用已有的声明安装逻辑；测试不向默认发行包塞入题目。安装成功后设置：

```bash
export UENV_DEPLOYMENT_TEST_HOME=/absolute/path/to/isolated/task-deployment
export UENV_DEPLOYMENT_TEST_RUN="$PWD/tests/fixtures/deployment/run.yaml"
"$UENV_DEPLOYMENT_TEST_HOME/current/venv/bin/python" -B -m unittest tests.integration.test_auto_deployment -v
```

测试以本机协议服务提供固定模型响应，检查两条题目的回答、评分、轨迹，以及算术、文件读写、终端和附件导出。任务预算默认 600 秒，可用 `UENV_DEPLOYMENT_TEST_TIMEOUT` 显式调整；这不代表真实模型或 GPU 训练验收。
