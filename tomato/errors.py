import logging

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException

log = logging.getLogger(__name__)


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


class Problem(Exception):
    def __init__(self, status, code, message):
        self.status = status
        self.code = code
        self.message = message
        super().__init__(message)


def response(status, code, message):
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 and code == "invalid_token" else {}
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status_code=status, headers=headers
    )


def install_errors(app):
    @app.exception_handler(Problem)
    async def problem_handler(request: Request, exc: Problem):
        return response(exc.status, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        first = exc.errors()[0]
        path = ".".join(map(str, first["loc"]))
        return response(422, "validation_error", f"{path} {first['msg']}")

    @app.exception_handler(HTTPException)
    async def http_handler(request: Request, exc: HTTPException):
        return response(exc.status_code, "http_error", str(exc.detail))

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        log.exception("Unhandled server error")
        return response(500, "internal_error", "Unexpected server error")
