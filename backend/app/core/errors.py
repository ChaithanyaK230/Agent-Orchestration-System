"""Errors with a stable code, so callers never have to match on message text."""


class AppError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


class LLMTransientError(AppError):
    """May work if tried again, such as a timeout."""


class LLMFatalError(AppError):
    """Trying again cannot help, such as a login problem or a used-up limit."""


class OutputInvalidError(AppError):
    """The model answered, but not in the required shape."""


class StepError(AppError):
    """One attempt at a step failed."""


class ToolError(AppError):
    """A tool call was refused or failed."""


class LeaseLost(Exception):
    """This worker no longer owns the job, so it must stop and change nothing.

    Not an AppError on purpose: the graph records those as task failures.
    """
