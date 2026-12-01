import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session")
def base_url():
    port = _free_port()
    url = f"http://127.0.0.1:{port}"

    with tempfile.TemporaryDirectory(prefix="setu-e2e-") as temp_dir:
        database_path = (Path(temp_dir) / "e2e.sqlite").as_posix()
        env = os.environ.copy()
        env["DATABASE_URL"] = f"sqlite:///{database_path}"
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tests.e2e.server",
                str(port),
            ],
            cwd=PROJECT_ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("Local Uvicorn process exited before becoming ready")
            try:
                with urllib.request.urlopen(f"{url}/health", timeout=1) as response:
                    if response.status == 200:
                        break
            except (OSError, urllib.error.URLError):
                time.sleep(0.2)
        else:
            process.terminate()
            raise RuntimeError("Local Uvicorn process did not become ready in 30 seconds")

        try:
            yield url
        finally:
            try:
                if process.stdin is not None and process.poll() is None:
                    process.stdin.write(b"stop\n")
                    process.stdin.flush()
                process.wait(timeout=10)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)