"""test_full_local.sh 的回归测试：确保只清理本次创建的临时 PG 容器（#216）。

通过临时 PATH 注入 mock docker 与 stub python，不触碰真实 Docker 与任何数据库。
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = BACKEND_ROOT / "scripts" / "test_full_local.sh"


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _setup_mocks(
    tmp_path: Path,
    *,
    run_exit: int = 0,
    run_stdout: str = "abc123def4567890",
    run_stderr: str = "",
    exec_exit: int = 0,
    python_exit: int = 0,
) -> tuple[dict[str, str], Path, Path]:
    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    docker_log = tmp_path / "docker_calls.log"
    python_log = tmp_path / "python_calls.log"

    _write_executable(
        mock_bin / "docker",
        f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{docker_log}"
subcmd="${{1:-}}"
case "$subcmd" in
  run)
    if [ -n "{run_stderr}" ]; then
      printf '%s\\n' "{run_stderr}" >&2
    fi
    if [ -n "{run_stdout}" ]; then
      printf '%s\\n' "{run_stdout}"
    fi
    exit {run_exit}
    ;;
  exec)
    exit {exec_exit}
    ;;
  rm)
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
""",
    )

    fake_python = _write_executable(
        mock_bin / "fake-python",
        f"""#!/usr/bin/env bash
printf 'DATABASE_URL=%s ARGS=%s\\n' "${{DATABASE_URL:-}}" "$*" >> "{python_log}"
exit {python_exit}
""",
    )

    env = os.environ.copy()
    env["PATH"] = f"{mock_bin}:{env.get('PATH', '')}"
    env["PYTHON"] = str(fake_python)
    return env, docker_log, python_log


def _read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_conflict_on_docker_run_does_not_remove_existing_container(tmp_path: Path) -> None:
    """同名容器已存在导致 docker run 返回 125 时，不得执行 docker rm 清理已有容器。"""
    env, docker_log, python_log = _setup_mocks(
        tmp_path,
        run_exit=125,
        run_stdout="",
        run_stderr='docker: Error response from daemon: Conflict. The container name "/topiceye-test-pg-5544" is already in use.',
    )
    env["TEST_PG_PORT"] = "5544"

    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)

    assert proc.returncode == 125
    docker_calls = _read_lines(docker_log)
    assert len(docker_calls) == 1
    assert docker_calls[0].startswith("run ")
    assert not any(call.startswith("rm ") for call in docker_calls)
    assert not any(call.startswith("exec ") for call in docker_calls)
    assert _read_lines(python_log) == []
    assert "未清理已有容器" in proc.stderr


def test_normal_run_cleans_up_only_created_container_id(tmp_path: Path) -> None:
    """正常启动并跑完测试后，应按本次创建的容器 ID 探活并清理，且只删一次。"""
    cid = "1a2b3c4d5e6f7890"
    env, docker_log, python_log = _setup_mocks(tmp_path, run_exit=0, run_stdout=cid, exec_exit=0, python_exit=0)
    env["TEST_PG_PORT"] = "5545"

    proc = subprocess.run(["bash", str(SCRIPT), "-k", "demo"], env=env, capture_output=True, text=True)

    assert proc.returncode == 0, proc.stderr
    docker_calls = _read_lines(docker_log)
    exec_calls = [call for call in docker_calls if call.startswith("exec ")]
    rm_calls = [call for call in docker_calls if call.startswith("rm ")]
    assert exec_calls == [f"exec {cid} psql -U topiceye -d topiceye_test -c SELECT 1"]
    assert rm_calls == [f"rm -f {cid}"]
    python_calls = _read_lines(python_log)
    assert len(python_calls) == 1
    assert "DATABASE_URL=postgresql+asyncpg://topiceye:topiceye@127.0.0.1:5545/topiceye_test" in python_calls[0]
    assert "-m pytest tests/ -q --tb=short -k demo" in python_calls[0]


def test_pytest_failure_still_cleans_up_created_container_id(tmp_path: Path) -> None:
    """pytest 失败退出时，仍应清理本次创建的容器 ID 并透传失败退出码。"""
    cid = "deadbeef12345678"
    env, docker_log, _ = _setup_mocks(tmp_path, run_exit=0, run_stdout=cid, exec_exit=0, python_exit=2)
    env["TEST_PG_PORT"] = "5546"

    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)

    assert proc.returncode == 2
    rm_calls = [call for call in _read_lines(docker_log) if call.startswith("rm ")]
    assert rm_calls == [f"rm -f {cid}"]


def test_readiness_timeout_cleans_up_created_container_id(tmp_path: Path) -> None:
    """容器已创建但 PG 未就绪超时时，应按创建的容器 ID 清理并报错退出。"""
    cid = "feedface12345678"
    env, docker_log, python_log = _setup_mocks(tmp_path, run_exit=0, run_stdout=cid, exec_exit=1, python_exit=0)
    env["TEST_PG_PORT"] = "5547"
    env["TEST_PG_WAIT_SECONDS"] = "1"

    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)

    assert proc.returncode == 1
    assert "未就绪" in proc.stderr
    rm_calls = [call for call in _read_lines(docker_log) if call.startswith("rm ")]
    assert rm_calls == [f"rm -f {cid}"]
    assert _read_lines(python_log) == []


def test_empty_container_id_does_not_fallback_to_remove_by_name(tmp_path: Path) -> None:
    """docker run 返回 0 但未输出容器 ID 时，显式失败且不按容器名盲删。"""
    env, docker_log, python_log = _setup_mocks(tmp_path, run_exit=0, run_stdout="", exec_exit=0, python_exit=0)
    env["TEST_PG_PORT"] = "5548"

    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)

    assert proc.returncode == 1
    assert "未返回容器 ID" in proc.stderr
    assert not any(call.startswith("rm ") for call in _read_lines(docker_log))
    assert _read_lines(python_log) == []
