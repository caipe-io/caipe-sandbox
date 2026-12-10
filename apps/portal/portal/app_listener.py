"""Run both portal sockets with one Uvicorn lifespan."""

from contextlib import ExitStack
from socket import create_server

import uvicorn


APP_PORT = 8001


def application():
    from .app import create_app

    return create_app(app_port=APP_PORT)


def main():
    config = uvicorn.Config(
        application,
        factory=True,
        access_log=False,
        log_config="/etc/portal/logging.json",
    )
    with ExitStack() as stack:
        sockets = [
            stack.enter_context(create_server(("0.0.0.0", port)))
            for port in (8000, APP_PORT)
        ]
        uvicorn.Server(config).run(sockets=sockets)


if __name__ == "__main__":
    main()
