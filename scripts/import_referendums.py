"""全國性公民投票結果匯入（idempotent，可重跑）。

資料來源：中選會選舉資料庫 https://db.cec.gov.tw/ElecTable/Referendum
網頁背後的靜態 JSON（與網頁顯示同一份資料）：
  案件清單  /static/referendums/list/N.json
  投票概況  /static/referendums/data/profiles/{case_type}/{theme_id}/{N|C}/00_000_00_000_0000.json
  同意比例  /static/referendums/data/tickets/{case_type}/{theme_id}/{N|C}/00_000_00_000_0000.json

收錄：全國性公投第 1–22 案（case_type N）＋ 2022 修憲複決案（case_type A，
官方只有縣市層級，全國數字由縣市加總，並驗算）。地方性公投（list/L.json，
目前僅 2021 新竹市 1 案）不收。

通過與否一律用中選會的 vote_result（Y/N），不自己用門檻重算。

用法：
  python scripts/import_referendums.py           # 抓取並寫入
  python scripts/import_referendums.py --dry-run # 只印不寫
"""
import argparse
import datetime as dt
import json
import sqlite3
import sys
import time
import urllib.request

DB = "data/db.sqlite"
BASE = "https://db.cec.gov.tw/static/referendums"
PAGE = "https://db.cec.gov.tw/ElecTable/Referendum"
AREA_FILE = "00_000_00_000_0000.json"

COUNT_FIELDS = ["votable_population", "vote_ticket", "valid_ticket", "invalid_ticket",
                "agree_ticket", "disagree_ticket"]


def get(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2)


