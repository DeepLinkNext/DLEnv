/* Explicitly synthetic UI fixtures. This prototype does not call any service. */
window.UENV_DEMO = {
  snapshot: '2026-09-15 10:42',
  datasets: [
    ['gsm8k','GSM8K','小学数学应用题与最终答案评分','数学'],
    ['pubmedqa','PubMedQA','医学文献问答与分类评分','问答'],
    ['olymmath','OlympMATH','数学推理与答案验证','数学'],
    ['scitab','SciTab','基于表格的科学陈述验证','问答'],
    ['dscodebench','DSCodeBench','数据科学代码任务与测试评分','代码'],
    ['swe_verified','SWE-bench Verified','经过人工验证的软件问题修复','代码'],
    ['swe_lite','SWE-bench Lite','精简的软件问题修复任务集','代码'],
    ['swe_pro','SWE-bench Pro','软件仓库中的复杂问题修复','代码'],
    ['swe_smith','SWE-smith','用于软件工程智能体训练的任务','代码']
  ],
  runs: [
    {id:'demo-run-01',name:'SWE Verified · 工具交互评测',dataset:'swe_verified',purpose:'evaluation',agent:'OpenHands',backend:'Docker',state:'dispatched',total:48,done:32,failed:2,active:8,queued:6,time:'10:32',model:'Qwen / 示例模型',scoring:true},
    {id:'demo-run-02',name:'GSM8K · 基线评测',dataset:'gsm8k',purpose:'evaluation',agent:'PlainAgent',backend:'Process',state:'completed',total:24,done:24,failed:0,active:0,queued:0,time:'10:18',model:'Qwen / 示例模型',scoring:true},
    {id:'demo-run-03',name:'PubMedQA · 对话轨迹采集',dataset:'pubmedqa',purpose:'trajectory_collection',agent:'PlainAgent',backend:'Docker',state:'dispatched',total:16,done:9,failed:0,active:4,queued:3,time:'10:25',model:'Qwen / 示例模型',scoring:false},
    {id:'demo-run-04',name:'SWE-smith · 训练采样批次',dataset:'swe_smith',purpose:'training',agent:'OpenHands',backend:'Docker',state:'queued',total:16,done:0,failed:0,active:0,queued:16,time:'10:40',model:'Trainer 提供的端点',scoring:true},
    {id:'demo-run-05',name:'SciTab · 表格问答评测',dataset:'scitab',purpose:'evaluation',agent:'PlainAgent',backend:'Process',state:'failed',total:8,done:6,failed:2,active:0,queued:0,time:'09:56',model:'Qwen / 示例模型',scoring:true},
    {id:'demo-run-06',name:'SWE Pro · 工具轨迹采集',dataset:'swe_pro',purpose:'trajectory_collection',agent:'OpenHands',backend:'Docker',state:'cancelled',total:12,done:5,failed:0,active:0,queued:0,cancelled:7,time:'09:42',model:'Qwen / 示例模型',scoring:false}
  ],
  workers: [
    {id:'worker-01',host:'node-a',backend:'Docker · Process',slots:16,busy:8,reserved:1,seen:'10:42:00',state:'available',cpu:16,memory:32,disk:200,prepared:6},
    {id:'worker-02',host:'node-b',backend:'Docker · Podman',slots:16,busy:4,reserved:0,seen:'10:41:59',state:'available',cpu:16,memory:32,disk:200,prepared:4},
    {id:'worker-03',host:'node-c',backend:'Process',slots:8,busy:0,reserved:0,seen:'10:42:00',state:'available',cpu:8,memory:16,disk:100,prepared:2},
    {id:'worker-04',host:'node-d',backend:'Docker',slots:8,busy:0,reserved:0,seen:'10:41:58',state:'draining',cpu:8,memory:16,disk:100,prepared:3}
  ],
  extraPackages: [
    {id:'plain',name:'PlainAgent',kind:'agent',desc:'通用模型生成循环，支持多轮与工具调用。'},
    {id:'openhands',name:'OpenHands',kind:'agent',desc:'接入官方智能体与工具，通过 MCP 使用 UEnv 工具。'},
    {id:'workspace',name:'Workspace Tools',kind:'tool',desc:'通用工作空间工具，独立于数据集发布。'},
    {id:'arithmetic',name:'Arithmetic Tools',kind:'tool',desc:'演示 Python 工具定义与显式 Observation 返回。'}
  ]
};

