"""跨阶段共享工具包。

提示语的读取与渲染见 :mod:`utils.prompt_reading`；其余子包按职责划分：

- ``utils.agent``     agent 工厂、批处理、重试、缓存、温度策略
- ``utils.download``  模型 / 词网下载脚本；统一用模块入口
  （如 ``python -m utils.download.download_wn_models``），也兼容直接运行
  ``python utils/download/download_wn_models.py``
- ``utils.pipeline``  流水线路径与批处理工具
- ``utils.settings``  全局配置
- ``utils.corpus``    语料元数据、语言标签、筛选与空间记录
"""
