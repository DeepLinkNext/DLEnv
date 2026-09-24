# UEnv Bridge

CLI、Python 客户端和浏览器共用 UEnvClient；不存在任务专用启动脚本。

- client.py：准备和提交统一批次，查询状态、结果和授权文件，取消任务。
- cli.py：读取 run.yaml 和标准化 JSONL，调用同一客户端。
- web.py / web_assets：浏览器适配与静态页面，调用同一客户端。
- training.py / integrations/verl/adapter.py / integrations/verl/agent_loop.py：把统一结果及轨迹交给训练器。
- model_gateway.py：连接训练器提供的模型服务，保留真实 token 与策略版本信息。

安装：python -m pip install -e 'python/uenv_bridge[training,web]'。
浏览器：uenv-web --endpoint http://127.0.0.1:SERVER_PORT。
默认只监听 127.0.0.1:8090。需要远程访问时使用 TLS 反向代理。

run.yaml 和 SDK 传入的 RunSpec 是同一份配置。标准化样本每行包含 task 和可选 private_data。
原始样本先由数据集包的 DatasetAdapter 准备；Bridge 不实现数据集评分或特殊调度。
训练器负责模型服务与权重更新，原生 VeRL 入口和配置在 examples/verl/；VeRL 专用接入实现在 integrations/verl/，公共数据准备由 training_data.py 和 uenv training prepare 提供，使用现有 Bridge 提交、轨迹校验与转换路径。

评测批量输出仍使用同一客户端：

    uenv run --run run.yaml --samples samples.jsonl --endpoint http://127.0.0.1:SERVER_PORT --wait --batch-size 100 --output results.jsonl

--output 必须搭配 --wait，文件已存在时拒绝覆盖。
--wait 持续等待每批任务的终态，涵盖排队时间；Ctrl+C 可停止等待，已提交的任务仍可通过取消命令终止。
未指定 --output 时，stdout 每行仍是一条 EpisodeResult；运行汇总写 stderr。
SDK 使用 client.evaluate_prepared(prepared, batch_size=100, output="results.jsonl")，
返回汇总字典及 exit_code；不要在数据集 Scorer 中再汇总批次分数。
同一份已准备请求重试时保持 batch_size 不变；分批请求身份由原 batch_id 和切分位置确定。
