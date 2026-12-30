"""2026 地方選舉候選人出生年、性別、學歷匯入（idempotent，可重跑）。

資料來源：中選會選舉資料庫審定版開票 JSON（與 import_2026_certified_results.py 同一批，
快取在 data/downloads/2026-certified/）。每位候選人的票數列都帶 cand_sex（1 男／2 女）、
cand_birthyear（西元）、cand_edu（中選會分級，例「大學」「碩士」）。

只收縣市長（77、78）與議員（79–82）。對應方式：同一場選舉、同選區、同姓名 → candidate_id（族名寫法不同時，比對漢字部分且該區唯一），
與 import_2026_certified_results.py 匯入時寫入的 election_results 一致。

寫入 candidate_attributes（一人一列）。
用法：python scripts/import_2026_candidate_attributes.py
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import import_2026_certified_results as cert  # noqa: E402

ELECTIONS = {77, 78, 79, 80, 81, 82}
SEX = {"1": "男", "2": "女"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS candidate_attributes (
    candidate_id INTEGER PRIMARY KEY REFERENCES candidates(candidate_id),
    birth_year   INTEGER,     -- 西元
    gender       TEXT,        -- 男／女
    education    TEXT,        -- 中選會學歷分級
    source_url   TEXT NOT NULL,
    fetched_at   TEXT NOT NULL
);
"""


def main() -> None:
    orig = cert._row

    def row(eid, district, r, path):
        out = orig(eid, district, r, path)
        out.update(sex=r.get("cand_sex"), birth=r.get("cand_birthyear"), edu=r.get("cand_edu"))
        return out

    cert._row = row
    rows = [r for r in cert.certified_rows() if r["eid"] in ELECTIONS]
    conn = sqlite3.connect(cert.DB)
    conn.executescript(SCHEMA)
    now = dt.datetime.now().isoformat(timespec="seconds")
    seen: dict[int, tuple] = {}
    miss = []
    for r in rows:
        hit = conn.execute(
            "SELECT candidate_id FROM candidates WHERE election_id=? AND district=? AND name=?",
            (r["eid"], r["district"], r["name"])).fetchall()
        if len(hit) != 1:  # 族名標點／空白寫法不同：同選區內漢字姓名唯一才採用
            same = [c for c, n in conn.execute(
                "SELECT candidate_id, name FROM candidates WHERE election_id=? AND district=?",
                (r["eid"], r["district"])) if cert.cjk_only(n) == cert.cjk_only(r["name"])]
            hit = [(same[0],)] if len(same) == 1 else hit
        if len(hit) != 1:
            miss.append((r["eid"], r["district"], r["name"]))
            continue
        cid = hit[0][0]
        by = int(r["birth"]) if (r["birth"] or "").strip().isdigit() else None
        val = (by, SEX.get((r["sex"] or "").strip()), (r["edu"] or "").strip() or None, r["url"])
        if cid in seen and seen[cid][:3] != val[:3]:
            raise SystemExit(f"同一候選人兩筆屬性不同：{cid} {seen[cid]} {val}")
        seen[cid] = val
    conn.execute(f"DELETE FROM candidate_attributes WHERE candidate_id IN "
                 f"(SELECT candidate_id FROM candidates WHERE election_id IN ({','.join(map(str, ELECTIONS))}))")
    conn.executemany("INSERT INTO candidate_attributes VALUES (?,?,?,?,?,?)",
                     [(cid, *v, now) for cid, v in seen.items()])
    conn.commit()
    total = conn.execute(f"SELECT COUNT(*) FROM candidates WHERE election_id IN ({','.join(map(str, ELECTIONS))})").fetchone()[0]
    print(f"寫入 {len(seen)} 人（候選人共 {total}）；對不上 {len(set(miss))} 筆")
    for m in sorted(set(miss))[:20]:
        print("  對不上：", m)


if __name__ == "__main__":
    main()
