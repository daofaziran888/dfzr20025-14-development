"""回执异议更正流程的特性入口（与 ``dispatch_feature`` 同级的命名约定）。

实现位于 :mod:`app.receipt_objection`，本模块把公开领域 API 与路由原样转出，
方便测试与外部集成按 ``app.objection_feature`` 导入。
"""
from __future__ import annotations

from app.receipt_objection import *  # noqa: F401,F403
from app.receipt_objection import __all__ as _CORE_ALL

__all__ = list(_CORE_ALL)
