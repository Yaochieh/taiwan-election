"""2026 地方選舉候選人財產申報：官方 PDF 索引匯入（idempotent，可重跑）。

資料來源：中選會「公職候選人財產申報公告」（115/10/16 公告）
  查詢頁  https://pdps-dec.cec.gov.tw/release/formal/QueryPage.html
  清單    https://pdps-dec.cec.gov.tw/release/formal/gridData.js   （const gridVal = [...]）
  PDF     https://pdps-dec.cec.gov.tw/release/formal/files/{SEQNO}.pdf
入口見中選會選舉專區 https://info.cec.gov.tw/vote2026/article/?id=M0082

本腳本只建「誰有申報、PDF 在哪」的索引，不讀 PDF 內容（PDF 是掃描影像）。
金額等內容日後若要做，須雙通道 OCR 對得上才收（見 CLAUDE.md 鐵律 14）。

不收的欄位：收件編號（Receive_NO）。2026-10 該網站曾因背景檔夾帶身分證字號被揭露，
本專案只取顯示在查詢表上的欄位，且只取申報人姓名，不碰 PDF 內的配偶／子女資料。

對應候選人：
  1. 姓名（只取漢字，去掉族語拼音與分隔符）＋選舉種類＋選舉區完全相同 → 對應
  2. 同選舉區只差一個字、且該區只有一位候選人符合 → 對應並標 name_variant=1
     （異體字或一方筆誤，例：戴瑋姍／戴瑋姗、劉詳撙／劉詳樽）
  3. 其餘不對應（多為登記後未列入正式名單），candidate_id 留空
"""
import argparse
import datetime as dt
import json
import re
import sqlite3
import urllib.request

DB = "data/db.sqlite"
BASE = "https://pdps-dec.cec.gov.tw/release/formal"
GRID_URL = f"{BASE}/gridData.js"
QUERY_PAGE = f"{BASE}/QueryPage.html"
# 同一人多份申報時，人工核定的完整版 decl_id（另一份只是部分更正頁）
LATEST_OVERRIDE = {
    2561,  # 洪麗華（臺中市長）：3346 是本份第 3、5、6、7、16 頁的更正頁
    # 臺中市議員：後一份只有 1–2 頁，是前一份的更正頁（2026-12-21 逐份目視）
    2519,  # 楊典忠：3423 是存款明細一頁
    2590,  # 楊啓邦：3265 是第 19 頁
    2603,  # 劉芩妤：3282 是土地、建物頁
    2324,  # 江和樹：3283 是第 1 頁
    2518,  # 曾咨耀：3347 是第 3、6 頁
    2596,  # 邱愛珊：3453 是第 2、3 頁
    2589,  # 吳呈賢：3469 是第 3 頁
    2391,  # 賴朝國：3270 是第 6 頁
    # 落選議員：後一份是前一份的更正頁或附件（2026-12-28 逐份目視）
    2088,  # 許昭興：3482 是存款節重填 6 頁（補一）
    3279,  # 曹天民：3280 是土地明細 2 頁
    3049,  # 張銘祐：3484 是第 1 頁與事業投資頁（事業投資 0 元更正為 4,500,000 元）
    2742,  # 邱如平：2743 是第一銀行信託財產清單（申報監察院附件），不是申報表
    2557,  # 張書華：3345 是第 7–9 頁等 5 頁更正頁，3424 是 1 頁
    2536,  # 蔡佩珊：3350 是第 9 頁（其他有價證券、珠寶古董字畫）
    2558,  # 黃朝淵：3272 是第 15 頁債務明細
    2356,  # 張烱春：3352 是債務頁
    3471,  # 洪英雄：3472 是第 12 頁（保險、虛擬資產）補正申報
}

ELECT_TYPE_TO_EIDS = {"5": (77,), "6": (78,), "7": (79, 80, 81), "8": (82,)}


def han(s: str) -> str:
    return re.sub(r"[^㐀-鿿\U00020000-\U0002ffff]", "", s)


