# -*- coding: utf-8 -*-
"""编排层包（模块 6 离线导入链 + 模块 7 在线查询链）。

本包只做编排：按概要设计总纲 4.4 / 7.3，编排层依赖 `contracts/` 与 `infra/`，
不直接调用外部存储 SDK；组件之间不互相调用，由编排层串联。

当前已落地：
  - `import_pipeline.py`（模块 6 离线导入链）：三个投递入口（submit_parse_job /
    submit_index_job / submit_cleanup_job）、Worker 循环入口 run_worker_loop()、
    parse / index（发布、下架清理）任务执行与状态推进。
"""
