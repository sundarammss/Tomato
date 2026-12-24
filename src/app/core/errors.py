class DomainError(Exception):
    """A business rule violation whose message is safe to return to the client."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
