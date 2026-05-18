import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from dotenv import load_dotenv


def base_dir() -> Path:
    return Path(__file__).resolve().parent


def read_path_env(name: str, default_relative: str) -> Path:
    value = os.getenv(name, default_relative)
    return Path(value).resolve()


def pid_file_path() -> Path:
    runtime_dir = read_path_env("RUNTIME_DIR", str(base_dir() / "var" / "run"))
    runtime_dir.mkdir(parents=True, exist_ok=True)
    return runtime_dir / "service.pid"


def stdout_log_path() -> Path:
    log_dir = read_path_env("LOG_DIR", str(base_dir() / "var" / "log"))
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / "service.stdout.log"


def read_pid() -> int | None:
    pid_file = pid_file_path()
    if not pid_file.exists():
        return None

    content = pid_file.read_text(encoding="utf-8").strip()
    if not content:
        return None

    try:
        return int(content)
    except ValueError:
        return None


def is_process_alive(pid: int) -> bool:
    if pid <= 0:
        return False

    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        output = (result.stdout or "").strip()
        if not output or "No tasks are running" in output:
            return False
        return f'"{pid}"' in output or f",{pid}," in output

    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def cleanup_stale_pid_file() -> None:
    pid = read_pid()
    if pid is None:
        return
    if not is_process_alive(pid):
        pid_file_path().unlink(missing_ok=True)


def start_service() -> None:
    cleanup_stale_pid_file()

    current_pid = read_pid()
    if current_pid and is_process_alive(current_pid):
        print(f"Service already running with pid {current_pid}")
        return

    output_file = stdout_log_path()
    command = [sys.executable, str(base_dir() / "service.py")]

    with output_file.open("a", encoding="utf-8") as log_stream:
        process = subprocess.Popen(
            command,
            cwd=str(base_dir()),
            stdout=log_stream,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )

    for _ in range(10):
        pid = read_pid()
        if pid and is_process_alive(pid):
            print(f"Service started with pid {pid}")
            return
        if process.poll() is not None:
            print(f"Service exited during startup with code {process.returncode}")
            sys.exit(process.returncode or 1)
        time.sleep(0.5)

    print(f"Started service bootstrap process with pid {process.pid}")


def stop_service() -> None:
    pid = read_pid()
    if pid is None:
        print("Service is not running")
        return

    if not is_process_alive(pid):
        cleanup_stale_pid_file()
        print("Removed stale pid file")
        return

    os.kill(pid, signal.SIGTERM)

    for _ in range(20):
        if not is_process_alive(pid):
            cleanup_stale_pid_file()
            print(f"Stopped service pid {pid}")
            return
        time.sleep(0.5)

    print(f"Service pid {pid} did not stop after SIGTERM")
    sys.exit(1)


def service_status() -> None:
    cleanup_stale_pid_file()

    pid = read_pid()
    if pid is None:
        print("Service is not running")
        return

    if is_process_alive(pid):
        print(f"Service is running with pid {pid}")
        return

    print("Service is not running")


def ensure_running() -> None:
    cleanup_stale_pid_file()
    pid = read_pid()
    if pid and is_process_alive(pid):
        print(f"Service already running with pid {pid}")
        return
    start_service()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Control script for the Cloudinary Telegram bot service"
    )
    parser.add_argument(
        "command",
        choices=["start", "stop", "status", "ensure-running"],
        help="Action to execute",
    )
    return parser.parse_args()


def main() -> None:
    load_dotenv()
    args = parse_args()

    if args.command == "start":
        start_service()
    elif args.command == "stop":
        stop_service()
    elif args.command == "status":
        service_status()
    elif args.command == "ensure-running":
        ensure_running()


if __name__ == "__main__":
    main()
