"""Read the API key from its file. No other module opens the file."""

import os
import stat
from pathlib import Path

from .errors import RunnerError

# A plan login token (oat), a refresh token (ort) or an admin key must never pay for a batch.
WRONG_KINDS = ("sk-ant-oat", "sk-ant-ort", "sk-ant-admin")


def scrub_environment(env=os.environ):
    """Remove each ANTHROPIC_* variable, so that no other login or address is used."""
    for name in [n for n in env if n.upper().startswith("ANTHROPIC_")]:
        del env[name]


def read_key(path: Path) -> str:
    """Return the key, or refuse. An error message never holds file content."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        raise RunnerError(f"key file {path} does not exist") from None
    except OSError as e:
        raise RunnerError(
            f"key file {path} is a symlink or cannot be opened: {e.strerror}"
        ) from None
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RunnerError(f"key file {path} is not a regular file")
        if info.st_uid != os.geteuid():
            raise RunnerError(f"key file {path} has a different owner")
        mode = stat.S_IMODE(info.st_mode)
        if mode != 0o600:
            raise RunnerError(f"key file {path} has mode {mode:o}. The mode must be 600")
        raw = f.read(4096)
    try:
        key = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        key = ""
    if not key.startswith("sk-ant-") or len(key.split()) != 1:
        raise RunnerError(f"key file {path} does not hold one Claude API key")
    if key.startswith(WRONG_KINDS):
        raise RunnerError(f"key file {path} holds a login token or an admin key, not an API key")
    return key
