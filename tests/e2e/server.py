import sys
import threading

import uvicorn

from app.database import engine
from app.main import app


def main() -> None:
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=int(sys.argv[1]),
            log_level="warning",
        )
    )

    def wait_for_shutdown() -> None:
        sys.stdin.readline()
        server.should_exit = True

    threading.Thread(target=wait_for_shutdown, daemon=True).start()
    try:
        server.run()
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()