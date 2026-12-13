# encoding: utf8
"""模型语言与请求语言不一致时使用的共享异常。

放在独立模块里，避免 ``syntax_backend`` 包初始化时导入 Stanza / spaCy。
"""

from __future__ import annotations


class ModelLanguageMismatch(RuntimeError):
    """模型包声明的语言与调用方请求的语言不一致，或无法确认模型语言。

    继承 ``RuntimeError``，与现有下载/加载错误保持同一处理层级。
    """
