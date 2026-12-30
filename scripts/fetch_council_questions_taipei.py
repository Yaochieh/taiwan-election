"""臺北市議會書面質詢索引匯入（idempotent，可重跑）。

資料來源：臺北市議會電子公報全文檢索系統「書面質詢」（搶鮮報）
  https://gaz.tcc.gov.tw/search/dq/deptID/result.html
每筆取：質詢日期、部門、屆會次、題目、提出議員、公報檢視連結。只收題目，不轉錄內文。

寫入 council_written_questions（council='臺北市議會'）。同一題可由多位議員聯名，
每位議員各一列（question_key 相同）。議員對應 candidate 在 queries 層用姓名＋屆次處理。

禮貌抓取：每頁 100 筆、每次間隔 1.5 秒，User-Agent 標明用途。

用法：python scripts/fetch_council_questions_taipei.py
"""
import datetime as dt
import html
import re
import sqlite3
import time

import requests

DB = "data/db.sqlite"
COUNCIL = "臺北市議會"
BASE = "https://gaz.tcc.gov.tw"
LIST = BASE + "/search/dq/deptID/result.html?sort=desc&sortField=date&currentPage={page}&pageSize=100"
UA = "Mozilla/5.0 (taiwan-election open-data research)"
ROW = re.compile(
    r'<span class="date">([^<]*)</span>\s*<span class="dept">([^<]*)</span>\s*'
    r'<span class="dept">([^<]*)</span>\s*<a href="([^"]*)"[^>]*title="另開視窗至:([^"]*)"'
    r'.*?<div class="item3">(.*?)</div>', re.S)

SCHEMA = """
CREATE TABLE IF NOT EXISTS council_written_questions (
    council      TEXT NOT NULL,       -- 臺北市議會
    question_key TEXT NOT NULL,       -- 日期|部門|題目（同題聯名共用）
    asked_on     TEXT NOT NULL,       -- 西元 YYYY-MM-DD
    term         INTEGER,             -- 屆（由屆會次解析，例「第14屆休會」→14）
    session      TEXT NOT NULL,       -- 屆會次原文
    dept         TEXT NOT NULL,       -- 部門分組
    title        TEXT NOT NULL,
    councillor   TEXT NOT NULL,
    source_url   TEXT NOT NULL,       -- 檢索系統列表頁
    fetched_at   TEXT NOT NULL,
    PRIMARY KEY (council, question_key, councillor)
);
CREATE INDEX IF NOT EXISTS idx_cwq_name ON council_written_questions(councillor, term);
"""


def roc_to_iso(d: str) -> str:
    y, m, day = d.strip().split("-")
    return f"{int(y) + 1911:04d}-{int(m):02d}-{int(day):02d}"


def main():
    s = requests.Session()
    s.headers["User-Agent"] = UA
    conn = sqlite3.connect(DB)
    conn.executescript(SCHEMA)
    now = dt.datetime.now().isoformat(timespec="seconds")
    first = s.get(LIST.format(page=1), timeout=60).text
    pages = max(int(p) for p in re.findall(r'<option[^>]*value="(\d+)">\d+</option>', first.split('name="pageSize"')[0]))
    print(f"共 {pages} 頁")
    rows = []
    for p in range(1, pages + 1):
        text = first if p == 1 else None
        for attempt in range(3):
            try:
                text = text or s.get(LIST.format(page=p), timeout=60).text
                break
            except requests.RequestException:
                time.sleep(10)
        items = ROW.findall(text or "")
        if not items:
            print(f"第 {p} 頁沒有資料，停止")
            break
        for d, dept, sess, href, title, cell in items:
            names = re.findall(r'<span class="starpage">([^<]*)</span>', cell)
            title = html.unescape(title).strip()
            key = f"{d}|{dept}|{title}"
            m = re.search(r"第(\d+)屆", sess)
            for n in names:
                rows.append((COUNCIL, key, roc_to_iso(d), int(m.group(1)) if m else None, sess.strip(),
                             dept.strip(), title, n.strip(), BASE + "/search/dq/deptID/result.html", now))
        if p % 25 == 0:
            print(f"{p}/{pages} 頁，{len(rows)} 列", flush=True)
        time.sleep(1.5)
    conn.execute("DELETE FROM council_written_questions WHERE council = ?", (COUNCIL,))
    conn.executemany("INSERT OR IGNORE INTO council_written_questions VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    n = conn.execute("SELECT COUNT(*), COUNT(DISTINCT question_key), MIN(asked_on), MAX(asked_on) "
                     "FROM council_written_questions WHERE council = ?", (COUNCIL,)).fetchone()
    print(f"寫入 {n[0]} 列（{n[1]} 題），{n[2]} ～ {n[3]}")


if __name__ == "__main__":
    main()
