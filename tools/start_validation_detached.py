#!/usr/bin/env python3
"""隔離した出荷前検証を、呼び出し元の終了から独立した孫プロセスで起動する。"""
import json
import os
import sys
from datetime import datetime, timezone


PASSTHROUGH = ("HOME", "PATH", "USER", "LOGNAME", "SHELL", "LANG", "TZ", "TMPDIR")


def atomic_json(path, value):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def main(argv):
    if len(argv) != 2:
        print("usage: start_validation_detached.py RUN_DIR", file=sys.stderr)
        return 2
    run_dir = os.path.abspath(argv[1])
    reports = os.path.join(run_dir, "reports")
    os.makedirs(reports, exist_ok=True)
    pid_path = os.path.join(reports, "round4i.pid")
    meta_path = os.path.join(reports, "round4i-process.json")
    log_path = os.path.join(reports, "round4i-run.log")
    command = [sys.executable, "-I", "validate_judge.py", "--n", "100",
               "--model", "codex:gpt-5.6-sol", "--seed", "1",
               "--seconds", "9000"]

    first = os.fork()
    if first:
        os.waitpid(first, 0)
        return 0
    os.setsid()
    second = os.fork()
    if second:
        os._exit(0)

    os.chdir(run_dir)
    env = {k: os.environ[k] for k in PASSTHROUGH if os.environ.get(k)}
    env.update({"TZ": "Asia/Tokyo", "PYTHONUNBUFFERED": "1"})
    started = datetime.now(timezone.utc).isoformat()
    atomic_json(meta_path, {"pid": os.getpid(), "cwd": run_dir,
                            "started_utc": started, "argv": command,
                            "environment_keys": sorted(env),
                            "openai_api_key_inherited": False})
    tmp = pid_path + ".tmp"
    with open(tmp, "w", encoding="ascii") as f:
        f.write("%d\n" % os.getpid())
    os.replace(tmp, pid_path)

    null = os.open(os.devnull, os.O_RDONLY)
    log = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(null, 0)
    os.dup2(log, 1)
    os.dup2(log, 2)
    os.close(null)
    os.close(log)
    os.execve(sys.executable, command, env)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
