"""Execute only checks explicitly configured by the user for this project."""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path


def validate_rules(rules):
    if not isinstance(rules, list) or len(rules) > 8:
        raise ValueError("验收配置须为 JSON 数组，最多 8 条。")
    for entry in rules:
        if not isinstance(entry, dict):
            raise ValueError("每条验收规则须为 JSON 对象。")
        if set(entry) == {"file"}:
            value = entry["file"]
            if not isinstance(value, str) or not value or Path(value).is_absolute() or ".." in Path(value).parts:
                raise ValueError("产物规则只接受工作区内的相对路径。")
        elif "argv" in entry and set(entry) <= {"argv", "timeout"}:
            args = entry["argv"]
            if not isinstance(args, list) or not 1 <= len(args) <= 32 or any(
                not isinstance(arg, str) or not arg or len(arg) > 1500 or "\x00" in arg for arg in args
            ):
                raise ValueError("argv 须为非空字符串参数数组。")
            timeout = entry.get("timeout", 90)
            if type(timeout) is not int or not 1 <= timeout <= 600:
                raise ValueError("验收命令限时为 1 到 600 秒。")
        else:
            raise ValueError("单条规则须使用 file 或 argv。")


def run(job, emit, control):
    from agents import Cancelled, HIDE
    rules = job["checks"]
    validate_rules(rules)
    root = Path(job["cwd"]).resolve()
    successes = 0
    for index, entry in enumerate(rules, 1):
        if control.cancel.is_set():
            raise Cancelled("自动验证已停止。")
        ident = f"check-{index}"
        if "file" in entry:
            path = (root / entry["file"]).resolve()
            found = path.is_relative_to(root) and path.is_file()
            emit("command", {"id": ident, "name": entry["file"], "exit": int(not found),
                             "output": "文件存在" if found else "文件缺失或不在工作区内"})
            successes += found
            continue
        args = list(entry["argv"])
        if args[0] == "python":
            args[0] = getattr(sys, "_base_executable", sys.executable)
            if Path(args[0]).name.lower() == "pythonw.exe":
                args[0] = str(Path(args[0]).with_name("python.exe"))
        emit("command", {"id": ident, "name": json.dumps(entry["argv"], ensure_ascii=False), "status": "running"})
        try:
            proc = subprocess.Popen(args, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, creationflags=HIDE)
        except OSError as exc:
            emit("command", {"id": ident, "exit": 1, "output": str(exc)})
            continue
        buffer = bytearray()

        def collect():
            with proc.stdout as pipe:
                while chunk := pipe.read(8192):
                    buffer.extend(chunk)
                    del buffer[:-12000]

        thread = threading.Thread(target=collect, daemon=True)
        thread.start()
        deadline = time.monotonic() + entry.get("timeout", 90)
        timed_out = False
        while proc.poll() is None:
            if control.cancel.wait(.10) or time.monotonic() > deadline:
                timed_out = True
                if sys.platform == "win32":
                    try:
                        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], timeout=5,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=HIDE)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                if proc.poll() is None:
                    proc.kill()
                break
        proc.wait()
        thread.join(1)
        if control.cancel.is_set():
            raise Cancelled("自动验证已停止。")
        exit_code = 124 if timed_out else proc.returncode
        output = buffer.decode("utf-8", errors="replace")
        if timed_out:
            output += "\n验证命令超时"
        emit("command", {"id": ident, "exit": exit_code, "output": output, "status": "completed"})
        successes += exit_code == 0
    emit("text", f"自动验证 {successes}/{len(rules)} 项通过。")
    if successes != len(rules):
        raise RuntimeError("有自动验证规则未通过。")
