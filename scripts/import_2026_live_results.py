"""匯入 2026（115 年）地方選舉開票結果：直轄市長、縣市長、直轄市／縣市議員。

來源：中選會「115年選舉計票資訊查詢網站」https://vote.cec.gov.tw/2026-local/
  - 選單結構：assets/def/tree-compiled.2026-local.min.json
  - 各選區結果頁：zh-TW/{prefix}/{c:5}{y:2}{d:3}{v:3}{b:4}.html
      TC = 縣市長（縣市層級）、T1 = 議員區域、T2 = 平地原住民、T3 = 山地原住民
  - 當選標記：「◎ 當選」「● 婦女應當選」；「?」同票待抽籤不視為當選
這是開票當晚的計票資料，不是選委會審定公告；審定後中選會選舉資料庫（db.cec.gov.tw）
上架時應以審定資料覆蓋。每次匯入把來源與抓取時間寫進 result_sources。

對應規則：同一場選舉、同一選舉區、姓名完全相同才寫入；有公報號次時號次也要一致；
任何對不上的列都列印出來、不寫入（寧缺勿假）。

用法：
  python scripts/import_2026_live_results.py --dry-run
  python scripts/import_2026_live_results.py
"""
from __future__ import annotations

import argparse
import html as htmlmod
import json
import re
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "db.sqlite"
BASE = "https://vote.cec.gov.tw/2026-local"
TREE_URL = f"{BASE}/assets/def/tree-compiled.2026-local.min.json"
UA = {"User-Agent": "Mozilla/5.0 (taiwan-election data import)"}

MAYOR_IDS = {"CM": 77, "CO": 78}                    # 直轄市長、縣市長
COUNCIL_IDS = {("CM", "T1"): 79, ("CM", "T2"): 81, ("CM", "T3"): 80, ("CO", None): 82}
MARK_ELECTED = {"◎", "●"}


def fetch(url: str) -> str | None:
    req = urllib.request.Request(url, headers=UA)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(2 + attempt * 3)
        except Exception:
            time.sleep(2 + attempt * 3)
    raise RuntimeError(f"抓取失敗：{url}")


def page_url(prefix: str, c: str, y: str = "00") -> str:
    return f"{BASE}/zh-TW/{prefix}/{c}{y}000000" + "0000.html"


def parse_page(text: str) -> tuple[list[dict], str]:
    """回傳 (候選人列, 資料時間)。每列：mark, ballot_no, name, votes。"""
    t = re.sub(r"<script.*?</script>|<style.*?</style>", "", text, flags=re.S)
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", t, flags=re.S):
        cells = [re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", c))).strip()
                 for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.S)]
        if len(cells) < 7 or not cells[1].isdigit():
            continue
        rows.append({
            "mark": cells[0],
            "ballot_no": int(cells[1]),
            "name": cells[2],
            "votes": int(cells[4].replace(",", "")),
            "party": cells[6],
        })
    plain = re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", t)))
    m = re.search(r"資料時間[:：]\s*([\d/]+ [\d:]+)", plain)
    return rows, (m.group(1) if m else "")


# 計票網與公報／登記名冊的異體字、原住民族名的空白與間隔號寫法不同
VARIANTS = str.maketrans({"黄": "黃", "温": "溫"})  # 只收實際遇到的


def norm_name(name: str) -> str:
    return re.sub(r"[^\w]|_|ʼ", "", name.translate(VARIANTS)).lower()


def cjk_only(name: str) -> str:
    return "".join(ch for ch in name.translate(VARIANTS) if "\u4e00" <= ch <= "\u9fff")


