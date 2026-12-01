"""AIOS 调度实验包。

包含：
- ``mock_llm``        可控的模拟大模型后端
- ``workload``        确定性负载生成
- ``metrics``         指标采集与汇总
- ``harness``         把负载喂给真实调度器的脚手架
- ``run_experiments`` 一键跑对比实验
"""

__all__ = ["mock_llm", "workload", "metrics", "harness", "run_experiments"]
