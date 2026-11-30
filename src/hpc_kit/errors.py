"""Exit codes shared by every subcommand."""
OK = 0
ERROR = 1
USAGE = 2
NOT_AUTHENTICATED = 3
MFA_TIMEOUT = 4
REFUSED = 5


class HpcError(Exception):
    """A failure with its documented exit code; the message goes to stderr."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
