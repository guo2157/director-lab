"""更新模块错误类型。

服务层不直接依赖 FastAPI，抛出 UpdateError 由 API 层转换成统一错误响应。
"""
from __future__ import annotations


class UpdateError(Exception):
    """在线更新的业务错误（带稳定错误码与建议 HTTP 状态码）。"""

    def __init__(self, code: str, message: str, http_status: int = 400, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.extra = extra

    def to_dict(self) -> dict:
        data = {"code": self.code, "message": self.message}
        data.update(self.extra)
        return data
