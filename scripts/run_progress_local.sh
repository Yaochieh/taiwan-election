#!/bin/zsh
# 旗艦承諾進度：本機例行抓取，有變動就開 PR（不直接 push main）。
#
# 為什麼在本機跑：GitHub Actions runner 的 IP 被 pip.moi.gov.tw 擋
# （回 247 bytes 擋頁，2026-11-06 起每次都失敗），CI 日更實際上從沒寫入。
# 內政部社宅統計是月資料，每週跑一次就夠。
#
# 在獨立 worktree 跑，不動你正在用的工作目錄：
#   ~/.cache/taiwan-election-progress（origin/main 的乾淨副本）
#
# 手動：  scripts/run_progress_local.sh
# 排程：  ~/Library/LaunchAgents/tw.zhengzhi.track-progress.plist（每週一 10:00）
set -euo pipefail

REPO="${0:A:h:h}"
WT="$HOME/.cache/taiwan-election-progress"
BRANCH="auto/track-progress-local"
PY="${PYTHON:-$HOME/.pyenv/versions/3.11.9/bin/python}"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

echo "== $(date '+%F %T') 旗艦承諾進度本機抓取"
cd "$REPO"
git fetch -q origin main
if [[ ! -d "$WT" ]]; then
  git worktree add -q --detach "$WT" origin/main
fi
cd "$WT"
git checkout -q --detach origin/main
git reset -q --hard origin/main

"$PY" scripts/track_target_progress.py fetch-all

"$PY" - <<'PY'
import sqlite3
sqlite3.connect("data/db.sqlite").execute("PRAGMA wal_checkpoint(TRUNCATE)")
PY

if git diff --quiet -- data/db.sqlite; then
  echo "數值都沒變，不開 PR"
  exit 0
fi

"$PY" scripts/audit_authenticity.py
"$PY" -m pytest tests/ -q

git checkout -q -B "$BRANCH"
git add data/db.sqlite
git commit -q -m "data: 政見進度更新（本機抓取開放資料）"
git push -q -f origin "$BRANCH"
if [[ -z "$(gh pr list --head "$BRANCH" --state open --json number --jq '.[].number')" ]]; then
  gh pr create --head "$BRANCH" --base main \
    --title "自動更新：旗艦承諾進度（本機）" \
    --body "scripts/run_progress_local.sh 本機抓取開放資料更新 \`platform_target_progress\`。稽核與測試已過。來源與數值見 diff；merge 後 Render 自動部署。"
fi
git checkout -q --detach origin/main
echo "已開／更新 PR"