def fetch_grid():
    req = urllib.request.Request(GRID_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        s = r.read().decode("utf-8-sig")
    return json.loads(s[s.index("["): s.rindex("]") + 1])


def ensure_schema(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS asset_declarations (
        decl_id        INTEGER PRIMARY KEY,   -- 中選會申報序號 SEQNO（PDF 檔名）
        candidate_id   INTEGER REFERENCES candidates(candidate_id),
        name           TEXT NOT NULL,         -- 申報表上的姓名（中選會寫法）
        election_type  TEXT NOT NULL,         -- 直轄市長／縣（市）長／直轄市議員／縣（市）議員
        district       TEXT NOT NULL,
        party          TEXT,
        correction_no  INTEGER NOT NULL DEFAULT 0,  -- 更正次數
        is_latest      INTEGER NOT NULL DEFAULT 1,  -- 同一人多份時，更正次數最高者為 1
        name_variant   INTEGER NOT NULL DEFAULT 0,  -- 1＝與候選人名冊差一字（異體字／筆誤）
        pdf_url        TEXT NOT NULL,
        source_url     TEXT NOT NULL,
        announced_at   TEXT NOT NULL,         -- 中選會公告日
        fetched_at     TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_asset_decl_cand ON asset_declarations(candidate_id);
    """)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    grid = fetch_grid()
    conn = sqlite3.connect(DB)
    by_district: dict[tuple, list[tuple[int, str]]] = {}
    for cid, name, eid, dist in conn.execute(
            "SELECT candidate_id, name, election_id, district FROM candidates "
            "WHERE election_id BETWEEN 77 AND 82"):
        by_district.setdefault((eid, dist), []).append((cid, name))

    rows, stats = [], {"exact": 0, "variant": 0, "none": 0}
    unmatched = []
    for r in grid:
        pool = [c for e in ELECT_TYPE_TO_EIDS[r["ElectType"]] for c in by_district.get((e, r["Dist_NM"]), [])]
        target = han(r["NAME"])
        exact = [cid for cid, n in pool if han(n) == target]
        cid, variant = None, 0
        if len(exact) == 1:
            cid = exact[0]
            stats["exact"] += 1
        else:
            near = [c for c, n in pool if len(han(n)) == len(target)
                    and sum(a != b for a, b in zip(han(n), target)) == 1]
            if not exact and len(near) == 1:
                cid, variant = near[0], 1
                stats["variant"] += 1
            else:
                stats["none"] += 1
                unmatched.append(f"{r['NAME']}（{r['ElectType_NM']} {r['Dist_NM']}）")
        rows.append(dict(
            decl_id=int(r["SEQNO"]), candidate_id=cid, name=r["NAME"],
            election_type=r["ElectType_NM"], district=r["Dist_NM"], party=r["Party_NM"] or None,
            correction_no=int(r["UpApplyFlag"] or 0), name_variant=variant,
            pdf_url=f"{BASE}/files/{int(r['SEQNO'])}.pdf", source_url=QUERY_PAGE,
            announced_at="2026-10-16", fetched_at=dt.date.today().isoformat()))

    # 同一人（同姓名＋選舉區）多份：更正次數最高者為最新
    best: dict[tuple, int] = {}
    for x in rows:
        k = (x["name"], x["district"])
        if k not in best or x["correction_no"] > rows[best[k]]["correction_no"] or (
                x["correction_no"] == rows[best[k]]["correction_no"] and x["decl_id"] > rows[best[k]]["decl_id"]):
            best[k] = rows.index(x)
    # 人工核定：同更正次數時「編號較大」不一定是完整版（例：3346 只是 2561 的 5 張更正頁）
    for i, x in enumerate(rows):
        if x["decl_id"] in LATEST_OVERRIDE:
            best[(x["name"], x["district"])] = i
    for i, x in enumerate(rows):
        x["is_latest"] = 1 if best[(x["name"], x["district"])] == i else 0

    print(f"申報 {len(rows)} 份：完全對應 {stats['exact']}、異體字對應 {stats['variant']}、未對應 {stats['none']}")
    print("未對應：", "、".join(unmatched))
    if args.dry_run:
        return
    ensure_schema(conn)
    conn.execute("DELETE FROM asset_declarations")
    cols = list(rows[0].keys())
    conn.executemany(
        f"INSERT INTO asset_declarations ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
        [[x[c] for c in cols] for x in rows])
    conn.commit()
    print("已寫入")


if __name__ == "__main__":
    main()
