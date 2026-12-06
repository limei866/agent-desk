"""Start the native React desktop app, or use Edge app mode."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from tkinter import messagebox


def edge_path():
    for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        location = os.getenv(var)
        if location:
            binary = Path(location, "Microsoft", "Edge", "Application", "msedge.exe")
            if binary.is_file():
                return binary
    raise ValueError("没有找到 Microsoft Edge。请使用原版桌面入口。")


def run(data_dir):
    root = Path(__file__).resolve().parent
    python = Path(sys.executable).with_name("python.exe")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    native = root / "web" / "AgentDesk.exe"
    if native.is_file():
        env = dict(os.environ, AGENT_DESK_INSTALL=str(root), AGENT_DESK_PYTHON=str(python))
        if data_dir:
            env["AGENT_DESK_DATA"] = str(data_dir)
        result = subprocess.run([native], env=env, creationflags=flags,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if result.returncode:
            detail = result.stderr.decode("utf-8", errors="replace").strip()[-4000:]
            raise ValueError(detail or "Agent Desk 桌面窗口启动失败。")
        return
    edge = edge_path()
    command = [python, "-B", root / "web_backend.py", "--parent-pipe"]
    if data_dir:
        command += ["--data-dir", data_dir]
    with tempfile.TemporaryDirectory(prefix="agentdesk-react-", ignore_cleanup_errors=True) as profile:
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, creationflags=flags) as service:
            try:
                address = service.stdout.readline().decode("utf-8").strip()
                if not address.startswith("http://127.0.0.1:") or "/#" not in address:
                    detail = service.stderr.read(4000).decode("utf-8", errors="replace").strip()
                    raise ValueError(detail or "Agent Desk 本机服务启动失败。")
                subprocess.run([edge, f"--app={address}", f"--user-data-dir={profile}", "--no-first-run",
                                "--disable-background-mode"], check=True)
            finally:
                service.stdin.close()
                try:
                    service.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    service.kill()
                    service.wait()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=os.getenv("AGENT_DESK_DATA"))
    try:
        run(parser.parse_args().data_dir)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        messagebox.showerror("Agent Desk React", str(exc))


if __name__ == "__main__":
    main()
