"""test_full_local.sh 的回归测试：确保只清理本次创建的临时 PG 容器（#216）。

通过临时 PATH 注入 mock docker 与 stub python，并覆盖外层 conftest 的数据库
autouse fixtures，保证单跑或整套跑都不触碰真实 Docker 与任何数据库。
"""

from __future__ import annotations

import os
import shlex
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = BACKEND_ROOT / "scripts" / "test_full_local.sh"
SUBPROCESS_TIMEOUT = 15


# 覆盖 backend/tests/conftest.py 的三个 PG autouse fixture，避免单跑本文件时
# 依赖 DATABASE_URL 或误清空开发库。pytest 模块级覆盖仅对本文件生效。
@pytest.fixture(scope="session", autouse=True)
def _ensure_test_db_schema():
    yield


@pytest.fixture(autouse=True)
def clean_tables():
    yield


@pytest.fixture(autouse=True)
def dispose_module_engine_connections():
    yield


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _setup_mocks(
    tmp_path: Path,
    *,
    create_exit: int = 0,
    create_stdout: str = "abc123def4567890",
    create_stderr: str = "",
    start_exit: int = 0,
    start_stderr: str = "",
    exec_exit: int = 0,
    python_exit: int = 0,
    python_extra_cmd: str = "",
) -> tuple[dict[str, str], Path, Path]:
    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    docker_log = tmp_path / "docker_calls.log"
    python_log = tmp_path / "python_calls.log"

    q_docker_log = shlex.quote(str(docker_log))
    q_python_log = shlex.quote(str(python_log))
    q_create_stdout = shlex.quote(create_stdout)
    q_create_stderr = shlex.quote(create_stderr)
    q_start_stderr = shlex.quote(start_stderr)

    _write_executable(
        mock_bin / "docker",
        f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> {q_docker_log}
subcmd="${{1:-}}"
case "$subcmd" in
  create)
    if [ -n {q_create_stderr} ]; then
      printf '%s\\n' {q_create_stderr} >&2
    fi
    if [ -n {q_create_stdout} ]; then
      printf '%s\\n' {q_create_stdout}
    fi
    exit {create_exit}
    ;;
  start)
    if [ -n {q_start_stderr} ]; then
      printf '%s\\n' {q_start_stderr} >&2
    fi
    exit {start_exit}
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
printf 'DATABASE_URL=%s ARGS=%s\\n' "${{DATABASE_URL:-}}" "$*" >> {q_python_log}
{python_extra_cmd}
exit {python_exit}
""",
    )

    env = os.environ.copy()
    env.pop("TEST_PG_WAIT_SECONDS", None)
    env.pop("TEST_PG_PORT", None)
    env.pop("DATABASE_URL", None)
    env["PATH"] = f"{mock_bin}:{env.get('PATH', '')}"
    env["PYTHON"] = str(fake_python)
    return env, docker_log, python_log


def _read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_conflict_on_docker_create_does_not_remove_existing_container(tmp_path: Path) -> None:
    """同名容器已存在导致 docker create 返回 125 时，不得执行 docker rm 清理已有容器。"""
    conflict_msg = (
        'docker: Error response from daemon: Conflict. The container name "/topiceye-test-pg-5544" is already in use.'
    )
    env, docker_log, python_log = _setup_mocks(
        tmp_path,
        create_exit=125,
        create_stdout="",
        create_stderr=conflict_msg,
    )
    env["TEST_PG_PORT"] = "5544"

    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT)

    assert proc.returncode == 125
    assert conflict_msg in proc.stderr
    assert "未清理已有容器" in proc.stderr
    docker_calls = _read_lines(docker_log)
    assert len(docker_calls) == 1
    assert docker_calls[0].startswith("create ")
    assert not any(call.startswith(("start ", "exec ", "rm ")) for call in docker_calls)
    assert _read_lines(python_log) == []


def test_port_conflict_on_docker_start_cleans_up_only_newly_created_container(tmp_path: Path) -> None:
    """容器新建成功但 docker start 因端口占用失败时，仅清理本次新建的容器 ID。"""
    cid = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    env, docker_log, python_log = _setup_mocks(
        tmp_path,
        create_exit=0,
        create_stdout=cid,
        start_exit=125,
        start_stderr="Error response from daemon: Bind for 127.0.0.1:5544 failed: port is already allocated",
    )
    env["TEST_PG_PORT"] = "5544"

    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT)

    assert proc.returncode == 125
    docker_calls = _read_lines(docker_log)
    assert any(call == f"start {cid}" for call in docker_calls)
    assert [call for call in docker_calls if call.startswith("rm ")] == [f"rm -f -- {cid}"]
    assert _read_lines(python_log) == []


def test_normal_run_cleans_up_only_created_container_id(tmp_path: Path) -> None:
    """正常启动并跑完测试后，应按本次创建的容器 ID 探活并清理，且只删一次。"""
    cid = "1a2b3c4d5e6f7890"
    env, docker_log, python_log = _setup_mocks(tmp_path, create_exit=0, create_stdout=cid, exec_exit=0, python_exit=0)
    env["TEST_PG_PORT"] = "5545"

    proc = subprocess.run(
        ["bash", str(SCRIPT), "-k", "demo"],
        env=env,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT,
    )

    assert proc.returncode == 0, proc.stderr
    docker_calls = _read_lines(docker_log)
    assert any(call == f"start {cid}" for call in docker_calls)
    exec_calls = [call for call in docker_calls if call.startswith("exec ")]
    rm_calls = [call for call in docker_calls if call.startswith("rm ")]
    assert exec_calls == [f"exec {cid} psql -U topiceye -d topiceye_test -c SELECT 1"]
    assert rm_calls == [f"rm -f -- {cid}"]
    python_calls = _read_lines(python_log)
    assert len(python_calls) == 1
    assert "DATABASE_URL=postgresql+asyncpg://topiceye:topiceye@127.0.0.1:5545/topiceye_test" in python_calls[0]
    assert "-m pytest tests/ -q --tb=short -k demo" in python_calls[0]


def test_multiline_stdout_and_trailing_whitespace_still_extracts_container_id(tmp_path: Path) -> None:
    """docker create 输出含多行提示、CRLF 与尾随空白行时，仍能提取有效十六进制容器 ID 并清理。"""
    cid = "aabbccddeeff001122334455"
    env, docker_log, _ = _setup_mocks(
        tmp_path,
        create_exit=0,
        create_stdout=f"Status: Downloaded newer image\r\n{cid}\r\n   \n",
        exec_exit=0,
        python_exit=0,
    )
    env["TEST_PG_PORT"] = "5545"

    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT)

    assert proc.returncode == 0, proc.stderr
    assert [call for call in _read_lines(docker_log) if call.startswith("rm ")] == [f"rm -f -- {cid}"]


def test_pytest_failure_still_cleans_up_created_container_id(tmp_path: Path) -> None:
    """pytest 失败退出时，仍应清理本次创建的容器 ID 并透传失败退出码。"""
    cid = "deadbeef12345678"
    env, docker_log, _ = _setup_mocks(tmp_path, create_exit=0, create_stdout=cid, exec_exit=0, python_exit=2)
    env["TEST_PG_PORT"] = "5546"

    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT)

    assert proc.returncode == 2
    rm_calls = [call for call in _read_lines(docker_log) if call.startswith("rm ")]
    assert rm_calls == [f"rm -f -- {cid}"]


def test_readiness_timeout_cleans_up_created_container_id(tmp_path: Path) -> None:
    """容器已创建但 PG 未就绪超时时，应按创建的容器 ID 清理并报错退出。"""
    cid = "feedface12345678"
    env, docker_log, python_log = _setup_mocks(tmp_path, create_exit=0, create_stdout=cid, exec_exit=1, python_exit=0)
    env["TEST_PG_PORT"] = "5547"
    env["TEST_PG_WAIT_SECONDS"] = "1"

    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT)

    assert proc.returncode == 1
    assert "未就绪" in proc.stderr
    rm_calls = [call for call in _read_lines(docker_log) if call.startswith("rm ")]
    assert rm_calls == [f"rm -f -- {cid}"]
    assert _read_lines(python_log) == []


@pytest.mark.parametrize("bad_stdout", ["", "   \n", "--unexpected-flag", "not-a-container-id"])
def test_invalid_container_id_does_not_fallback_to_remove_by_name(tmp_path: Path, bad_stdout: str) -> None:
    """docker create 返回 0 但输出空或非法容器 ID 时，显式失败且不执行任何 docker rm。"""
    env, docker_log, python_log = _setup_mocks(
        tmp_path,
        create_exit=0,
        create_stdout=bad_stdout,
        exec_exit=0,
        python_exit=0,
    )
    env["TEST_PG_PORT"] = "5548"

    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT)

    assert proc.returncode == 1
    assert "未返回有效容器 ID" in proc.stderr
    assert not any(call.startswith(("start ", "exec ", "rm ")) for call in _read_lines(docker_log))
    assert _read_lines(python_log) == []


@pytest.mark.parametrize("bad_timeout", ["0", "-5", "abc", "1e9", "-f*"])
def test_invalid_wait_seconds_fails_fast_before_touching_docker(tmp_path: Path, bad_timeout: str) -> None:
    """TEST_PG_WAIT_SECONDS 非正整数时，在触碰 docker 前快速报错退出。"""
    env, docker_log, python_log = _setup_mocks(tmp_path)
    env["TEST_PG_WAIT_SECONDS"] = bad_timeout

    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT)

    assert proc.returncode == 1
    assert "TEST_PG_WAIT_SECONDS" in proc.stderr
    assert _read_lines(docker_log) == []
    assert _read_lines(python_log) == []


def test_sigterm_cleans_up_created_container_once_and_exits_143(tmp_path: Path) -> None:
    """收到 SIGTERM 时只清理一次本次创建的容器并以 143 退出。"""
    cid = "cafebabe12345678"
    marker = tmp_path / "started"
    env, docker_log, _ = _setup_mocks(
        tmp_path,
        create_exit=0,
        create_stdout=cid,
        exec_exit=0,
        python_exit=0,
        python_extra_cmd=f"touch {shlex.quote(str(marker))}; sleep 0.3",
    )
    env["TEST_PG_PORT"] = "5549"

    proc = subprocess.Popen(
        ["bash", str(SCRIPT)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 5.0
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.exists(), "stub python did not start in time"
    proc.send_signal(signal.SIGTERM)
    _, stderr = proc.communicate(timeout=SUBPROCESS_TIMEOUT)

    assert proc.returncode == 143, stderr
    rm_calls = [call for call in _read_lines(docker_log) if call.startswith("rm ")]
    assert rm_calls == [f"rm -f -- {cid}"]