def ensure_schema(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS referendums (
        ref_id            INTEGER PRIMARY KEY,
        theme_id          TEXT NOT NULL UNIQUE,
        case_type         TEXT NOT NULL,     -- N 全國性公投／A 修憲複決
        case_no           INTEGER NOT NULL,
        topic             TEXT NOT NULL,     -- 主文（中選會原文）
        vote_date         TEXT NOT NULL,
        passed            INTEGER NOT NULL,  -- 中選會 vote_result Y=1／N=0
        votable_population INTEGER,
        vote_ticket       INTEGER,
        valid_ticket      INTEGER,
        invalid_ticket    INTEGER,
        agree_ticket      INTEGER,
        disagree_ticket   INTEGER,
        turnout_pct       REAL,              -- 投票率（投票數／投票權人數）
        agree_to_votable_pct REAL,           -- 同意票／投票權人數
        national_derived  INTEGER NOT NULL DEFAULT 0, -- 1＝全國數字由縣市加總
        source_url        TEXT NOT NULL,
        fetched_at        TEXT NOT NULL,
        UNIQUE(case_type, case_no)
    );
    CREATE TABLE IF NOT EXISTS referendum_area_results (
        ref_id            INTEGER NOT NULL REFERENCES referendums(ref_id),
        area_name         TEXT NOT NULL,     -- 縣市（中選會寫法，用「臺」）
        votable_population INTEGER,
        vote_ticket       INTEGER,
        valid_ticket      INTEGER,
        invalid_ticket    INTEGER,
        agree_ticket      INTEGER,
        disagree_ticket   INTEGER,
        turnout_pct       REAL,
        agree_pct         REAL,              -- 同意票／有效票
        agree_to_votable_pct REAL,
        area_result       TEXT,              -- 該縣市 Y／N（僅供參考，通過與否看全國）
        PRIMARY KEY (ref_id, area_name)
    );
    """)


def area_rows(case_type, theme_id, level):
    prof_url = f"{BASE}/data/profiles/{case_type}/{theme_id}/{level}/{AREA_FILE}"
    tick_url = f"{BASE}/data/tickets/{case_type}/{theme_id}/{level}/{AREA_FILE}"
    prof = get(prof_url)[AREA_FILE[:-5]]
    tick = {t["area_name"]: t for t in get(tick_url)[AREA_FILE[:-5]]}
    out = []
    for p in prof:
        t = tick.get(p["area_name"], {})
        row = {k: p.get(k) for k in COUNT_FIELDS}
        row.update(area_name=p["area_name"],
                   turnout_pct=p.get("vote_to_votable"),
                   agree_to_votable_pct=p.get("agree_to_votable"),
                   agree_pct=t.get("agree_ticket_percent"),
                   area_result=t.get("vote_result"))
        # 驗算：同意＋不同意＝有效；有效＋無效＝投票數
        if row["valid_ticket"] is not None:
            assert row["agree_ticket"] + row["disagree_ticket"] == row["valid_ticket"], (theme_id, p["area_name"])
            assert row["valid_ticket"] + row["invalid_ticket"] == row["vote_ticket"], (theme_id, p["area_name"])
        out.append(row)
    return out, prof_url


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    items = get(f"{BASE}/list/N.json")[0]["theme_items"]
    fetched_at = dt.date.today().isoformat()
    records = []
    for it in items:
        ct, tid = it["case_type"], it["theme_id"]
        if not it.get("has_data"):
            print(f"skip {ct}{it['case_no']}: has_data=false")
            continue
        counties, c_url = area_rows(ct, tid, "C")
        if "N" in it["data_prof_seq"] and it["data_level"] == "N":
            nat_list, n_url = area_rows(ct, tid, "N")
            nat, derived = nat_list[0], 0
            # 驗算：縣市加總＝全國
            for k in ("agree_ticket", "disagree_ticket", "valid_ticket"):
                s = sum(c[k] for c in counties)
                assert s == nat[k], (ct, it["case_no"], k, s, nat[k])
        else:
            n_url, derived = c_url, 1
            nat = {k: sum(c[k] for c in counties) for k in COUNT_FIELDS}
            nat["turnout_pct"] = round(100 * nat["vote_ticket"] / nat["votable_population"], 2)
            nat["agree_to_votable_pct"] = round(100 * nat["agree_ticket"] / nat["votable_population"], 2)
        rec = dict(theme_id=tid, case_type=ct, case_no=it["case_no"], topic=it["topic"].strip(),
                   vote_date=it["vote_date"], passed=1 if it["vote_result"] == "Y" else 0,
                   national_derived=derived, source_url=n_url, fetched_at=fetched_at,
                   **{k: nat[k] for k in COUNT_FIELDS},
                   turnout_pct=nat["turnout_pct"], agree_to_votable_pct=nat["agree_to_votable_pct"])
        records.append((rec, counties))
        print(f"{ct}{rec['case_no']:>2} {rec['vote_date']} {'通過' if rec['passed'] else '不通過'} "
              f"同意 {rec['agree_ticket']:,} 不同意 {rec['disagree_ticket']:,} "
              f"投票率 {rec['turnout_pct']}% 縣市 {len(counties)}{' (全國=縣市加總)' if derived else ''}")

    if args.dry_run:
        return
    conn = sqlite3.connect(DB)
    ensure_schema(conn)
    cols = list(records[0][0].keys())
    for rec, counties in records:
        conn.execute(
            f"INSERT INTO referendums ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
            f"ON CONFLICT(theme_id) DO UPDATE SET {','.join(f'{c}=excluded.{c}' for c in cols if c != 'theme_id')}",
            [rec[c] for c in cols])
        ref_id = conn.execute("SELECT ref_id FROM referendums WHERE theme_id=?", (rec["theme_id"],)).fetchone()[0]
        conn.execute("DELETE FROM referendum_area_results WHERE ref_id=?", (ref_id,))
        for c in counties:
            conn.execute(
                "INSERT INTO referendum_area_results (ref_id, area_name, votable_population, vote_ticket, "
                "valid_ticket, invalid_ticket, agree_ticket, disagree_ticket, turnout_pct, agree_pct, "
                "agree_to_votable_pct, area_result) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (ref_id, c["area_name"], *[c[k] for k in COUNT_FIELDS], c["turnout_pct"], c["agree_pct"],
                 c["agree_to_votable_pct"], c["area_result"]))
    conn.commit()
    print(f"寫入 {len(records)} 案")


if __name__ == "__main__":
    sys.exit(main())
