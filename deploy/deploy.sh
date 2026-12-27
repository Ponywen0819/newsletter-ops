#!/usr/bin/env bash
# 把指定版本部署到這台 host：repo 切到那個 tag（compose 檔跟著版本走）、拉同一個版本的映像、重建有變的容器、等它們 healthy。
#   deploy/deploy.sh v1.4.0
# 平常由 GitHub Actions 的 deploy.yml 經 ssh 呼叫：authorized_keys 用 command= 把那把 key 限定成只能跑這支，
# 版本號從 SSH_ORIGINAL_COMMAND 來（見 deploy/README.md「部署」）。
# 每日流程、白天那輪或手動工作正在跑時，等它跑完（最多 DEPLOY_WAIT 秒，預設 1800）再部署，不打斷執行。
# 包成函式：git checkout 會換掉這個檔，bash 要先讀完整個函式才執行
set -euo pipefail

fail() { echo "[deploy] $*" >&2; exit 1; }

pipeline_busy() {  # worker 在跑、而且 state/pipeline.lock 被占用（區分「鎖被占用」與「exec 失敗」）
  [ -n "$(docker compose ps --status running -q worker)" ] || return 1
  local rc=0
  docker compose exec -T worker python -c \
    'import fcntl, sys
try:
    fcntl.flock(open("state/pipeline.lock", "a"), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(75)' 2>/dev/null || rc=$?
  [ "$rc" -eq 75 ]
}

health() { docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$1"; }

set_env_tag() {
  local tag=$1 tmp mode
  tmp=$(mktemp .env.deploy.XXXXXX)
  mode=$(stat -c '%a' .env 2>/dev/null || stat -f '%Lp' .env 2>/dev/null || echo 600)
  chmod "$mode" "$tmp"
  if grep -q '^NEWSLETTER_TAG=' .env; then
    awk -v tag="$tag" '/^NEWSLETTER_TAG=/ { print "NEWSLETTER_TAG=" tag; next } { print }' .env > "$tmp"
  else
    cat .env > "$tmp"
    printf '\n# deploy/deploy.sh 維護：目前部署的版本\nNEWSLETTER_TAG=%s\n' "$tag" >> "$tmp"
  fi
  mv "$tmp" .env
}

main() {
  local tag=${1:-${SSH_ORIGINAL_COMMAND:-}}
  [[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "版本號要是 vX.Y.Z：'$tag'"

  cd "$(dirname "$0")/.."

  # 防止並發部署互相踩 git checkout / .env / compose up
  if command -v flock >/dev/null 2>&1; then
    exec 9>.deploy.lock
    flock -n 9 || fail "已有另一個 deploy 正在執行"
  fi

  [ -f .env ] || fail "沒有 .env（見 deploy/README.md 步驟 1）"
  git fetch --quiet --force --tags origin
  git rev-parse -q --verify "refs/tags/$tag^{commit}" >/dev/null || fail "找不到 tag $tag"
  # 這支腳本之前的版本沒有它；切過去之後下次就部署不了，退到那麼舊的版本要手動
  git cat-file -e "$tag:deploy/deploy.sh" 2>/dev/null || fail "$tag 沒有 deploy/deploy.sh，不能用這個方式部署"
  [ -z "$(git status --porcelain --untracked-files=no)" ] || fail "repo 有本機修改，不覆蓋（本機設定放 .env 或 docker-compose.override.yml）"

  local prev_head prev_tag switched=0 env_updated=0
  prev_head=$(git rev-parse HEAD)
  prev_tag=$(sed -n 's/^NEWSLETTER_TAG=//p' .env | tail -n1)

  rollback() {
    echo "[deploy] 部署失敗，嘗試還原到部署前狀態" >&2
    if [ "$switched" -eq 1 ]; then
      git checkout --quiet --detach "$prev_head" 2>/dev/null || true
    fi
    if [ "$env_updated" -eq 1 ] && [ -n "$prev_tag" ]; then
      set_env_tag "$prev_tag" 2>/dev/null || true
      NEWSLETTER_TAG="$prev_tag" docker compose up -d --remove-orphans >/dev/null 2>&1 || true
    fi
  }

  local waited=0 limit=${DEPLOY_WAIT:-1800}
  while pipeline_busy; do
    [ "$waited" -lt "$limit" ] || fail "pipeline 跑了超過 ${limit} 秒還沒結束，這次不部署（repo 與容器皆未更動）"
    [ "$waited" -gt 0 ] || echo "[deploy] pipeline 正在跑，等它結束"
    sleep 30; waited=$((waited + 30))
  done

  git checkout --quiet --detach "$tag"
  switched=1
  echo "[deploy] repo 在 $tag（$(git rev-parse --short HEAD)）"

  export NEWSLETTER_TAG=$tag
  if ! docker compose pull --quiet web worker; then
    rollback
    fail "拉取映像 $tag 失敗"
  fi

  # 部署的版本寫進 .env：之後在 host 上手動下 docker compose 指令也是這一版（本機的 latest 可能是舊的映像）
  set_env_tag "$tag"
  env_updated=1

  if ! docker compose up -d --remove-orphans; then
    rollback
    fail "docker compose up 失敗"
  fi

  # podman 的 docker compose ps 不顯示 healthy，直接看每個容器
  local svc id state t
  for svc in web worker; do
    id=$(docker compose ps -q "$svc")
    if [ -z "$id" ]; then
      rollback
      fail "$svc 沒有起來"
    fi
    for t in $(seq 1 30); do
      state=$(health "$id")
      [ "$state" = healthy ] && break
      if [ "$t" -ge 30 ]; then
        rollback
        fail "$svc 3 分鐘內沒有 healthy（目前 $state），看 docker compose logs $svc"
      fi
      sleep 6
    done
    echo "[deploy] $svc healthy"
  done

  docker image prune -f >/dev/null
  echo "[deploy] $tag 部署完成"
}

main "$@"
exit
