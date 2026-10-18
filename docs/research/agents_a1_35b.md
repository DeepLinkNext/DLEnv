# Agents-A1 35B 模型技术调研报告

> 资料截止日期：2026-10-12
>
> 调研对象：InternScience/Agents-A1（35B-A3B）
>
> 报告范围：模型定位、架构、训练方法、公开评测、可复现性、开放程度与部署成本。本文没有进行本地模型部署或独立 benchmark 复现；文中的模型成绩均为发布方报告值，除非另有说明。

## 1. 执行摘要

Agents-A1 是 InternScience 发布的一款面向长程 Agent 任务的开放权重模型。它以 Qwen3.5-35B-A3B 为初始化模型，在约 10 万条长程轨迹上完成全领域监督微调，再分别训练搜索、科研、指令遵循和工具调用等领域的教师模型，最后通过多教师、按领域路由的 on-policy distillation 将专项能力迁移回一个统一模型。发布方将这条路线概括为“扩展 Agent horizon，而不是继续扩大模型参数”。

模型采用 MoE 架构，总参数约 35B，每个 token 激活约 3B 参数，原始配置支持 262,144 tokens 上下文，并保留 Qwen3.5 系列的视觉编码器。权重采用 Apache-2.0 许可证，官方提供 BF16、FP8 和 GGUF 等版本，可通过 vLLM、SGLang 或 Transformers 运行，并可暴露 OpenAI 兼容接口。[模型卡](https://huggingface.co/InternScience/Agents-A1)与[模型配置](https://huggingface.co/InternScience/Agents-A1/raw/main/config.json)已经公开。

从发布方结果看，Agents-A1 相比直接基座 Qwen3.5-35B-A3B，在长程搜索、科学研究、机器学习工程、严格指令遵循和多轮工具调用上取得了广泛提升。它在 SEAL-0、HiPhO、FrontierScience-Olympiad、FrontierScience-Research 和 IFBench 等部分任务上超过了报告中选取的超大模型；在 BrowseComp、SciCode、MLE-Bench-Lite、HLE、LongBench V2、MatTools 等任务上仍落后于最强对照模型。因此，“达到万亿参数模型水平”适合解释为部分长程 Agent 基准上的竞争力，不能扩展成通用能力、工程能力或部署效率的全面等价。

当前公开证据有三个主要限制。第一，比较表混合了其他模型的官方结果和作者复现结果，并非所有模型都运行在完全相同的工具、采样参数、预算和评测环境中。第二，论文、模型卡和仓库评测说明存在需要固定版本后再核对的口径差异，例如 BrowseComp 的 pass@1 与 retry@5，以及 0.6、0.7、0.85、1.0 等不同温度设置。第三，权重和部分评测代码已经开放，但训练数据、数据合成流水线、训练代码以及部分完整评测所需的 harness 或大体积材料尚未开放。

基于现有材料，可以形成以下判断：

- Agents-A1 最有说服力的价值，是证明针对长程交互轨迹进行后训练，能让 35B-A3B 级模型在若干 Agent 任务上显著超过自身基座。
- 它的优势集中在有工具、有外部反馈、有较长行动链的任务，普通问答成绩无法代表这种能力，Agent 榜单成绩也不能脱离运行框架单独解释。
- 35B-A3B 降低的是每 token 的主要计算量，并没有把模型变成一个只需按 3B 权重装载的模型；完整权重、长上下文状态和运行时缓冲仍构成主要显存成本。
- 当前版本适合进入实际任务验证和工程评估。仅凭发布方榜单，尚不足以证明生产环境中的稳定性、安全性、吞吐、成本和长时间故障恢复能力。

## 2. 模型身份与基本规格

### 2.1 发布信息

Agents-A1 由上海人工智能实验室 AI for Science 团队的 InternScience 项目发布。35B-A3B 权重、技术报告和部分评测代码于 2026 年 6 月公开；arXiv 技术报告当前版本为 2026 年 7 月 13 日提交的 v2。项目还在 7 月发布了 4B 版本及多种量化版本。[项目主页](https://internscience.github.io/Agents-A1/)、[技术报告](https://arxiv.org/abs/2606.30616)和[代码仓库](https://github.com/InternScience/Agents-A1)相互链接。

“35B-A3B”中的 35B 指总参数规模，A3B 表示一次 token 前向计算中激活的参数规模约为 3B。MoE 只激活少数专家，可以减少相对于 35B 稠密模型的计算量；所有专家权重仍需被加载或分布到设备上，因此模型的存储和显存需求仍接近 35B 权重模型。

### 2.2 主要规格

| 项目 | 公开规格 | 说明 |
|---|---|---|
| 初始化模型 | Qwen3.5-35B-A3B | 论文明确说明从该模型开始 SFT |
| 模型类型 | Qwen3.5 MoE，多模态条件生成 | Hugging Face 架构名为 `Qwen3_5MoeForConditionalGeneration` |
| 总参数 | 约 35B | Hugging Face 模型页标记为 35B |
| 激活参数 | 约 3B/token | 来自 35B-A3B 命名及发布说明 |
| Transformer 层数 | 40 | 文本配置值 |
| 路由专家 | 256 个 | 每 token 选择 8 个，另有共享专家 |
| 注意力结构 | 线性注意力与全注意力混合 | 每 4 层中前三层为线性注意力，第四层为全注意力 |
| 上下文上限 | 262,144 tokens | 配置和官方服务示例均使用该值 |
| 视觉编码器 | 27 层 | 原始权重包含图像与视频 token 配置 |
| 权重与量化 | BF16、FP8、GGUF 等 | 官方 Hugging Face collection 提供多个版本 |
| 推理框架 | Transformers、vLLM、SGLang | 官方给出三类使用方式 |
| 许可证 | Apache-2.0 | 权重页与代码仓库均采用该许可证 |

上述结构来自公开的 [`config.json`](https://huggingface.co/InternScience/Agents-A1/raw/main/config.json)。该配置还包含一个多 token prediction 隐藏层、2 个 KV heads、16 个 attention heads，以及 1:3 的全注意力与线性注意力比例。混合注意力结构有利于控制长上下文状态成本，但“配置允许 256K”只证明服务端可以接受这一长度，不能单独证明模型在 256K 全范围内都具有稳定召回和推理质量。

### 2.3 能力定位

发布方将模型能力分为六个评测方向：长程搜索、工程任务、科学研究、指令遵循、通用 Agent 任务和科学 Agent 任务。其目标任务通常包含以下过程：

1. 将目标拆分为若干可执行步骤；
2. 在搜索、网页读取、代码执行或领域工具之间选择动作；
3. 根据工具观察更新计划；
4. 在长上下文中保存约束和关键状态；
5. 验证中间结果并从失败中恢复；
6. 在达到目标或耗尽预算时结束任务。

因此，Agents-A1 的定位更接近可嵌入 Agent runtime 的策略模型。模型本身不提供搜索引擎、网页提取器、代码沙箱、任务状态或评分器；这些能力由外围系统提供，模型通过函数调用和多轮消息使用它们。公开榜单测量的是模型和对应 Agent harness 共同完成任务的结果。

## 3. 技术路线：从长轨迹到统一 Agent 模型

### 3.1 Knowledge-Action Graph

Agents-A1 将长程 Agent 能力拆成五类原子能力：信息获取、工具调用、可执行迭代、证据验证和约束跟踪。训练基础设施用 Knowledge-Action Graph（KAG）记录四类对象：

- 领域材料与证据；
- 搜索、代码修改、工具调用等动作；
- 工具返回、执行日志和中间产物等观察；
- 正确性、证据支持、约束满足和目标完成等验证结果。

与只保存问题和最终答案的数据相比，KAG 保留了一次任务怎样被搜索、执行、检查、失败、修复和完成。论文使用 proposer、solver、verifier 的自博弈过程扩展图中的任务与轨迹；候选轨迹只有在答案可验证、过程包含有效中间决策、使用了所需证据且没有明显捷径时才会被保留。[KAG 与自博弈方法](https://arxiv.org/html/2606.30616v2#S2.SS2)

这一设计的实际意义在于，训练目标覆盖了 Agent 的过程行为。它也带来明显依赖：训练质量取决于工具环境、教师模型、验证器和过滤规则。论文主要给出方法和聚合统计，没有开放足够材料来独立审计整个数据生成链。

### 3.2 多领域数据

全领域 SFT 使用约 10 万条轨迹，平均长度约 45K tokens。论文公开的平均长度如下：

| 数据领域 | 平均 token 长度 |
|---|---:|
| 深度研究与搜索 | 44K |
| 编码与机器学习工程 | 48K |
| 科学推理与问题求解 | 37K |
| 指令遵循 | 3K |
| 通用 Agent 任务 | 39K |
| 总体 | 45K |

SFT 从 Qwen3.5-35B-A3B 开始，训练 1 个 epoch，最大序列长度为 131,072，batch size 为 16，学习率为 `1e-5`，只在模型响应 token 上计算交叉熵损失。短样本采用 packing，并使用 attention mask 隔离不同样本。[SFT 数据和超参数](https://arxiv.org/html/2606.30616v2#S4.SS1)

论文还披露了部分领域数据构成：

- 科学问题语料约 15K 条，同时生成纯推理和带搜索、网页访问、代码、论文检索工具的轨迹；
- 指令遵循使用约 13K 条筛选后的 Nemotron-RL 多约束样本，并自建约 10K 条长上下文问答数据；
- 搜索教师的 RL 数据约有 2,000 个多跳问题，先由 SFT 模型对每题尝试 5 次，再选择同时出现成功和失败轨迹的问题；
- 机器学习工程数据来自 MLE-Dojo 和已结束的 Kaggle 类任务，轨迹保留代码版本树、运行日志、分数、无效节点和最终提交记录。

这些数字有助于理解训练规模，但不足以判断数据去重范围、与公开 benchmark 的潜在重叠、教师模型构成和人工审核比例。报告没有提供完整数据清单或污染检测结果。

### 3.3 三阶段训练

第一阶段是全领域 SFT。其目标是让一个模型先学会多类长程任务的基本交互格式和行为。发布方结果显示，这一阶段显著提高了搜索、工程和部分科研任务，但在 IFBench、HLE、LongBench V2 和通用 Agent 任务上出现下降。作者将其归因于不同领域的思考模式发生冲突：长指令任务偏向单轮长思考，搜索任务偏向多轮工具调用和较短的逐步思考。

第二阶段针对不同领域训练教师模型：

- 搜索教师先做领域 SFT，再使用 GRPO 强化学习。奖励包含答案正确性、搜索效率、重复查询惩罚和输出格式；
- 科研教师使用增强后的科学问题和有工具/无工具轨迹做专项 SFT；
- 指令教师依次进行可验证约束 RL 和长上下文学习 RL；
- 工具调用教师同时使用最终任务成功奖励和失败轨迹的过程完成度，使模型学习选工具、填参数、处理错误和决定何时结束。

第三阶段将各领域教师蒸馏回统一学生。学生从全领域 SFT checkpoint 初始化，在自己的 on-policy 轨迹上接受对应领域教师指导。训练采用硬领域路由，每个样本只交给本领域教师；工具输出、用户轮次和环境观察保留在上下文中，但不参与 loss。不同领域先在内部求平均，再按领域求平均，避免高频领域或长轨迹主导更新。[多教师 OPD 方法](https://arxiv.org/html/2606.30616v2#S4.SS3)

Salient Vocabulary Alignment（SVA）没有只约束已经采样出的单一 token，而是在教师概率最高的一组候选 token 上对齐学生与教师的分布。这样可以向学生传递更多局部策略信息，同时避免对完整词表计算蒸馏损失。论文结果也显示统一学生并不总能超过每个专项教师；OPD 的主要收益是把多个教师的优势压缩到一个可部署模型，并改善全领域 SFT 的能力失衡。

### 3.4 对“Scaling the Horizon”的解释

该概念包含两个不同层面：

- **训练 horizon**：使用平均 45K tokens 的动作—观察轨迹，让模型学习长期计划、状态保持和纠错；
- **执行 horizon**：评测时允许模型进行大量工具调用、搜索和代码执行，例如搜索任务最多 300 次模型调用，MLE-Bench 每题最多运行 12 小时。

它并不意味着单次推理成本固定或很低。模型参数较小可以降低一次前向计算成本，但长轨迹会增加生成 token、工具服务、沙箱运行和墙钟时间。部署评估应同时计算模型资源和整条任务轨迹成本。

## 4. 公开能力评测分析

### 4.1 发布方报告结果

下表整理了技术报告中的主要结果。Qwen3.5 列代表直接基座；“超大模型最佳值”是论文在 Kimi-K2.6、DeepSeek-V4-Pro（Max）和 GPT-5.5 之间报告的最高分。各 benchmark 的量纲和评分规则不同，不能纵向相加。

| 方向 | Benchmark | Qwen3.5-35B-A3B | Agents-A1 | 超大模型最佳值 | 观察 |
|---|---|---:|---:|---:|---|
| 长程搜索 | BrowseComp | 61.0 | 75.5 | 84.4 | 同规模提升明显，仍有差距 |
| 长程搜索 | XBench-DS-2510 | 77.0 | 86.0 | 90.0 | 接近最强对照 |
| 长程搜索 | SEAL-0 | 41.4 | 56.4 | 55.0 | 超过报告中的超大模型对照 |
| 长程搜索 | GAIA | 59.8 | 96.0 | 98.1 | 大幅超过基座，接近最强对照 |
| 工程 | SciCode | 37.1 | 44.3 | 56.1 | 同规模提升，仍明显落后 |
| 工程 | MLE-Bench-Lite | 24.2 | 43.9 | 72.7 | 提升显著，长程工程仍是弱项 |
| 科研 | HLE with tools | 47.4 | 47.6 | 54.0 | 相对基座几乎持平 |
| 科研 | HiPhO | 37.0 | 46.4 | 43.3 | 超过报告中的超大模型对照 |
| 科研 | FrontierScience-Olympiad | 64.5 | 79.0 | 78.0 | 略高于最强对照 |
| 科研 | FrontierScience-Research | 2.5 | 40.0 | 26.7 | 发布方报告中最突出的提升之一 |
| 指令遵循 | IFBench | 70.2 | 80.6 | 75.9 | 超过报告中的超大模型对照 |
| 长上下文 | LongBench V2 | 59.0 | 60.2 | 64.3 | 提升较小 |
| 通用 Agent | τ²-Bench | 81.2 / 32.5* | 79.8 | 82.2 | 环境差异导致基座复现值悬殊 |
| 通用 Agent | VitaBench | 26.0 | 38.8 | 49.0 | 有提升，仍落后最强对照 |
| 科学 Agent | MatTools | 21.0 | 47.1 | 68.8 | 提升明显，仍有较大差距 |
| 科学 Agent | MolBench-Bind | 46.0 | 56.8 | 62.2 | 有竞争力，未达到最佳 |

\* τ²-Bench 的 81.2 是 Qwen 官方值，约 32.5 是 Agents-A1 团队在自身环境中的复现值。论文认为差异可能来自代码版本和运行环境。

来源：[技术报告表 4 与表 9](https://arxiv.org/html/2606.30616v2#S5.SS2)、[官方模型卡](https://huggingface.co/InternScience/Agents-A1)。

### 4.2 可以得到的结论

相对于直接基座，Agents-A1 的能力增益覆盖面较广。GAIA、SEAL-0、FrontierScience-Research、IFBench、MLE-Bench-Lite、MatTools 等任务的变化表明，提升并不只是某一个 benchmark 的偶然波动。发布方也给出了 SFT 中间模型和领域教师的结果，可以看到全领域 SFT、专项教师和最终 OPD 模型之间的能力变化，形成了比只公布最终分数更完整的内部对照。

模型的强项主要集中在搜索、证据综合、科学问题求解、严格约束和专用工具流程。HLE 和 LongBench V2 的提升有限，说明长轨迹训练不会自动提高所有知识和长上下文能力。SciCode、MLE-Bench-Lite 和 MatTools 与最大模型仍有明显差距，反映出持续维护目标、跨多次实验积累状态、避免重复尝试和完成端到端工程闭环仍然困难。

“35B 达到 1T 性能”的说法来自选择若干任务逐项比较，而不是统一综合分。在 SEAL-0、HiPhO、FrontierScience 和 IFBench 上，这一说法得到发布方结果支持；在 BrowseComp、工程、HLE、LongBench、通用 Agent 和部分科学工具任务上，超大模型仍然领先。更准确的表述是：Agents-A1 在部分长程 Agent 专项能力上达到或超过报告中选取的超大模型，同时保持了 35B MoE 的模型规模。

### 4.3 尚未被充分证明的能力

公开报告没有形成以下结论所需的证据：

- 通用中文对话、写作、知识问答和普通代码生成的整体质量；
- 256K 上下文范围内随长度变化的稳定召回、约束保持和多轮状态准确率；
- 图像、视频理解的综合能力。模型保留视觉结构，HiPhO 也包含多模态物理题，但发布材料的重点和大多数结果仍是文本 Agent；
- 生产并发、吞吐、首 token 延迟、长任务成功耗时和单位成功任务成本；
- 提示注入、越权工具调用、危险代码执行、隐私信息处理等 Agent 安全能力；
- 服务中断、工具超时、上下文截断和进程重启后的恢复能力。

这些空白不表示模型一定表现较差，只表示现有公开材料不能支持确定结论。

## 5. 评测可信度与可复现性

### 5.1 比较条件没有完全统一

技术报告说明：优先引用其他模型技术报告中的官方结果；没有官方成绩时，再使用 Agents-A1 的协议自行评测。这种做法扩大了模型覆盖面，但比较表会混合不同时间、框架版本、系统提示、工具实现、采样策略和推理预算。即使 benchmark 名称相同，模型能够看到的网页内容、搜索结果、总结模型和代码环境也可能不同。

科学任务还采用了不对称工具条件。Agents-A1 使用搜索、网页访问、代码和 scholar 工具；HiPhO、FrontierScience-Olympiad 和 FrontierScience-Research 的部分对照模型引用 tool-free 成绩。作者解释这样可以避免把其自建工具协议施加给未针对该协议训练的模型，但结果衡量的是不同系统配置下的最终能力，不能被解释为纯模型权重的等条件比较。[评测设置](https://arxiv.org/html/2606.30616v2#S5.SS1)

### 5.2 Agent harness 对成绩影响很大

搜索框架为模型提供网页搜索、网页提取与摘要、Python 沙箱；网页内容在进入 Agent 上下文前还会经过独立总结模型处理。搜索质量、页面可访问性、摘要模型和沙箱实现都会影响最终分数。公开 Search README 还要求配置 Serper、Jina、SandboxFusion、摘要模型和 judge 模型，因此复现并非只需下载 Agents-A1 权重。[搜索评测框架](https://raw.githubusercontent.com/InternScience/Agents-A1/main/evaluation/Search/README.md)

MLE-Bench-Lite 的每个任务使用一张 H200，墙钟预算为 12 小时，并运行 3 个随机种子。模型通过代码版本树、持久笔记和独立分析子 Agent 进行多轮优化。43.9 的 medal rate 代表这一完整系统在高预算下的任务成功率，不能映射成短时间代码问答质量。[MLE 评测协议](https://raw.githubusercontent.com/InternScience/Agents-A1/main/evaluation/MLE/README.md)

τ²-Bench 是环境敏感性的直接例子：同一 Qwen3.5-35B-A3B 的官方值为 81.2，作者复现约为 32.5。如此大的差异说明模型比较必须绑定评测代码版本、用户模拟器、模型服务、工具 schema 和完整推理配置。

### 5.3 公开材料存在口径差异

目前至少有以下设置需要在复现前固定到同一代码提交并核对：

| 项目 | 公开材料中的口径 |
|---|---|
| BrowseComp 汇报方式 | 论文称搜索任务主要指标为 pass@1；Search README 称 BrowseComp 使用最多 5 次重新开始的 retry@5 |
| 通用推理温度 | 论文比较部分称 GPT-5.5 以外模型使用 0.7 |
| 模型推荐温度 | 模型卡推荐 0.85、`top_p=0.95`、`top_k=20`、`presence_penalty=1.1` |
| IF/LongBench 温度 | 对应 README 使用 1.0 和 `presence_penalty=1.5` |
| HiPhO/FrontierScience 温度 | Science README 使用 0.6 |

不同任务采用不同温度本身是合理的，问题在于结果表没有为每一个数字提供完整、唯一的运行清单。BrowseComp 的 pass@1 与 retry@5 会直接改变指标含义，尤其需要澄清。技术报告、仓库 README 和模型卡可能对应不同更新时间，后续复现应记录模型 revision、代码 commit、benchmark 数据版本、外部工具版本、系统提示和所有采样参数。

### 5.4 统计与数据审计限制

MolBench 和 MatTools 等部分任务报告了三次运行平均值，MLE-Bench 也使用三种子；许多其他表格只给出单个分数，没有置信区间或逐题输出。搜索任务依赖实时互联网，同一问题在不同日期可能得到不同结果。LLM judge、用户模拟器和网页摘要模型也会引入额外随机性。

论文描述了去重、质量过滤和人工审核，却没有公开完整训练集、逐 benchmark 污染检查、教师轨迹或审核统计。搜索、科学和指令数据都可能使用公开网页或公开问题源；缺少材料时，无法独立排除与评测题目或近似题目的重叠。因而，现有分数应视为有价值的发布方证据，独立可复现性仍有限。

## 6. 开放程度与生态成熟度

### 6.1 已公开内容

| 内容 | 状态 | 实际可用性 |
|---|---|---|
| BF16 模型权重 | 已公开 | Hugging Face Transformers 格式 |
| FP8 与 GGUF 版本 | 已公开 | 官方 collection 提供多种部署选择 |
| tokenizer、chat template、模型配置 | 已公开 | 可由 Transformers、vLLM、SGLang 读取 |
| 代码许可证 | Apache-2.0 | 允许商业使用和修改，仍需遵循许可证条款 |
| 搜索评测 | 代码已公开 | 依赖多个外部 API 和服务 |
| τ²-Bench、VitaBench 等工具评测 | 代码或封装已公开 | 部分大文件、缓存和运行产物未包含 |
| IF、LongBench、科学评测 | 主要为协议说明和外部 benchmark 链接 | 需要结合官方 benchmark 与自备工具框架 |
| MLE 评测 | 协议和工具接口已说明 | 仓库明确标注正式 agentic harness 尚待发布 |

官方模型页当前没有托管推理 Provider，使用者需要自行部署或寻找第三方服务。官方仓库给出的评测框架覆盖面较广，其中 Search 和 Tools 目录有实际运行代码；Tools README 同时说明发布内容属于 code-first 子集，一些 MatTools fixture、MolBench oracle、生成文档和历史结果没有包含。[Tools 公开范围](https://raw.githubusercontent.com/InternScience/Agents-A1/main/evaluation/Tools/README.md)

### 6.2 未公开或不完整内容

当前没有公开完整的训练数据、数据合成流水线、训练代码、教师模型、on-policy distillation 实现、训练日志和计算资源统计。论文提供了算法公式、训练阶段、部分超参数和聚合数据规模，可以理解方法，但不足以从基座重新训练出 Agents-A1。

评测代码的开放程度也不一致。搜索评测包含推理与评分代码；工具目录包含多个 benchmark 的代码子集；IF 和 Science 目录主要给出外部数据集、推理参数及协议；MLE README 明确写有“evaluation code coming soon”。因此，项目更适合描述为“开放权重、公开方法、部分开放评测”，暂时不属于训练全过程可复现的完全开放模型。

### 6.3 成熟度风险

发布材料没有提供正式的安全模型卡、已知风险清单、生产支持周期或版本兼容矩阵。官方启动示例依赖较新的 Qwen3.5 MoE、reasoning parser 和 tool-call parser 支持；不同 vLLM、SGLang、Transformers 版本对混合线性注意力、FP8、视觉编码器和长上下文的支持可能不同。

量化生态已经形成，说明社区部署兴趣较高；量化版本的准确率、工具调用格式、长上下文质量和多模态能力不能从原始 BF16 成绩直接推导。选择具体量化版本时，需要把它视为独立部署对象，而不是仅按权重位宽估算效果。

## 7. 部署成本与工程可用性

### 7.1 官方运行方式

官方支持 SGLang 和 vLLM，并通过 `/v1` 提供 OpenAI 兼容接口。工具调用需要启用对应 parser：SGLang 使用 `qwen3_coder` tool-call parser，vLLM 还需启用自动工具选择。文本任务可以在 vLLM 中使用 `--language-model-only` 跳过视觉编码器，为 KV cache 和运行时缓冲释放显存。[官方部署命令](https://github.com/InternScience/Agents-A1#usage)

模型卡给出的通用推荐采样参数为：

```text
temperature=0.85
top_p=0.95
top_k=20
min_p=0.0
presence_penalty=1.1
repetition_penalty=1.0
```

这些是发布方的通用生成建议，不等同于各 benchmark 的复现参数。部署方需要由具体任务配置生成参数，并记录在可追溯的运行配置中。

### 7.2 权重与显存下限

按 35B 参数做不含元数据、量化 scale 和运行时缓冲的粗略估算：

| 权重格式 | 仅权重理论量级 | 工程含义 |
|---|---:|---|
| BF16 | 约 70 GB | 通常需要 80 GB 以上显存或多卡；满 256K 上下文还需要额外空间 |
| FP8 | 约 35 GB | 适合高显存单卡或多张消费卡，实际兼容性取决于 GPU 与推理框架 |
| 8 bit GGUF | 约 35 GB，加格式开销 | 更适合 llama.cpp 类运行时，吞吐和 offload 方式另行评估 |
| 4 bit GGUF | 约 17.5 GB，加格式开销 | 降低装载门槛，质量与工具格式稳定性需要重新测量 |

这些数字只是权重下限。实际显存还包括视觉编码器、未量化张量、量化 scale、CUDA kernel workspace、MoE buffer、批处理空间和上下文状态。官方文档展示了“1 GPU、262K context”的命令，却没有在同一处说明 GPU 型号、权重格式、并发数和实际显存占用；这一示例应理解为软件参数能力，不能据此认定普通单卡能够装载 BF16 并稳定跑满 256K。

### 7.3 长上下文成本

Agents-A1 每四层只有一层全注意力，其余为线性注意力，这有助于降低相对于全层标准注意力的长上下文缓存成本。长上下文仍会影响：

- prefill 时间和首 token 延迟；
- 单实例可用并发；
- 多轮工具结果在上下文中的累积量；
- 300 次调用等长任务的 token 与外部服务费用；
- 服务超时、调度和任务取消后的资源回收。

模型的 SFT 最大序列长度为 131K，而配置与服务长度为 262K。训练轨迹平均长度是 45K。由此可以确认模型在训练中接触了大量长轨迹，但不能直接推断 131K 到 262K 区间的任务质量与短上下文完全一致。

### 7.4 工具调用和框架耦合

Agents-A1 使用 Qwen3 reasoning parser 和 Qwen3 Coder tool parser。外围 Agent runtime 仍需负责：

- 定义工具 schema 和权限；
- 执行工具并返回观察；
- 保存任务状态和产物；
- 限制调用次数、墙钟时间和资源预算；
- 处理参数错误、超时、重试、取消与清理；
- 识别最终答案并执行评分。

官方搜索成绩还依赖搜索引擎、网页抽取、页面总结、Python 沙箱和 LLM judge。模型迁移到另一套 Agent 框架后，工具描述、消息模板、错误文本和终止规则都会变化，公开分数不会自然保持。工程接入应优先复用目标系统现有的模型服务、Agent 生命周期和工具契约，由模型作为推理端接入，避免把官方 benchmark harness 误当成生产任务管理系统。

### 7.5 工程可用性结论

Agents-A1 已具备开放权重模型的基本部署条件：标准模型格式、Apache-2.0 许可证、主流服务框架支持、OpenAI 兼容接口、原生 reasoning/tool parser，以及多个精度版本。35B-A3B 使它在单 token 计算量上比同总参数稠密模型更有吸引力。

其主要工程不确定性集中在满长度显存和吞吐、不同 GPU 上的 FP8 支持、量化质量、工具格式稳定性、长时间任务恢复以及框架版本兼容。官方材料没有给出足够的生产性能数据，也没有证明 256K、多模态和高并发可以同时达到榜单所体现的任务质量。现阶段最稳妥的技术定位，是一款值得重点关注的长程 Agent 开放权重模型，其公开结果证明了专项后训练的潜力，生产可用性仍需由目标运行环境的实际结果确认。

## 参考资料

1. InternScience, [Agents-A1 项目主页](https://internscience.github.io/Agents-A1/).
2. Bai et al., [Scaling the Horizon, Not the Parameters: Reaching Trillion-Parameter Performance with a 35B Agent](https://arxiv.org/abs/2606.30616), arXiv:2606.30616v2, 2026.
3. InternScience, [Agents-A1 Hugging Face 模型卡](https://huggingface.co/InternScience/Agents-A1).
4. InternScience, [Agents-A1 模型配置](https://huggingface.co/InternScience/Agents-A1/raw/main/config.json).
5. InternScience, [Agents-A1 GitHub 仓库](https://github.com/InternScience/Agents-A1).
6. InternScience, [Search Evaluation README](https://raw.githubusercontent.com/InternScience/Agents-A1/main/evaluation/Search/README.md).
7. InternScience, [Instruction Following Evaluation README](https://raw.githubusercontent.com/InternScience/Agents-A1/main/evaluation/IF/README.md).
8. InternScience, [Science Evaluation README](https://raw.githubusercontent.com/InternScience/Agents-A1/main/evaluation/Science/README.md).
9. InternScience, [MLE Evaluation README](https://raw.githubusercontent.com/InternScience/Agents-A1/main/evaluation/MLE/README.md).
10. InternScience, [Tools Evaluation README](https://raw.githubusercontent.com/InternScience/Agents-A1/main/evaluation/Tools/README.md).