// Contract fixtures provide field names; these remain non-executable preview defaults.
window.UENV_TEMPLATES = {
  "dscodebench": {
    "run_id": "demo-dscodebench",
    "purpose": "evaluation",
    "dataset_package": {
      "id": "datasets/dscodebench",
      "version": "1.0.0"
    },
    "scoring": {
      "enabled": true,
      "config": {
        "schema_ref": "uenv://schemas/vnext/EmptyConfig",
        "data": {}
      }
    },
    "agent": {
      "implementation": {
        "id": "agents/plain",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/PlainAgentConfig",
        "data": {
          "history_policy": "full",
          "system_prompt": ""
        }
      }
    },
    "tools": [],
    "backend": {
      "implementation": {
        "id": "backends/docker",
        "version": "1.0.0"
      },
      "resources": {
        "cpu_cores": 1,
        "memory_bytes": 1073741824,
        "process_limit": 64,
        "disk_bytes": 1073741824
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/ContainerBackendConfig",
        "data": {}
      }
    },
    "model": {
      "endpoint": "http://localhost:9000/v1",
      "model_id": "example",
      "source": "simulated",
      "credential_ref": "",
      "generation": {
        "temperature": 0,
        "top_p": 1,
        "max_output_tokens": 1024,
        "stop": []
      },
      "max_transport_retries": 0
    },
    "limits": {
      "total_timeout_ms": 300000,
      "finalize_reserve_ms": 120000,
      "max_generations": 1,
      "max_tool_calls": 60,
      "max_total_output_tokens": 32768
    },
    "runtime": {
      "image": "example.invalid/runtime@sha256:0000000000000000000000000000000000000000000000000000000000000000"
    },
    "retry": {
      "max_attempts": 1,
      "initial_backoff_ms": 500,
      "max_backoff_ms": 5000
    },
    "trajectory_retention_days": 7,
    "schema_version": "vnext.3",
    "environment": {
      "schema_ref": "uenv://schemas/vnext/EmptyConfig",
      "data": {}
    }
  },
  "gsm8k": {
    "run_id": "demo-gsm8k",
    "purpose": "evaluation",
    "dataset_package": {
      "id": "datasets/gsm8k",
      "version": "1.0.0"
    },
    "scoring": {
      "enabled": true,
      "config": {
        "schema_ref": "uenv://schemas/vnext/EmptyConfig",
        "data": {}
      }
    },
    "agent": {
      "implementation": {
        "id": "agents/plain",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/PlainAgentConfig",
        "data": {
          "history_policy": "full",
          "system_prompt": ""
        }
      }
    },
    "tools": [],
    "backend": {
      "implementation": {
        "id": "backends/process",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/ProcessBackendConfig",
        "data": {
          "runtime_profile": "example-only"
        }
      },
      "resources": {
        "cpu_cores": 1,
        "memory_bytes": 1073741824,
        "process_limit": 64,
        "disk_bytes": 1073741824
      }
    },
    "model": {
      "endpoint": "http://localhost:9000/v1",
      "model_id": "example",
      "source": "simulated",
      "credential_ref": "",
      "generation": {
        "temperature": 0,
        "top_p": 1,
        "max_output_tokens": 1024,
        "stop": []
      },
      "max_transport_retries": 0
    },
    "limits": {
      "total_timeout_ms": 300000,
      "finalize_reserve_ms": 120000,
      "max_generations": 1,
      "max_tool_calls": 0,
      "max_total_output_tokens": 32768
    },
    "retry": {
      "max_attempts": 1,
      "initial_backoff_ms": 500,
      "max_backoff_ms": 5000
    },
    "trajectory_retention_days": 7,
    "schema_version": "vnext.3",
    "environment": {
      "schema_ref": "uenv://schemas/vnext/EmptyConfig",
      "data": {}
    }
  },
  "gsm8k_collection": {
    "run_id": "demo-gsm8k_collection",
    "purpose": "trajectory_collection",
    "dataset_package": {
      "id": "datasets/gsm8k",
      "version": "1.0.0"
    },
    "scoring": {
      "enabled": false
    },
    "agent": {
      "implementation": {
        "id": "agents/plain",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/PlainAgentConfig",
        "data": {
          "history_policy": "full",
          "system_prompt": ""
        }
      }
    },
    "tools": [],
    "backend": {
      "implementation": {
        "id": "backends/process",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/ProcessBackendConfig",
        "data": {
          "runtime_profile": "example-only"
        }
      },
      "resources": {
        "cpu_cores": 1,
        "memory_bytes": 1073741824,
        "process_limit": 64,
        "disk_bytes": 1073741824
      }
    },
    "model": {
      "endpoint": "http://localhost:9000/v1",
      "model_id": "example",
      "source": "simulated",
      "credential_ref": "",
      "generation": {
        "temperature": 0,
        "top_p": 1,
        "max_output_tokens": 1024,
        "stop": []
      },
      "max_transport_retries": 0
    },
    "limits": {
      "total_timeout_ms": 300000,
      "finalize_reserve_ms": 120000,
      "max_generations": 1,
      "max_tool_calls": 0,
      "max_total_output_tokens": 32768
    },
    "retry": {
      "max_attempts": 1,
      "initial_backoff_ms": 500,
      "max_backoff_ms": 5000
    },
    "trajectory_retention_days": 7,
    "schema_version": "vnext.3",
    "environment": {
      "schema_ref": "uenv://schemas/vnext/EmptyConfig",
      "data": {}
    }
  },
  "gsm8k_collection_scored": {
    "run_id": "demo-gsm8k_collection_scored",
    "purpose": "trajectory_collection",
    "dataset_package": {
      "id": "datasets/gsm8k",
      "version": "1.0.0"
    },
    "scoring": {
      "enabled": true,
      "config": {
        "schema_ref": "uenv://schemas/vnext/EmptyConfig",
        "data": {}
      }
    },
    "agent": {
      "implementation": {
        "id": "agents/plain",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/PlainAgentConfig",
        "data": {
          "history_policy": "full",
          "system_prompt": ""
        }
      }
    },
    "tools": [],
    "backend": {
      "implementation": {
        "id": "backends/process",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/ProcessBackendConfig",
        "data": {
          "runtime_profile": "example-only"
        }
      },
      "resources": {
        "cpu_cores": 1,
        "memory_bytes": 1073741824,
        "process_limit": 64,
        "disk_bytes": 1073741824
      }
    },
    "model": {
      "endpoint": "http://localhost:9000/v1",
      "model_id": "example",
      "source": "simulated",
      "credential_ref": "",
      "generation": {
        "temperature": 0,
        "top_p": 1,
        "max_output_tokens": 1024,
        "stop": []
      },
      "max_transport_retries": 0
    },
    "limits": {
      "total_timeout_ms": 300000,
      "finalize_reserve_ms": 120000,
      "max_generations": 1,
      "max_tool_calls": 0,
      "max_total_output_tokens": 32768
    },
    "retry": {
      "max_attempts": 1,
      "initial_backoff_ms": 500,
      "max_backoff_ms": 5000
    },
    "trajectory_retention_days": 7,
    "schema_version": "vnext.3",
    "environment": {
      "schema_ref": "uenv://schemas/vnext/EmptyConfig",
      "data": {}
    }
  },
  "olymmath": {
    "run_id": "demo-olymmath",
    "purpose": "evaluation",
    "dataset_package": {
      "id": "datasets/olymmath",
      "version": "1.0.0"
    },
    "scoring": {
      "enabled": true,
      "config": {
        "schema_ref": "uenv://schemas/vnext/EmptyConfig",
        "data": {}
      }
    },
    "agent": {
      "implementation": {
        "id": "agents/plain",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/PlainAgentConfig",
        "data": {
          "history_policy": "full",
          "system_prompt": ""
        }
      }
    },
    "tools": [],
    "backend": {
      "implementation": {
        "id": "backends/process",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/ProcessBackendConfig",
        "data": {
          "runtime_profile": "example-only"
        }
      },
      "resources": {
        "cpu_cores": 1,
        "memory_bytes": 1073741824,
        "process_limit": 64,
        "disk_bytes": 1073741824
      }
    },
    "model": {
      "endpoint": "http://localhost:9000/v1",
      "model_id": "example",
      "source": "simulated",
      "credential_ref": "",
      "generation": {
        "temperature": 0,
        "top_p": 1,
        "max_output_tokens": 1024,
        "stop": []
      },
      "max_transport_retries": 0
    },
    "limits": {
      "total_timeout_ms": 300000,
      "finalize_reserve_ms": 120000,
      "max_generations": 1,
      "max_tool_calls": 0,
      "max_total_output_tokens": 32768
    },
    "retry": {
      "max_attempts": 1,
      "initial_backoff_ms": 500,
      "max_backoff_ms": 5000
    },
    "trajectory_retention_days": 7,
    "schema_version": "vnext.3",
    "environment": {
      "schema_ref": "uenv://schemas/vnext/EmptyConfig",
      "data": {}
    }
  },
  "pubmedqa": {
    "run_id": "demo-pubmedqa",
    "purpose": "evaluation",
    "dataset_package": {
      "id": "datasets/pubmedqa",
      "version": "1.0.0"
    },
    "scoring": {
      "enabled": true,
      "config": {
        "schema_ref": "uenv://schemas/vnext/EmptyConfig",
        "data": {}
      }
    },
    "agent": {
      "implementation": {
        "id": "agents/plain",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/PlainAgentConfig",
        "data": {
          "history_policy": "full",
          "system_prompt": ""
        }
      }
    },
    "tools": [],
    "backend": {
      "implementation": {
        "id": "backends/process",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/ProcessBackendConfig",
        "data": {
          "runtime_profile": "example-only"
        }
      },
      "resources": {
        "cpu_cores": 1,
        "memory_bytes": 1073741824,
        "process_limit": 64,
        "disk_bytes": 1073741824
      }
    },
    "model": {
      "endpoint": "http://localhost:9000/v1",
      "model_id": "example",
      "source": "simulated",
      "credential_ref": "",
      "generation": {
        "temperature": 0,
        "top_p": 1,
        "max_output_tokens": 1024,
        "stop": []
      },
      "max_transport_retries": 0
    },
    "limits": {
      "total_timeout_ms": 300000,
      "finalize_reserve_ms": 120000,
      "max_generations": 1,
      "max_tool_calls": 0,
      "max_total_output_tokens": 32768
    },
    "retry": {
      "max_attempts": 1,
      "initial_backoff_ms": 500,
      "max_backoff_ms": 5000
    },
    "trajectory_retention_days": 7,
    "schema_version": "vnext.3",
    "environment": {
      "schema_ref": "uenv://schemas/vnext/EmptyConfig",
      "data": {}
    }
  },
  "scitab": {
    "run_id": "demo-scitab",
    "purpose": "evaluation",
    "dataset_package": {
      "id": "datasets/scitab",
      "version": "1.0.0"
    },
    "scoring": {
      "enabled": true,
      "config": {
        "schema_ref": "uenv://schemas/vnext/EmptyConfig",
        "data": {}
      }
    },
    "agent": {
      "implementation": {
        "id": "agents/plain",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/PlainAgentConfig",
        "data": {
          "history_policy": "full",
          "system_prompt": ""
        }
      }
    },
    "tools": [],
    "backend": {
      "implementation": {
        "id": "backends/process",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/ProcessBackendConfig",
        "data": {
          "runtime_profile": "example-only"
        }
      },
      "resources": {
        "cpu_cores": 1,
        "memory_bytes": 1073741824,
        "process_limit": 64,
        "disk_bytes": 1073741824
      }
    },
    "model": {
      "endpoint": "http://localhost:9000/v1",
      "model_id": "example",
      "source": "simulated",
      "credential_ref": "",
      "generation": {
        "temperature": 0,
        "top_p": 1,
        "max_output_tokens": 1024,
        "stop": []
      },
      "max_transport_retries": 0
    },
    "limits": {
      "total_timeout_ms": 300000,
      "finalize_reserve_ms": 120000,
      "max_generations": 1,
      "max_tool_calls": 0,
      "max_total_output_tokens": 32768
    },
    "retry": {
      "max_attempts": 1,
      "initial_backoff_ms": 500,
      "max_backoff_ms": 5000
    },
    "trajectory_retention_days": 7,
    "schema_version": "vnext.3",
    "environment": {
      "schema_ref": "uenv://schemas/vnext/EmptyConfig",
      "data": {}
    }
  },
  "swe_lite": {
    "run_id": "demo-swe_lite",
    "purpose": "evaluation",
    "dataset_package": {
      "id": "datasets/swe-lite",
      "version": "1.0.0"
    },
    "scoring": {
      "enabled": true,
      "config": {
        "schema_ref": "uenv://schemas/vnext/EmptyConfig",
        "data": {}
      }
    },
    "agent": {
      "implementation": {
        "id": "agents/openhands",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://packages/agents/openhands/1.0.0/OpenHandsAgentConfig",
        "data": {
          "system_prompt": ""
        }
      }
    },
    "tools": [
      {
        "name": "terminal",
        "implementation": {
          "id": "agents/openhands/tools/terminal",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/ToolConfig",
          "data": {
            "timeout_ms": 30000,
            "max_preview_bytes": 8192
          }
        }
      },
      {
        "name": "file_editor",
        "implementation": {
          "id": "agents/openhands/tools/file-editor",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/ToolConfig",
          "data": {
            "timeout_ms": 30000,
            "max_preview_bytes": 8192
          }
        }
      },
      {
        "name": "task_tracker",
        "implementation": {
          "id": "agents/openhands/tools/task-tracker",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/EmptyConfig",
          "data": {}
        }
      },
      {
        "name": "finish",
        "implementation": {
          "id": "agents/openhands/tools/finish",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/EmptyConfig",
          "data": {}
        }
      }
    ],
    "backend": {
      "implementation": {
        "id": "backends/docker",
        "version": "1.0.0"
      },
      "resources": {
        "cpu_cores": 1,
        "memory_bytes": 1073741824,
        "process_limit": 64,
        "disk_bytes": 1073741824
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/ContainerBackendConfig",
        "data": {}
      }
    },
    "model": {
      "endpoint": "http://localhost:9000/v1",
      "model_id": "example",
      "source": "simulated",
      "credential_ref": "",
      "generation": {
        "temperature": 0,
        "top_p": 1,
        "max_output_tokens": 1024,
        "stop": []
      },
      "max_transport_retries": 0
    },
    "limits": {
      "total_timeout_ms": 300000,
      "finalize_reserve_ms": 120000,
      "max_generations": 30,
      "max_tool_calls": 60,
      "max_total_output_tokens": 32768
    },
    "runtime": {
      "image": "example.invalid/runtime@sha256:0000000000000000000000000000000000000000000000000000000000000000"
    },
    "retry": {
      "max_attempts": 1,
      "initial_backoff_ms": 500,
      "max_backoff_ms": 5000
    },
    "trajectory_retention_days": 7,
    "schema_version": "vnext.3",
    "environment": {
      "schema_ref": "uenv://schemas/vnext/EmptyConfig",
      "data": {}
    }
  },
  "swe_pro": {
    "run_id": "demo-swe_pro",
    "purpose": "evaluation",
    "dataset_package": {
      "id": "datasets/swe-pro",
      "version": "1.0.0"
    },
    "scoring": {
      "enabled": true,
      "config": {
        "schema_ref": "uenv://schemas/vnext/EmptyConfig",
        "data": {}
      }
    },
    "agent": {
      "implementation": {
        "id": "agents/openhands",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://packages/agents/openhands/1.0.0/OpenHandsAgentConfig",
        "data": {
          "system_prompt": ""
        }
      }
    },
    "tools": [
      {
        "name": "terminal",
        "implementation": {
          "id": "agents/openhands/tools/terminal",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/ToolConfig",
          "data": {
            "timeout_ms": 30000,
            "max_preview_bytes": 8192
          }
        }
      },
      {
        "name": "file_editor",
        "implementation": {
          "id": "agents/openhands/tools/file-editor",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/ToolConfig",
          "data": {
            "timeout_ms": 30000,
            "max_preview_bytes": 8192
          }
        }
      },
      {
        "name": "task_tracker",
        "implementation": {
          "id": "agents/openhands/tools/task-tracker",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/EmptyConfig",
          "data": {}
        }
      },
      {
        "name": "finish",
        "implementation": {
          "id": "agents/openhands/tools/finish",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/EmptyConfig",
          "data": {}
        }
      }
    ],
    "backend": {
      "implementation": {
        "id": "backends/docker",
        "version": "1.0.0"
      },
      "resources": {
        "cpu_cores": 1,
        "memory_bytes": 1073741824,
        "process_limit": 64,
        "disk_bytes": 1073741824
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/ContainerBackendConfig",
        "data": {}
      }
    },
    "model": {
      "endpoint": "http://localhost:9000/v1",
      "model_id": "example",
      "source": "simulated",
      "credential_ref": "",
      "generation": {
        "temperature": 0,
        "top_p": 1,
        "max_output_tokens": 1024,
        "stop": []
      },
      "max_transport_retries": 0
    },
    "limits": {
      "total_timeout_ms": 300000,
      "finalize_reserve_ms": 120000,
      "max_generations": 30,
      "max_tool_calls": 60,
      "max_total_output_tokens": 32768
    },
    "runtime": {
      "image": "example.invalid/runtime@sha256:0000000000000000000000000000000000000000000000000000000000000000"
    },
    "retry": {
      "max_attempts": 1,
      "initial_backoff_ms": 500,
      "max_backoff_ms": 5000
    },
    "trajectory_retention_days": 7,
    "schema_version": "vnext.3",
    "environment": {
      "schema_ref": "uenv://schemas/vnext/EmptyConfig",
      "data": {}
    }
  },
  "swe_smith": {
    "run_id": "demo-swe_smith",
    "purpose": "evaluation",
    "dataset_package": {
      "id": "datasets/swe-smith",
      "version": "1.0.0"
    },
    "scoring": {
      "enabled": true,
      "config": {
        "schema_ref": "uenv://schemas/vnext/EmptyConfig",
        "data": {}
      }
    },
    "agent": {
      "implementation": {
        "id": "agents/openhands",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://packages/agents/openhands/1.0.0/OpenHandsAgentConfig",
        "data": {
          "system_prompt": ""
        }
      }
    },
    "tools": [
      {
        "name": "terminal",
        "implementation": {
          "id": "agents/openhands/tools/terminal",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/ToolConfig",
          "data": {
            "timeout_ms": 30000,
            "max_preview_bytes": 8192
          }
        }
      },
      {
        "name": "file_editor",
        "implementation": {
          "id": "agents/openhands/tools/file-editor",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/ToolConfig",
          "data": {
            "timeout_ms": 30000,
            "max_preview_bytes": 8192
          }
        }
      },
      {
        "name": "task_tracker",
        "implementation": {
          "id": "agents/openhands/tools/task-tracker",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/EmptyConfig",
          "data": {}
        }
      },
      {
        "name": "finish",
        "implementation": {
          "id": "agents/openhands/tools/finish",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/EmptyConfig",
          "data": {}
        }
      }
    ],
    "backend": {
      "implementation": {
        "id": "backends/docker",
        "version": "1.0.0"
      },
      "resources": {
        "cpu_cores": 1,
        "memory_bytes": 1073741824,
        "process_limit": 64,
        "disk_bytes": 1073741824
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/ContainerBackendConfig",
        "data": {}
      }
    },
    "model": {
      "endpoint": "http://localhost:9000/v1",
      "model_id": "example",
      "source": "simulated",
      "credential_ref": "",
      "generation": {
        "temperature": 0,
        "top_p": 1,
        "max_output_tokens": 1024,
        "stop": []
      },
      "max_transport_retries": 0
    },
    "limits": {
      "total_timeout_ms": 300000,
      "finalize_reserve_ms": 120000,
      "max_generations": 30,
      "max_tool_calls": 60,
      "max_total_output_tokens": 32768
    },
    "runtime": {
      "image": "example.invalid/runtime@sha256:0000000000000000000000000000000000000000000000000000000000000000"
    },
    "retry": {
      "max_attempts": 1,
      "initial_backoff_ms": 500,
      "max_backoff_ms": 5000
    },
    "trajectory_retention_days": 7,
    "schema_version": "vnext.3",
    "environment": {
      "schema_ref": "uenv://schemas/vnext/EmptyConfig",
      "data": {}
    }
  },
  "swe_verified": {
    "run_id": "demo-swe_verified",
    "purpose": "evaluation",
    "dataset_package": {
      "id": "datasets/swe-verified",
      "version": "1.0.0"
    },
    "scoring": {
      "enabled": true,
      "config": {
        "schema_ref": "uenv://schemas/vnext/EmptyConfig",
        "data": {}
      }
    },
    "agent": {
      "implementation": {
        "id": "agents/openhands",
        "version": "1.0.0"
      },
      "config": {
        "schema_ref": "uenv://packages/agents/openhands/1.0.0/OpenHandsAgentConfig",
        "data": {
          "system_prompt": ""
        }
      }
    },
    "tools": [
      {
        "name": "terminal",
        "implementation": {
          "id": "agents/openhands/tools/terminal",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/ToolConfig",
          "data": {
            "timeout_ms": 30000,
            "max_preview_bytes": 8192
          }
        }
      },
      {
        "name": "file_editor",
        "implementation": {
          "id": "agents/openhands/tools/file-editor",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/ToolConfig",
          "data": {
            "timeout_ms": 30000,
            "max_preview_bytes": 8192
          }
        }
      },
      {
        "name": "task_tracker",
        "implementation": {
          "id": "agents/openhands/tools/task-tracker",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/EmptyConfig",
          "data": {}
        }
      },
      {
        "name": "finish",
        "implementation": {
          "id": "agents/openhands/tools/finish",
          "version": "1.0.0"
        },
        "config": {
          "schema_ref": "uenv://schemas/vnext/EmptyConfig",
          "data": {}
        }
      }
    ],
    "backend": {
      "implementation": {
        "id": "backends/docker",
        "version": "1.0.0"
      },
      "resources": {
        "cpu_cores": 1,
        "memory_bytes": 1073741824,
        "process_limit": 64,
        "disk_bytes": 1073741824
      },
      "config": {
        "schema_ref": "uenv://schemas/vnext/ContainerBackendConfig",
        "data": {}
      }
    },
    "model": {
      "endpoint": "http://localhost:9000/v1",
      "model_id": "example",
      "source": "simulated",
      "credential_ref": "",
      "generation": {
        "temperature": 0,
        "top_p": 1,
        "max_output_tokens": 1024,
        "stop": []
      },
      "max_transport_retries": 0
    },
    "limits": {
      "total_timeout_ms": 300000,
      "finalize_reserve_ms": 120000,
      "max_generations": 30,
      "max_tool_calls": 60,
      "max_total_output_tokens": 32768
    },
    "runtime": {
      "image": "example.invalid/runtime@sha256:0000000000000000000000000000000000000000000000000000000000000000"
    },
    "retry": {
      "max_attempts": 1,
      "initial_backoff_ms": 500,
      "max_backoff_ms": 5000
    },
    "trajectory_retention_days": 7,
    "schema_version": "vnext.3",
    "environment": {
      "schema_ref": "uenv://schemas/vnext/EmptyConfig",
      "data": {}
    }
  }
};
