class DownloadError(Exception):
    def __init__(self, message: str, code: str = "media_invalid", retry_at: int | None = None):
        super().__init__(message)
        self.code = code
        self.retry_at = retry_at

    def result(self) -> dict:
        result = {"status": "failed", "error_code": self.code, "error": str(self)}
        if self.retry_at is not None:
            result["retry_at"] = self.retry_at
        return result
