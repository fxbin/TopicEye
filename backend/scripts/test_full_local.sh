#!/usr/bin/env bash
# =============================================================================
# 本地全量 PG 测试（承接 GitHub Actions 已移除的 backend-tests 作业）
#
# 为什么本地跑：GitHub Actions 上全量 PostgreSQL 测试成本高；本地用一次性
# 容器（127.0.0.1:5433）跑完即删，不占用开发栈的 postgres:5432，也就避开
# 了「测试 TRUNCATE 与运行中 backend 互相锁库」的已知竞争问题。
#
# 用法：
#   bash backend/scripts/test_full_local.sh [pytest 参数...]
#   make test-backend
# 可用环境变量：
#   TEST_PG_PORT          临时 PG 端口（默认 5433，被占用时换一个）
#   TEST_PG_WAIT_SECONDS  等待 PG 就绪的最长秒数（默认 30，须为正整数）
#   PYTHON                Python 解释器（默认 backend/.venv/bin/python（uv sync 生成），缺省回退 python3）
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

PORT="${TEST_PG_PORT:-5433}"
READY_TIMEOUT="${TEST_PG_WAIT_SECONDS:-30}"
if [[ ! "$READY_TIMEOUT" =~ ^[1-9][0-9]*$ ]]; then
  echo "TEST_PG_WAIT_SECONDS 必须为正整数，当前值: ${READY_TIMEOUT}" >&2
  exit 1
fi
# 容器名带端口派生：允许通过不同 TEST_PG_PORT 并行跑多份套件互不干扰
CONTAINER="topiceye-test-pg-${PORT}"
CREATED_CONTAINER_ID=""
if [ -x "$BACKEND_DIR/.venv/bin/python" ]; then
  PYTHON="${PYTHON:-$BACKEND_DIR/.venv/bin/python}"
else
  PYTHON="${PYTHON:-python3}"
fi

extract_container_id() {
  local raw="$1"
  local line cleaned matched=""
  while IFS= read -r line || [ -n "$line" ]; do
    cleaned="$(printf '%s' "$line" | tr -d '[:space:]')"
    if [[ "$cleaned" =~ ^[0-9a-fA-F]{12,64}$ ]]; then
      matched="$cleaned"
    fi
  done <<< "$raw"
  printf '%s' "$matched"
}

cleanup() {
  if [ -n "$CREATED_CONTAINER_ID" ]; then
    local container_id="$CREATED_CONTAINER_ID"
    CREATED_CONTAINER_ID=""
    docker rm -f -- "$container_id" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "==> 启动一次性 PostgreSQL (127.0.0.1:${PORT})..."
create_status=0
create_output="$(
  docker create --rm --name "$CONTAINER" \
    -e POSTGRES_DB=topiceye_test \
    -e POSTGRES_USER=topiceye \
    -e POSTGRES_PASSWORD=topiceye \
    -p "127.0.0.1:${PORT}:5432" \
    postgres:16-alpine
)" || create_status=$?
if [ "$create_status" -ne 0 ]; then
  echo "创建一次性 PostgreSQL 失败（退出码 ${create_status}），未清理已有容器 ${CONTAINER}" >&2
  exit "$create_status"
fi
CREATED_CONTAINER_ID="$(extract_container_id "$create_output")"
if [ -z "$CREATED_CONTAINER_ID" ]; then
  echo "创建一次性 PostgreSQL 未返回有效容器 ID，退出（未执行清理）" >&2
  exit 1
fi

start_status=0
docker start "$CREATED_CONTAINER_ID" >/dev/null || start_status=$?
if [ "$start_status" -ne 0 ]; then
  echo "启动一次性 PostgreSQL 失败（退出码 ${start_status}），已清理本次创建的容器 ${CREATED_CONTAINER_ID}" >&2
  exit "$start_status"
fi

echo "==> 等待 PG 就绪..."
# 用 psql 而不是 pg_isready 探活：initdb 阶段的临时服务器也会让 pg_isready
# 短暂转绿，psql 真实连接成功才是可写状态。
ready=0
for ((i = 1; i <= READY_TIMEOUT; i++)); do
  if docker exec "$CREATED_CONTAINER_ID" psql -U topiceye -d topiceye_test -c 'SELECT 1' >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
if [ "$ready" -ne 1 ]; then
  echo "PostgreSQL ${READY_TIMEOUT}s 内未就绪，退出（容器已清理）" >&2
  exit 1
fi

echo "==> 运行全量测试（${PYTHON}）..."
cd "$BACKEND_DIR"
DATABASE_URL="postgresql+asyncpg://topiceye:topiceye@127.0.0.1:${PORT}/topiceye_test" \
DUCKDB_THREADS=1 \
DUCKDB_MEMORY_LIMIT=128MB \
  "$PYTHON" -m pytest tests/ -q --tb=short "$@"
