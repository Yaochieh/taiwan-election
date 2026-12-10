#!/bin/zsh
# 旗艦承諾進度：本機例行抓取，有變動就開 PR（不直接 push main）。
#
# 為什麼在本機跑：GitHub Actions runner 的 IP 被 pip.moi.gov.tw 擋
# （回 247 bytes 擋頁，2026-11-06 起每次都失敗），CI 日更實際上從沒寫入。
# 內政部社宅統計是月資料，每週跑一次就夠。
#
# 在獨立 clone 跑，不動你正在用的工作目錄：
#   ~/.cache/taiwan-election-progress（origin/main 的乾淨副本，獨立 clone 而非 worktree）
#
# ★ macOS 不讓 launchd 讀 ~/Desktop（2026-12-07 排程失敗：can't open input file），
#   所以排程執行的是安裝在 ~/.local/bin 的副本，且整支腳本不碰 Desktop 底下的 repo。
#   改了這支腳本要重新安裝：  cp scripts/run_progress_local.sh ~/.local/bin/
#
# 手動：  scripts/run_progress_local.sh
# 排程：  ~/Library/LaunchAgents/tw.zhengzhi.track-progress.plist（每週一 10:00）
set -euo pipefail

WT="$HOME/.cache/taiwan-election-progress"
REMOTE="git@github.com:Yaochieh/taiwan-election.git"
BRANCH="auto/track-progress-local"
PY="${PYTHON:-$HOME/.pyenv/versions/3.11.9/bin/python}"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

echo "== $(date '+%F %T') 旗艦承諾進度本機抓取"
if [[ ! -d "$WT/.git" ]]; then
  git clone -q "$REMOTE" "$WT"
fi
cd "$WT"
git fetch -q origin main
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
