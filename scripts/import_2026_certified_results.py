"""以中選會審定資料覆蓋 2026（115 年）地方選舉開票結果。

開票當晚的計票網數字（import_2026_live_results.py／import_2026_village_results.py）
不是審定公告。中選會選舉資料庫 db.cec.gov.tw 上架審定資料後，用本腳本整批改寫：
  直轄市長 77、縣市長 78、直轄市議員 79／平地原住民 81／山地原住民 80、縣市議員 82、村里長 92

來源（靜態 JSON，可重跑；抓過的檔快取在 data/downloads/2026-certified/，不進 git）：
  清單  https://db.cec.gov.tw/static/elections/list/ELC_{C1,C2,T1,T2,V0}.json
  得票  /static/elections/data/tickets/ELC/{subj}/{leg}/{theme}/C/00_000_00_000_0000.json  （首長、議員）
        /static/elections/data/tickets/ELC/V0/00/{theme}/L/{prv}_{city}_00_000_0000.json      （村里長，每縣市一檔）
  地名  /static/elections/data/areas/ELC/V0/00/{theme}/{C|D}/....json
  當選  is_victor：「*」當選、「!」婦女優先當選、「?」同票待抽籤（不算當選）
        ——圖例取自 db.cec.gov.tw 前端「＊：當選／！：婦女優先當選／？：同票待抽籤」
  抽籤  審定 JSON 對同票者只標「?」，抽籤後不一定改。LOTTERY 記各縣市選委會「當選人名單公告」
        （115-12-04）裡的抽籤當選人，比對時把該選區的「?」改成當選；JSON 已改標「*」就以 JSON 為準。
  造字  村里名用私用區碼（U+E000 起）、姓名用「@95A2@」這種佔位碼 → 比對時當萬用字元，
        不拿來改 DB 姓名；村里名萬用比對有多個候選時，選候選人姓名全對得上的那個

對應規則（與計票網匯入相同，寧缺勿假）：
  同一場選舉、同一選區，標準化姓名相同才對應；退一步比中文字；造字當萬用字元；
  選區內一對一、中文只差一字 → 以審定資料更正姓名。
  審定有、DB 沒有的候選人 → 依審定資料補入（official_source 記 JSON 網址）。
  DB 有、審定沒有 → 不寫得票、列入報表（不刪候選人）。
  任何一場有「對不上的選區」就整場不寫。

用法：
  python scripts/import_2026_certified_results.py --dry-run
  python scripts/import_2026_certified_results.py
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_2026_live_results import DB, ROOT, cjk_only, norm_name  # noqa: E402
from import_2026_village_results import VILLAGE_PUA, rare, wildcard_match  # noqa: E402

SITE = "https://db.cec.gov.tw"
STATIC = f"{SITE}/static/elections"
CACHE = ROOT / "data" / "downloads" / "2026-certified"
UA = {"User-Agent": "Mozilla/5.0 (taiwan-election data import)"}
NATION = "00_000_00_000_0000"

# (subject, legislator_type) → election_id；縣市議員三類都在 82
EIDS = {("C1", "00"): 77, ("C2", "00"): 78,
        ("T1", "T1"): 79, ("T1", "T2"): 81, ("T1", "T3"): 80,
        ("T2", "T1"): 82, ("T2", "T2"): 82, ("T2", "T3"): 82,
        ("V0", "00"): 92}


# 同票抽籤當選人：選區 → (當選人, 官方當選人名單公告)。審定 JSON 標「?」時採用。
# 每筆都對過公告 PDF（文字層＋影像 OCR 或目視），只收官方公告，不收新聞。
_ANN = "https://web.cec.gov.tw/{}/article/{}"
LOTTERY = {
    "桃園市中壢區三民里": ("葉瀚婷", _ANN.format("tyec", 66487)),   # 另見抽籤新聞稿 tyec/article/66448
    "桃園市大園區和平里": ("劉鈺貞", _ANN.format("tyec", 66487)),
    "新北市雙溪區外柑里": ("江阿城", _ANN.format("tpcec", 66562)),
    "新竹縣竹東鎮上坪里": ("羅紹華", _ANN.format("hccec", 66506)),
    "宜蘭縣員山鄉湖西村": ("李啓明", _ANN.format("ilec", 66503)),
    "彰化縣永靖鄉福興村": ("江坤沛", _ANN.format("chec", 66557)),
    "南投縣鹿谷鄉竹豐村": ("陳達學", _ANN.format("ntec", 66533)),
    "屏東縣萬丹鄉興全村": ("陳文聰", _ANN.format("ptec", 66566)),
    "澎湖縣湖西鄉太武村": ("鄭秀娟", _ANN.format("phec", 66536)),
}


def apply_lottery(rows: list[dict]) -> None:
    """同票「?」依 LOTTERY 改當選；LOTTERY 的選區或姓名對不上同票者就中止。"""
    for dist, (winner, _url) in LOTTERY.items():
        rs = [r for r in rows if r["eid"] == 92 and r["district"] == dist]
        tied = [r for r in rs if r["tie"]]
        if not tied:
            if not any(r["name"] == winner and r["elected"] for r in rs):
                sys.exit(f"抽籤表 {dist} {winner}：審定資料既無同票、當選人也不是他")
            continue
        if winner not in [r["name"] for r in tied]:
            sys.exit(f"抽籤表 {dist} {winner} 不在同票者 {[r['name'] for r in tied]}")
        for r in tied:
            r["tie"] = False
            r["elected"] = int(r["name"] == winner)


def get(path: str):
    f = CACHE / path.strip("/").replace("/", "_")
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    req = urllib.request.Request(f"{STATIC}/{path}", headers=UA)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                text = r.read().decode("utf-8")
            break
        except Exception:
            if attempt == 2:
                raise
            time.sleep(3 + attempt * 3)
    time.sleep(0.3)
    f.write_text(text, encoding="utf-8")
    return json.loads(text)


def themes():
    out = []
    for subj in ("C1", "C2", "T1", "T2", "V0"):
        def walk(x):
            if isinstance(x, list):
                for y in x:
                    yield from walk(y)
            elif isinstance(x, dict):
                if x.get("session") == 115 and x.get("theme_id") and x.get("vote_date") == "2026-11-28":
                    yield x
                for v in x.values():
                    if isinstance(v, (list, dict)):
                        yield from walk(v)
        for t in walk(get(f"list/ELC_{subj}.json")):
            if not t.get("has_data"):
                sys.exit(f"{t['theme_name']}{t.get('legislator_desc') or ''} 尚無審定資料")
            out.append(t)
    return out


def certified_rows():
    """回傳 [{eid, district, name, votes, elected, party, url}]"""
    rows = []
    for t in themes():
        subj, leg, tid = t["subject_id"], t["legislator_type_id"], t["theme_id"]
        eid = EIDS[(subj, leg)]
        base = f"data/tickets/ELC/{subj}/{leg}/{tid}"
        if subj != "V0":
            path = f"{base}/C/{NATION}.json"
            for r in get(path)[NATION]:
                if subj in ("C1", "C2"):
                    district = r["area_name"]
                else:
                    district = f"{r['area_name']}第{int(r['ori_area_code'])}選舉區"
                rows.append(_row(eid, district, r, path))
            continue
        counties = get(f"data/areas/ELC/V0/00/{tid}/C/{NATION}.json")[NATION]
        for c in counties:
            code = f"{c['prv_code']}_{c['city_code']}_00_000_0000"
            towns = {d["dept_code"]: d["area_name"]
                     for d in get(f"data/areas/ELC/V0/00/{tid}/D/{code}.json")[code]}
            path = f"{base}/L/{code}.json"
            for _k, lis in get(path).items():
                for r in lis:
                    li = r["area_name"].translate(VILLAGE_PUA)
                    rows.append(_row(eid, f"{c['area_name']}{towns[r['dept_code']]}{li}", r, path))
    return rows


PLACEHOLDER = re.compile(r"@[0-9A-Fa-f]{4}@")


def _row(eid, district, r, path):
    name = PLACEHOLDER.sub("\ue000", (r["cand_name"] or "").strip())
    return {"eid": eid, "district": district, "name": name, "tie": r["is_victor"] == "?",
            "votes": int(r["ticket_num"]), "elected": int(r["is_victor"] in ("*", "!")),
            "party": r["party_name"], "url": f"{STATIC}/{path}"}


def district_match(cert: str, names: list[str], db_c: dict) -> str | None:
    if cert in db_c:
        return cert
    if not any(rare(ch) for ch in cert):
        return None
    hit = [d for d in db_c if len(d) == len(cert)
           and all(rare(p) or p == q for p, q in zip(cert, d))]
    if len(hit) > 1:
        def all_names(d):
            have = {norm_name(n) for _c, n in db_c[d]}
            return all(norm_name(n) in have or any(wildcard_match(n, x) for _c, x in db_c[d]) for n in names)
        hit = [d for d in hit if all_names(d)]
    return hit[0] if len(hit) == 1 else None


def one_off(x: str, y: str) -> bool:
    a, b = cjk_only(x), cjk_only(y)
    return (len(a) == len(b) > 0 and sum(p != q for p, q in zip(a, b)) == 1
            and not any(rare(c) for c in x))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)

    cert = certified_rows()
    apply_lottery(cert)
    conn = sqlite3.connect(DB)
    report = {}
    for eid in sorted({r["eid"] for r in cert}):
        rows = [r for r in cert if r["eid"] == eid and r["name"]]
        db_c: dict[str, list[tuple[int, str]]] = {}
        for cid, name, dist in conn.execute(
                "SELECT candidate_id, name, district FROM candidates WHERE election_id=?", (eid,)):
            db_c.setdefault(dist, []).append((cid, name))
        old = {(cid): (v, e) for cid, v, e in conn.execute(
            "SELECT candidate_id, votes, elected FROM election_results WHERE election_id=?", (eid,))}
        by_dist: dict[str, list[dict]] = {}
        for r in rows:
            by_dist.setdefault(r["district"], []).append(r)

        results, to_add, renames, missing_dist, not_on, problems = [], [], [], [], [], []
        for cdist, rs in by_dist.items():
            dist = district_match(cdist, [r["name"] for r in rs], db_c)
            if dist is None:
                missing_dist.append(cdist)
                continue
            left = list(db_c[dist])
            pending = []
            for r in rs:
                hit = [x for x in left if norm_name(x[1]) == norm_name(r["name"])]
                if not hit:
                    hit = [x for x in left if cjk_only(x[1]) == cjk_only(r["name"]) and cjk_only(x[1])]
                if not hit:
                    hit = [x for x in left if wildcard_match(r["name"], x[1])]
                if len(hit) == 1:
                    left.remove(hit[0])
                    results.append((eid, hit[0][0], dist, r["votes"], r["elected"]))
                elif len(hit) > 1:
                    problems.append(f"同選區同名 {dist} {r['name']}")
                else:
                    pending.append({**r, "district": dist})
            if len(pending) == 1 and len(left) == 1 and one_off(pending[0]["name"], left[0][1]):
                r, (cid, oname) = pending[0], left[0]
                renames.append((cid, oname, r["name"], dist))
                results.append((eid, cid, dist, r["votes"], r["elected"]))
                pending, left = [], []
            to_add.extend(pending)
            not_on.extend(f"{dist} {n}" for _c, n in left if _c in old or eid == 92)

        new = {cid: (v, e) for _e, cid, _d, v, e in results}
        vote_diff = [(cid, old[cid][0], new[cid][0]) for cid in new if cid in old and old[cid][0] != new[cid][0]]
        win_diff = [(cid, old[cid][1], new[cid][1]) for cid in new if cid in old and old[cid][1] != new[cid][1]]
        newly = [cid for cid in new if cid not in old]
        dropped = [cid for cid in old if cid not in new]
        names = dict(conn.execute("SELECT candidate_id, district || ' ' || name FROM candidates WHERE election_id=?", (eid,)))
        print(f"\n== 選舉 {eid}：審定 {len(rows)} 人，對應 {len(results)}，補入 {len(to_add)}，"
              f"當選 {sum(x[4] for x in results) + sum(r['elected'] for r in to_add)}")
        print(f"   票數不同 {len(vote_diff)}；當選與否不同 {len(win_diff)}；原本無得票 {len(newly)}；原有得票但審定無 {len(dropped)}")
        for cid, a, b in vote_diff[:12]:
            print(f"   票 {names[cid]}：{a} → {b}")
        for cid, a, b in win_diff:
            print(f"   當選 {names[cid]}：{a} → {b}")
        for cid in newly[:12]:
            print(f"   新得票 {names[cid]}：{new[cid]}")
        for cid in dropped[:12]:
            print(f"   ! 審定無 {names[cid]}（原 {old[cid]}）")
        for r in to_add[:12]:
            print(f"   + 補入 {r['district']} {r['name']}（{r['party']}）{r['votes']}{' 當選' if r['elected'] else ''}")
        for cid, a, b, d in renames:
            print(f"   ~ 更正姓名 {d} {a} → {b}")
        ties = [f"{r['district']} {r['name']}" for r in rows if r["tie"]]
        if ties:
            print(f"   同票待抽籤（審定資料仍未定，記未當選）{len(ties)} 人：{'、'.join(ties)}")
        for d in missing_dist[:12]:
            print(f"   ! 選區對不到 DB：{d}")
        for p in problems:
            print(f"   ! {p}")
        report[eid] = (results, to_add, renames, missing_dist + problems + [f"審定無 {names[c]}" for c in dropped])

    if args.dry_run:
        print("\ndry-run，不寫入")
        return
    parties = {n: pid for pid, n in conn.execute("SELECT party_id, name FROM parties")}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for eid, (results, to_add, renames, blockers) in report.items():
        if blockers:
            print(f"選舉 {eid} 有 {len(blockers)} 個未解決問題，不寫入")
            continue
        for cid, _o, n, _d in renames:
            conn.execute("UPDATE candidates SET name=? WHERE candidate_id=?", (n, cid))
        for r in to_add:
            pid = None if r["party"] == "無黨籍及未經政黨推薦" else parties.get(r["party"], -1)
            if pid == -1 or any(rare(ch) for ch in r["name"]):
                sys.exit(f"政黨不在 parties 表：{r['district']} {r['name']}（{r['party']}）")
            cur = conn.execute(
                "INSERT INTO candidates (name, election_id, party_id, district, official_source) VALUES (?,?,?,?,?)",
                (r["name"], eid, pid, r["district"], r["url"]))
            results.append((eid, cur.lastrowid, r["district"], r["votes"], r["elected"]))
        conn.execute("DELETE FROM election_results WHERE election_id=?", (eid,))
        conn.executemany(
            "INSERT INTO election_results (election_id, candidate_id, district, votes, elected) VALUES (?,?,?,?,?)",
            results)
        conn.execute("INSERT OR REPLACE INTO result_sources VALUES (?,?,?,?,?)",
                     (eid, SITE, now,
                      "審定", "中選會選舉資料庫審定資料（db.cec.gov.tw 靜態 JSON）"
                      + ("；同票抽籤當選人依各縣市選委會 115-12-04 當選人名單公告（見腳本 LOTTERY）"
                         if eid == 92 else "")))
        print(f"選舉 {eid} 寫入 {len(results)} 筆")
    conn.commit()


if __name__ == "__main__":
    main()
