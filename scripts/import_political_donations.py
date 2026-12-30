"""2022（111 年）地方選舉擬參選人政治獻金會計報告書匯入（idempotent，可重跑）。

資料來源：監察院「政治獻金公開查閱平臺」https://ardata.cy.gov.tw ，
經政府資料開放平臺發布（政府資料開放授權條款第 1 版）：
  160189  111年直轄市市長選舉政治獻金會計報告書(首次申報)
  160190  111年縣(市)長選舉政治獻金會計報告書(首次申報)
  160188  111年直轄市議員選舉政治獻金會計報告書(首次申報)
  160187  111年縣(市)議員選舉政治獻金會計報告書(首次申報)
每個資料集頁面列出各縣市的 zip 下載連結（ardata.cy.gov.tw/api/v1/Search/download?...），
zip 內含收支結算表、收入明細、支出明細三個 CSV。

收錄範圍：
  political_donation_reports  收支結算表每位擬參選人一列（收入分類、支出分類、結存），照申報表數字。
  political_donation_donors   收入明細中「營利事業／人民團體／政黨」捐贈，依捐贈者彙總。
不收：個人捐贈者姓名、身分證、地址、電話（平臺已遮蔽，但本站一律不轉錄私人）；支出明細。

對應候選人：同一場 2022 選舉、同縣市、姓名（只取漢字）完全相同且只有一人 → candidate_id；
其餘（多為申報了但未登記參選的擬參選人）candidate_id 留空。

用法：python scripts/import_political_donations.py [--no-download]
"""
import argparse
import csv
import datetime as dt
import html
import io
import re
import sqlite3
import time
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qs, urlparse

DB = "data/db.sqlite"
DL = Path("data/downloads/donations")
UA = {"User-Agent": "Mozilla/5.0 (taiwan-election open-data importer)"}
DATASETS = {
    160189: ("直轄市長", [49]),
    160190: ("縣（市）長", [49, 68]),
    160188: ("直轄市議員", [93, 94, 95]),
    160187: ("縣（市）議員", [96]),
}
INCOME = ["個人捐贈收入", "營利事業捐贈收入", "政黨捐贈收入", "人民團體捐贈收入", "匿名捐贈收入", "其他收入"]
EXPENSE = ["人事費用支出", "宣傳支出", "租用宣傳車輛支出", "租用競選辦事處支出", "集會支出",
           "交通旅運支出", "雜支支出", "返還捐贈支出", "繳庫支出", "公共關係費用支出"]
