from typing import Any


def apply_default_timeout(client: Any, connect: float, read: float) -> None:
    if not hasattr(client, "_session") or client._session is None:
        raise RuntimeError("cannot apply HTTP timeout")
    session = client._session
    if not hasattr(session, "request"):
        raise RuntimeError("cannot apply HTTP timeout")
    orig_request = session.request
    if getattr(orig_request, "_mm_timeout_applied", False):
        return

    def wrapped_request(method, url, **kwargs):
        kwargs.setdefault("timeout", (connect, read))
        return orig_request(method, url, **kwargs)

    wrapped_request._mm_timeout_applied = True
    session.request = wrapped_request