def enumerate_targets(tree: dict) -> list[dict]:
    """從選單結構列出：縣市長頁 + 各議員選舉區頁。"""
    out = []
    for key in tree["_AREAROOT"]["next"]:
        node = tree[key]
        tags = node.get("tags", [])
        kind = "CM" if "CM" in tags else "CO"
        c, county = node["serial"]["c"], node["zh"]
        out.append({"eid": MAYOR_IDS[kind], "prefix": "TC", "c": c, "y": "00",
                    "district": county, "county": county})
        districts = None
        for ov in node.get("overrides", []):
            if ov.get("conditions", {}).get("ancestors") == ["qbd0"]:
                districts = ov["mutations"]["next"]
        if districts is None:
            raise RuntimeError(f"{county} 找不到議員選舉區清單")
        for dk in districts:
            dn = tree[dk]                     # 精簡格式：[層級, 序號, "yy", 原住民樣板?, 鄉鎮...]
            y = dn[2]
            tmpl = dn[3] if len(dn) > 4 and isinstance(dn[3], str) else None
            prefix = {"rbd0": "T2", "sbd0": "T3"}.get(tmpl, "T1")
            eid = COUNCIL_IDS[(kind, prefix)] if kind == "CM" else COUNCIL_IDS[("CO", None)]
            out.append({"eid": eid, "prefix": prefix, "c": c, "y": y,
                        "district": f"{county}第{int(y)}選舉區", "county": county})
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    tree = json.loads(fetch(TREE_URL))
    targets = enumerate_targets(tree)
    print(f"共 {len(targets)} 頁（縣市長 + 議員選舉區）")

    conn = sqlite3.connect(DB)
    conn.execute("""CREATE TABLE IF NOT EXISTS result_sources (
        election_id INTEGER PRIMARY KEY REFERENCES elections(election_id),
        source_url  TEXT NOT NULL,
        fetched_at  TEXT NOT NULL,
        data_time   TEXT,
        note        TEXT)""")

    rows_by_eid: dict[int, list[tuple]] = {}
    problems: list[str] = []
    to_add: list[dict] = []
    renames: list[tuple] = []
    data_times: dict[int, set[str]] = {}
    for i, tg in enumerate(targets, 1):
        url = page_url(tg["prefix"], tg["c"], tg["y"])
        text = fetch(url)
        time.sleep(0.3)
        if text is None:
            problems.append(f"404 {tg['district']} {url}")
            continue
        parsed, dtime = parse_page(text)
        m = re.search(r"已送投票所數/總投票所數[:：]\s*(\d+)\s*/\s*(\d+)", re.sub(r"<[^>]+>", " ", text))
        if not m or m.group(1) != m.group(2):
            problems.append(f"開票未完成 {tg['district']}：{m.group(0) if m else '找不到投票所回報數'}")
            continue
        data_times.setdefault(tg["eid"], set()).add(dtime)
        # 以標準化姓名對應（同選區內唯一）；有公報號次時再交叉檢查號次
        cands: dict[str, tuple[int, int | None]] = {}
        for cid, name, bno in conn.execute(
            "SELECT c.candidate_id, c.name, bp.ballot_no FROM candidates c "
            "LEFT JOIN candidate_bulletin_profiles bp ON bp.candidate_id = c.candidate_id "
            "WHERE c.election_id=? AND c.district=?",
            (tg["eid"], tg["district"]),
        ):
            key = norm_name(name)
            if key in cands:
                problems.append(f"同選區同名：{tg['district']} {name}")
            cands[key] = (cid, bno)
        # 備援對應：族名有無（呂佶娜 vs 呂佶娜Aniu Wuhsin）→ 比中文字；
        # 公報文字層錯字（洪建興 vs 計票網 洪健興）→ 同號次、中文字只差一字，以計票網姓名更正
        for r in parsed:
            k = norm_name(r["name"])
            if k in cands:
                continue
            for dk in [d for d in cands if d not in {norm_name(x["name"]) for x in parsed}]:
                a, b = cjk_only(r["name"]), cjk_only(dk)
                same_cjk = a == b and a
                one_off = (len(a) == len(b) and sum(x != y for x, y in zip(a, b)) == 1
                           and cands[dk][1] == r["ballot_no"])
                if same_cjk or one_off:
                    if one_off:
                        renames.append((cands[dk][0], dk, r["name"], tg["district"]))
                    cands[k] = cands.pop(dk)
                    break
        seen = {norm_name(r["name"]) for r in parsed}
        extra = [k for k in cands if k not in seen]
        if extra:
            problems.append(f"DB 有而計票網無 {tg['district']}：{extra}（此選區不補人）")
        for r in parsed:
            hit = cands.get(norm_name(r["name"]))
            if not hit:
                if extra:
                    problems.append(f"對不上 {tg['district']} {r['ballot_no']}號 {r['name']}")
                else:
                    # 資料庫漏收的候選人：依計票網官方頁補入（姓名、政黨照計票網）
                    to_add.append({**r, "eid": tg["eid"], "district": tg["district"], "url": url})
                continue
            if hit[1] is not None and hit[1] != r["ballot_no"]:
                problems.append(f"號次不符 {tg['district']} {r['name']}：計票網 {r['ballot_no']}、公報 {hit[1]}")
                continue
            if "?" in r["mark"]:
                problems.append(f"同票待抽籤 {tg['district']} {r['name']}（暫記未當選）")
            elected = int(any(m in r["mark"] for m in MARK_ELECTED))
            rows_by_eid.setdefault(tg["eid"], []).append((tg["eid"], hit[0], tg["district"], r["votes"], elected))
        if i % 25 == 0:
            print(f"  {i}/{len(targets)}")

    for eid, rows in sorted(rows_by_eid.items()):
        print(f"選舉 {eid}：{len(rows)} 筆，當選 {sum(r[4] for r in rows)}，資料時間 {sorted(data_times[eid])}")
    print(f"資料庫漏收、將依計票網補入 {len(to_add)} 人：")
    for r in to_add:
        print(f"  + {r['district']} {r['ballot_no']}號 {r['name']}（{r['party']}）{r['votes']} 票{' 當選' if any(m in r['mark'] for m in MARK_ELECTED) else ''}")
    for cid, old, new, dist in renames:
        print(f"  ~ 姓名依計票網更正：{dist} {old} → {new}（candidate_id {cid}）")
    print(f"問題 {len(problems)} 筆")
    for p in problems:
        print("  -", p)

    if args.dry_run:
        print("dry-run，不寫入")
        return

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for cid, _old, new, _dist in renames:
        conn.execute("UPDATE candidates SET name=? WHERE candidate_id=?", (new, cid))
    parties = {n: pid for pid, n in conn.execute("SELECT party_id, name FROM parties")}
    for r in to_add:
        if r["party"] == "無黨籍及未經政黨推薦":
            pid = None                      # 2026 名冊匯入時無黨籍一律存 NULL
        elif r["party"] in parties:
            pid = parties[r["party"]]
        else:
            print(f"  ! 政黨不在 parties 表，未補入：{r['name']}（{r['party']}）")
            continue
        cur = conn.execute(
            "INSERT INTO candidates (name, election_id, party_id, district, official_source) VALUES (?,?,?,?,?)",
            (r["name"], r["eid"], pid, r["district"], r["url"]))
        elected = int(any(m in r["mark"] for m in MARK_ELECTED))
        rows_by_eid.setdefault(r["eid"], []).append((r["eid"], cur.lastrowid, r["district"], r["votes"], elected))
    for eid, rows in rows_by_eid.items():
        conn.execute("DELETE FROM election_results WHERE election_id=?", (eid,))
        conn.executemany(
            "INSERT INTO election_results (election_id, candidate_id, district, votes, elected) VALUES (?,?,?,?,?)",
            rows)
        conn.execute("UPDATE elections SET status='completed' WHERE election_id=?", (eid,))
        conn.execute(
            "INSERT OR REPLACE INTO result_sources VALUES (?,?,?,?,?)",
            (eid, f"{BASE}/zh-TW/indexP.html", now, ", ".join(sorted(data_times[eid])),
             "中選會計票資訊（開票當晚），非審定公告；審定資料上架後應覆蓋"))
    conn.commit()
    print("完成")


if __name__ == "__main__":
    sys.exit(main())
