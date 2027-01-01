class RunnerError(Exception):
    """A problem that the user can act on. The text goes to stderr."""


class Busy(RunnerError):
    """Another process works on the run."""
