#!/usr/bin/env bash
set -euo pipefail
export NX_NO_CLOUD=true NX_SKIP_NX_CACHE=true PYTEST_ADDOPTS="${PYTEST_ADDOPTS:-} -rs"

skipped=()
skip() {
  echo "略過 $1" >&2
  if [[ -n ${CI:-} ]]; then echo "CI 必須跑完所有檢查" >&2; exit 1; fi
  skipped+=("$1")
}

if [[ -z ${NEWSLETTER_TEST_DATABASE_URL:-} ]]; then
  if docker info >/dev/null 2>&1; then
    # 容器內的 runner 和測試庫共用網路；本機只發布到 loopback 的隨機埠。
    port=55432
    network=(--network "container:$(hostname)")
    if ! docker inspect "$(hostname)" >/dev/null 2>&1; then
      network=(-p 127.0.0.1::55432)
    fi
    pg=$(docker run -d --rm "${network[@]}" -e POSTGRES_PASSWORD=test postgres:18-alpine -p 55432)
    trap 'docker rm -f "$pg" >/dev/null' EXIT
    if [[ ${network[0]} == -p ]]; then
      addr=$(docker port "$pg" 55432/tcp)
      port=${addr##*:}
    fi
    for i in {1..60}; do
      docker exec "$pg" pg_isready -h 127.0.0.1 -p 55432 -U postgres >/dev/null && break
      if [[ $i == 60 ]]; then docker logs "$pg"; exit 1; fi
      sleep 1
    done
    export NEWSLETTER_TEST_DATABASE_URL="postgresql://postgres:test@127.0.0.1:$port/postgres"
  else
    skip "Postgres 測試（Docker 未啟動且未設 NEWSLETTER_TEST_DATABASE_URL）"
  fi
fi

nx run-many -t lint typecheck test --output-style=static
nx run web-ui:build
uvx ruff@0.17.3 check deploy
git ls-files -z '*.sh' | xargs -0 uvx --from shellcheck-py shellcheck --severity=warning
uv run --no-project --with "pytest>=9,<10" --with-editable ./packages/shared pytest -q deploy
uv run --no-project python deploy/check_boundaries.py
if docker compose version >/dev/null 2>&1; then
  for file in docker-compose.yml docker-compose.test.yml; do
    docker compose --env-file .env.example -f "$file" config -q
  done
else
  skip "兩份 Compose 設定檢查（未安裝 docker compose）"
fi

if (( ${#skipped[@]} )); then
  printf '未執行：%s\n' "${skipped[@]}" >&2
else
  echo "全部檢查通過"
fi
