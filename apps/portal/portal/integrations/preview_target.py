"""A provider-bound TCP socket to one application inside a running sandbox."""

import socket
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class PreviewTarget:
    identity: str
    open_socket: Callable[[int], socket.socket]
