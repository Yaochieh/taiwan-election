"""匯入 2026（115 年）村里長開票結果。

來源：中選會「115年選舉計票資訊查詢網站」https://vote.cec.gov.tw/2026-local/
  每個村里一頁：zh-TW/TV/{c:5}00{d:3}{v:3}0000.html（c/d/v 取自選單結構 tree-compiled JSON）
  當選標記「◎」；「?」同票待抽籤、「＜」未達最低當選票數 → 不算當選。
抓過的頁面快取在 data/downloads/2026-local/TV/（不進 git），中斷後重跑不會重抓。

對應：同村里內以標準化姓名（去空白／符號、黄→黃 等）對應；再退一步比中文字。
  - 同村里一對一、中文只差一字 → 名冊抽錯字，以計票網更正（差更多不斷定同一人）
  - 其餘計票網有、名冊沒有 → 依計票網補入候選人（official_source＝該頁網址）
  - 名冊有、計票網沒有 → 登記後退選或未審定通過，不寫得票、列入報表（不刪候選人）
  - 計票網用私用區碼（造字，U+F0000 起）印罕用字：比對時當萬用字元，不拿來改名冊姓名
  - 少數村里頁到開票後仍是系統測試資料（「○零一」、資料時間早於投票日）→ 跳過，不寫得票
這是開票當晚的計票資料，不是審定公告（result_sources 有記錄）。

用法：
  python scripts/import_2026_village_results.py --county 新竹市 --dry-run   # 試跑一個縣市
  python scripts/import_2026_village_results.py                             # 全國
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_2026_live_results import (  # noqa: E402
    BASE, DB, ROOT, TREE_URL, cjk_only, fetch, norm_name, parse_page,
)

EID = 92
CACHE = ROOT / "data" / "downloads" / "2026-local" / "TV"
DELAY = 0.5
VOTE_DAY = "11/28"
# 村里名的造字：臺南市安南區「塭南里」「公塭里」（選單英文名 Wennan / Gongwen 佐證）
VILLAGE_PUA = str.maketrans({"\U000fb56f": "塭"})


def rare(ch: str) -> bool:
    o = ord(ch)
    return 0xE000 <= o <= 0xF8FF or o >= 0xF0000 or 0x9FC0 <= o <= 0x9FFF


def wildcard_match(ballot: str, reg: str) -> bool:
    """計票網姓名含造字：其餘字元相同、長度相同就算同一人。"""
    a, b = re.sub(r"\s", "", ballot), re.sub(r"\s", "", reg)
    return (len(a) == len(b) and any(rare(c) for c in a)
            and all(rare(p) or p == q for p, q in zip(a, b)))


def villages(tree: dict, only: str | None):
    for ck in tree["_AREAROOT"]["next"]:
        cn = tree[ck]
        county, c = cn["zh"], cn["serial"]["c"]
        if only and county != only:
            continue
        for tk in cn["next"]:
            tn = tree[tk]                       # [層級, d, 鄉鎮名, 英文, [村里...], 覆寫?]
            d, town = tn[1], tn[2]
            vlist = next(x for x in tn if isinstance(x, list) and x and isinstance(x[0], str))
            for vk in vlist:
                vn = tree[vk]                   # [層級, v, 村里名, 英文]
                vname = vn[2].translate(VILLAGE_PUA)
                yield {"county": county, "town": town, "village": vname,
                       "district": f"{county}{town}{vname}",
                       "path": f"TV/{c}00{d}{vn[1]}0000.html"}


def get_page(path: str) -> str | None:
    f = CACHE / path.replace("/", "_")
    if f.exists():
        return f.read_text(encoding="utf-8")
    text = fetch(f"{BASE}/zh-TW/{path}")
    time.sleep(DELAY)
    if text is not None:
        f.write_text(text, encoding="utf-8")
    return text


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--county")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)

    tree = json.loads(fetch(TREE_URL))
    targets = list(villages(tree, args.county))
    print(f"共 {len(targets)} 個村里")

    conn = sqlite3.connect(DB)
    db_by_district: dict[str, list[tuple[int, str]]] = {}
    for cid, name, dist in conn.execute(
            "SELECT candidate_id, name, district FROM candidates WHERE election_id=?", (EID,)):
        db_by_district.setdefault(dist, []).append((cid, name))

    results, to_add, not_on_ballot, problems, renames = [], [], [], [], []
    data_times: set[str] = set()
    for i, tg in enumerate(targets, 1):
        text = get_page(tg["path"])
        if text is None:
            problems.append(f"404 {tg['district']} {tg['path']}")
            continue
        m = re.search(r"已送投票所數/總投票所數[:：]\s*(\d+)\s*/\s*(\d+)", re.sub(r"<[^>]+>", " ", text))
        if not m or m.group(1) != m.group(2):
            problems.append(f"開票未完成 {tg['district']}")
            continue
        parsed, dtime = parse_page(text)
        parsed = [r for r in parsed if r["name"]]   # 空號（登記後撤銷）
        if dtime[:5] < VOTE_DAY:
            problems.append(f"計票網仍是測試資料（{dtime}）{tg['district']}：{'、'.join(r['name'] for r in parsed)}")
            continue
        data_times.add(dtime)
        db = {norm_name(n): cid for cid, n in db_by_district.get(tg["district"], [])}
        db_cjk = {}
        for cid, n in db_by_district.get(tg["district"], []):
            db_cjk.setdefault(cjk_only(n), []).append(cid)
        used = set()
        pending = []
        for r in parsed:
            cid = db.get(norm_name(r["name"]))
            if cid is None:
                cands = db_cjk.get(cjk_only(r["name"]), [])
                cid = cands[0] if len(cands) == 1 else None
            elected = int("◎" in r["mark"])
            if "?" in r["mark"]:
                problems.append(f"同票待抽籤 {tg['district']} {r['name']}（暫記未當選）")
            if cid is None:
                pending.append({**r, "district": tg["district"],
                                "url": f"{BASE}/zh-TW/{tg['path']}", "elected": elected})
            elif cid in used:
                problems.append(f"同村里重複對應 {tg['district']} {r['name']}")
            else:
                used.add(cid)
                results.append((EID, cid, tg["district"], r["votes"], elected))
        left = [(cid, n) for cid, n in db_by_district.get(tg["district"], []) if cid not in used]
        for r in list(pending):
            hit = [(cid, n) for cid, n in left if wildcard_match(r["name"], n)]
            if len(hit) == 1:
                pending.remove(r)
                left.remove(hit[0])
                results.append((EID, hit[0][0], tg["district"], r["votes"], r["elected"]))
        def one_off(x: str, y: str) -> bool:
            a, b = cjk_only(x), cjk_only(y)
            return (len(a) == len(b) > 0 and sum(p != q for p, q in zip(a, b)) == 1
                    and not any(rare(c) for c in x))

        if len(pending) == 1 and len(left) == 1 and one_off(pending[0]["name"], left[0][1]):
            # 同村里一對一、中文只差一字＝名冊（PDF 文字層）抽錯字，以計票網更正；
            # 差兩字以上不能斷定同一人：保留名冊原名、另依計票網補入
            r, (cid, old) = pending[0], left[0]
            renames.append((cid, old, r["name"], tg["district"]))
            results.append((EID, cid, tg["district"], r["votes"], r["elected"]))
            pending, left = [], []
        to_add.extend(pending)
        not_on_ballot.extend(f"{tg['district']} {n}" for _cid, n in left)
        if i % 500 == 0:
            print(f"  {i}/{len(targets)}", flush=True)

    known = {tg["district"] for tg in targets}
    orphan = [d for d in db_by_district if d not in known
              and (not args.county or d.startswith(args.county))]
    won = sum(r[4] for r in results) + sum(r["elected"] for r in to_add)
    print(f"得票 {len(results)} 筆（對應名冊）＋ 補入 {len(to_add)} 人；當選 {won}；資料時間 {sorted(data_times)}")
    print(f"名冊有、選票上沒有（退選／未審定）{len(not_on_ballot)} 人")
    for x in not_on_ballot[:15]:
        print("  -", x)
    print(f"補入（名冊沒有、選票上有）{len(to_add)} 人")
    for r in to_add[:15]:
        print(f"  + {r['district']} {r['name']}（{r['party']}）")
    print(f"姓名依計票網更正 {len(renames)} 人")
    for _cid, old, new, dist in renames[:40]:
        print(f"  ~ {dist} {old} → {new}")
    print(f"名冊村里名對不到計票網村里 {len(orphan)} 個：{orphan[:10]}")
    print(f"問題 {len(problems)} 筆")
    for p in problems[:30]:
        print("  !", p)

    if args.dry_run:
        print("dry-run，不寫入")
        return
    if args.county:
        sys.exit("只能全國一次寫入（避免部分縣市覆蓋），請拿掉 --county")

    parties = {n: pid for pid, n in conn.execute("SELECT party_id, name FROM parties")}
    conn.execute("DELETE FROM election_results WHERE election_id=?", (EID,))
    for cid, _old, new, _dist in renames:
        conn.execute("UPDATE candidates SET name=? WHERE candidate_id=?", (new, cid))
    for r in to_add:
        if r["party"] == "無黨籍及未經政黨推薦":
            pid = None
        elif r["party"] in parties:
            pid = parties[r["party"]]
        else:
            problems.append(f"政黨不在 parties 表，未補入：{r['district']} {r['name']}（{r['party']}）")
            continue
        cur = conn.execute(
            "INSERT INTO candidates (name, election_id, party_id, district, official_source) VALUES (?,?,?,?,?)",
            (r["name"], EID, pid, r["district"], r["url"]))
        results.append((EID, cur.lastrowid, r["district"], r["votes"], r["elected"]))
    conn.executemany(
        "INSERT INTO election_results (election_id, candidate_id, district, votes, elected) VALUES (?,?,?,?,?)",
        results)
    conn.execute("UPDATE elections SET status='completed' WHERE election_id=?", (EID,))
    conn.execute(
        "INSERT OR REPLACE INTO result_sources VALUES (?,?,?,?,?)",
        (EID, f"{BASE}/zh-TW/indexP.html", datetime.now(timezone.utc).isoformat(timespec="seconds"),
         ", ".join(sorted(data_times)),
         "中選會計票資訊（開票當晚），非審定公告；名冊上登記後退選者無得票列"))
    conn.commit()
    print("完成", *problems[-5:], sep="\n")


if __name__ == "__main__":
    main()
