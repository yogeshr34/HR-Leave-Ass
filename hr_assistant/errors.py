"""Business-rule errors with stable codes, shared by the API, chat, and MCP layers."""


class LeaveError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status

    def to_dict(self) -> dict:
        return {"status": "ERROR", "error_code": self.code, "message": self.message}
