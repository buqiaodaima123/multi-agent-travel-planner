"""应用级异常，统一转换为明确的 HTTP 错误。"""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    code = "app_error"
    status_code = 500

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if status_code:
            self.status_code = status_code
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
            }
        }


class NotFoundError(AppError):
    code = "not_found"
    status_code = 404


class ConflictError(AppError):
    code = "conflict"
    status_code = 409


class ConfigurationError(AppError):
    code = "configuration_required"
    status_code = 409


class InputError(AppError):
    code = "invalid_input"
    status_code = 422


class ModelOutputError(AppError):
    code = "model_output_invalid"
    status_code = 502


class ToolError(Exception):
    """工具失败。错误必须原样记录，不能被上层改写为成功。"""

    def __init__(self, code: str, message: str, *, details: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