COLS = {  # 收支結算表欄名 → DB 欄名
    "個人捐贈收入": "inc_individual", "營利事業捐贈收入": "inc_business", "政黨捐贈收入": "inc_party",
    "人民團體捐贈收入": "inc_civic_group", "匿名捐贈收入": "inc_anonymous", "其他收入": "inc_other",
    "收入小計": "income_total",
    "人事費用支出": "exp_personnel", "宣傳支出": "exp_publicity", "租用宣傳車輛支出": "exp_vehicle",
    "租用競選辦事處支出": "exp_office", "集會支出": "exp_rally", "交通旅運支出": "exp_travel",
    "雜支支出": "exp_misc", "返還捐贈支出": "exp_refund", "繳庫支出": "exp_treasury",
    "公共關係費用支出": "exp_pr", "支出小計": "expense_total", "餘額": "balance",
}
DONOR_KIND = {"營利事業捐贈收入": "business", "人民團體捐贈收入": "civic_group", "政黨捐贈收入": "party"}

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS political_donation_reports (
    report_id     INTEGER PRIMARY KEY,
    candidate_id  INTEGER REFERENCES candidates(candidate_id),
    name          TEXT NOT NULL,        -- 申報表上的擬參選人姓名
    office        TEXT NOT NULL,        -- 直轄市長／縣（市）長／直轄市議員／縣（市）議員
    election_name TEXT NOT NULL,        -- 申報表上的選舉名稱，例「111年臺北市議員選舉」
    county        TEXT NOT NULL,
    {", ".join(f"{c} REAL" for c in COLS.values())},
    settled_on    TEXT,                 -- 結算日期（民國 yyymmdd 原樣）
    filed_on      TEXT,                 -- 申報日期
    corrected_on  TEXT,                 -- 更正日期
    source_url    TEXT NOT NULL,        -- zip 下載網址
    dataset_url   TEXT NOT NULL,
    fetched_at    TEXT NOT NULL,
    UNIQUE (election_name, name)
);
CREATE INDEX IF NOT EXISTS idx_pdr_cand ON political_donation_reports(candidate_id);
CREATE TABLE IF NOT EXISTS political_donation_donors (
    report_id   INTEGER NOT NULL REFERENCES political_donation_reports(report_id),
    kind        TEXT NOT NULL,          -- business / civic_group / party
    donor_name  TEXT NOT NULL,
    donor_tax_id TEXT,                  -- 統一編號（營利事業／團體，公開資訊）
    amount      REAL NOT NULL,          -- 合計金額（元）
    n_tx        INTEGER NOT NULL,       -- 筆數
    PRIMARY KEY (report_id, kind, donor_name, donor_tax_id)
);
"""


def han(s: str) -> str:
    return "".join(ch for ch in s if "\u4e00" <= ch <= "\u9fff")


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def zip_links(dataset_id: int) -> list[str]:
    page = fetch(f"https://data.gov.tw/dataset/{dataset_id}").decode("utf-8")
    urls = re.findall(r'https://ardata\.cy\.gov\.tw/api/v1/Search/download\?[^"<> ]+', page)
    out = []
    for u in urls:
        u = html.unescape(u)
        if u not in out:
            out.append(u)
    return out


def num(v: str) -> float | None:
    v = (v or "").strip().replace(",", "")
    return float(v) if v else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-download", action="store_true", help="只用 data/downloads/donations 已有的 zip")
    args = ap.parse_args()
    DL.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    now = dt.datetime.now().isoformat(timespec="seconds")

    # 候選人對照：(election 群組, 縣市, 漢字姓名) → [candidate_id]
    cand_index: dict[tuple, list[int]] = defaultdict(list)
    for office, eids in DATASETS.values():
        for r in conn.execute(f"""
            SELECT c.candidate_id, c.name,
                   COALESCE(NULLIF(c.district, ''),
                            (SELECT er.district FROM election_results er
                              WHERE er.candidate_id = c.candidate_id LIMIT 1)) AS district
            FROM candidates c WHERE c.election_id IN ({",".join(map(str, eids))})"""):
            county = re.split(r"第", r["district"] or "")[0]
            key = (office, county, han(r["name"]))
            if r["candidate_id"] not in cand_index[key]:
                cand_index[key].append(r["candidate_id"])

    conn.execute("DELETE FROM political_donation_donors")
    conn.execute("DELETE FROM political_donation_reports")
    n_rep = n_match = n_donor = 0
    for ds, (office, _) in DATASETS.items():
        dataset_url = f"https://data.gov.tw/dataset/{ds}"
        links = zip_links(ds) if not args.no_download else []
        if args.no_download:
            links = [p.read_text().strip() for p in sorted(DL.glob(f"{ds}_*.url"))]
        for url in links:
            q = parse_qs(urlparse(url).query)
            area = q.get("ElectionArea", [""])[0]
            zpath = DL / f"{ds}_{area}.zip"
            if not zpath.exists():
                zpath.write_bytes(fetch(url))
                (DL / f"{ds}_{area}.url").write_text(url)
                time.sleep(1)
            z = zipfile.ZipFile(zpath)
            names = z.namelist()

            def read(prefix):
                fn = next(n for n in names if n.startswith(prefix))
                return list(csv.DictReader(io.TextIOWrapper(z.open(fn), encoding="utf-8-sig")))

            summary = read("election_incomes")
            incomes = read("incomes")
            ids = {}
            for s in summary:
                if s["申報序號"] != "首次申報":
                    continue
                county = area
                key = (office, county, han(s["擬參選人"]))
                cid = cand_index.get(key, [])
                cid = cid[0] if len(cid) == 1 else None
                n_match += cid is not None
                cur = conn.execute(
                    f"""INSERT INTO political_donation_reports
                        (candidate_id, name, office, election_name, county, {", ".join(COLS.values())},
                         settled_on, filed_on, corrected_on, source_url, dataset_url, fetched_at)
                        VALUES (?,?,?,?,?,{",".join("?" * len(COLS))},?,?,?,?,?,?)""",
                    (cid, s["擬參選人"], office, s["選舉名稱"], county,
                     *[num(s[k]) for k in COLS], s["結算日期"] or None, s["申報日期"] or None,
                     s["更正日期"] or None, url, dataset_url, now))
                ids[(s["選舉名稱"], s["擬參選人"])] = cur.lastrowid
                n_rep += 1
            agg: dict[tuple, list] = {}
            for r in incomes:
                kind = DONOR_KIND.get(r["收支科目"])
                rid = ids.get((r["選舉名稱"], r["擬參選人／政黨"]))
                if not kind or rid is None:
                    continue
                k = (rid, kind, r["捐贈者／支出對象"].strip(), r["身分證／統一編號"].strip() or None)
                a = agg.setdefault(k, [0.0, 0])
                a[0] += num(r["收入金額"]) or 0
                a[1] += 1
            for (rid, kind, nm, tax), (amt, n) in agg.items():
                conn.execute("INSERT INTO political_donation_donors VALUES (?,?,?,?,?,?)",
                             (rid, kind, nm, tax, amt, n))
                n_donor += 1
            print(f"{office} {area}: {len(ids)} 份")
    conn.commit()
    print(f"共 {n_rep} 份結算表，對應到候選人 {n_match} 份；團體捐贈者 {n_donor} 筆")


if __name__ == "__main__":
    main()
