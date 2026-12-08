"""JSON access log to stdout (spec section 10). Idempotent: safe to call from every create_app."""

import logging
import sys

ACCESS_LOGGER = "carvet.access"


class _StderrHandler(logging.StreamHandler):
    """Resolves sys.stderr at emit time, like _StdoutHandler."""

    def __init__(self) -> None:
        super().__init__(sys.stderr)

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, value) -> None:
        pass


class _StdoutHandler(logging.StreamHandler):
    """Resolves sys.stdout at emit time, so redirected stdout (tests, wrappers) is honoured."""

    def __init__(self) -> None:
        super().__init__(sys.stdout)

    @property
    def stream(self):
        return sys.stdout

    @stream.setter
    def stream(self, value) -> None:
        pass


def configure_logging(level: str) -> None:
    root = logging.getLogger("carvet")
    root.setLevel(level.upper())
    if not any(isinstance(h, _StderrHandler) for h in root.handlers):
        handler = _StderrHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
    access = logging.getLogger(ACCESS_LOGGER)
    access.setLevel(level.upper())
    access.propagate = False
    if not any(isinstance(h, _StdoutHandler) for h in access.handlers):
        handler = _StdoutHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        access.addHandler(handler)
    # Disable uvicorn's duplicate access logger; keep uvicorn.error active at INFO or lower.
    uvicorn_access = logging.getLogger("uvicorn.access")
    uvicorn_access.disabled = True
    uvicorn_access.propagate = False
    uvicorn_error = logging.getLogger("uvicorn.error")
    uvicorn_error.disabled = False
    if uvicorn_error.level == logging.NOTSET:
        uvicorn_error.setLevel(logging.INFO)
