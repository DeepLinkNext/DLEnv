# 数据集示例

选择一个数据集，查看其实现文件、数据准备与发布命令，以及带注释的评测、轨迹采集或训练配置。下表列出各数据集提供的官方划分。

| 数据集 | 训练 | 评测 |
|---|---|---|
| [dscodebench](dscodebench/README.md) | — | test（1000） |
| [gsm8k](gsm8k/README.md) | train（7473） | test（1319） |
| [olymmath](olymmath/README.md) | — | OlymMATH-EN-EASY（100）、OlymMATH-EN-HARD（100）、OlymMATH-ZH-EASY（100）、OlymMATH-ZH-HARD（100） |
| [pubmedqa](pubmedqa/README.md) | 官方10折，各450 | test 500；各折dev 50 |
| [scitab](scitab/README.md) | — | test（1224） |
| [swe_lite](swe_lite/README.md) | — | dev（23）、test（300） |
| [swe_pro](swe_pro/README.md) | — | test（731） |
| [swe_smith](swe_smith/README.md) | train（41103） | — |
| [swe_verified](swe_verified/README.md) | — | test（500） |

PubMedQA 使用官方十折划分，每次选择一折。SWE-Smith 原始 59,136 条中当前 Adapter 支持 41,103 条有题目描述的训练样本；报告明确列出此限制。开发评测集不会被重新命名为训练集。所有原始文件及必要评分附件都参与完整性校验。

开发自己的数据集，见[接入新的数据集](../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md)。
