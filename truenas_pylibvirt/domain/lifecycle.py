from __future__ import annotations

import time
from typing import Any, Callable

from ..libvirtd.connection import Connection, DomainState


def wait_for_shutdown(
    connection: Connection,
    libvirt_domain: Any,
    shutdown_timeout: int,
    request: Callable[[], Any] | None = None,
) -> None:
    while shutdown_timeout > 0 and connection.domain_state(libvirt_domain) == DomainState.RUNNING:
        if request is not None:
            try:
                request()
            except Exception:
                pass

        shutdown_timeout -= 1
        time.sleep(1)
