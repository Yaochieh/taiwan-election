"""API smoke test — 每個 router 的主要端點回 200 且有關鍵欄位。"""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
from api.main import app  # noqa: E402

client = TestClient(app)

SMOKE = [
    ("/health", None),
    ("/people/assets/overview", None),
    ("/elections", None),
    ("/elections/cycles", None),
    ("/elections/48", "name"),
    ("/elections/48/results", None),
    ("/elections/48/totals", None),
    ("/elections/48/total-votes", None),
    ("/elections/48/townships", None),
    ("/candidates/search?q=蔡英文", None),
    ("/parties", None),
    ("/parties/seats?election_id=51", None),
    ("/platforms/elections", None),
    ("/platforms/elections/51", None),
    ("/trends/presidential", None),
    ("/trends/presidential/county-winners", None),
    ("/trends/mayoral/county-winners", None),
    ("/mayoral/history", None),
    ("/legislature/trend/seats", None),
    ("/search?q=蔡英文", None),
    ("/people/蔡英文", "name"),
    ("/people/蔡英文/targets", None),
    ("/topics", None),
    ("/topics/交通", None),
    ("/issues/overview", None),
    ("/issues/fertility", None),
]


@pytest.mark.parametrize("path,key", SMOKE, ids=[p for p, _ in SMOKE])
def test_endpoint(path, key):
    r = client.get(path)
    assert r.status_code == 200, f"{path} -> {r.status_code}: {r.text[:200]}"
    data = r.json()
    if key:
        assert key in data, f"{path} 缺 {key}"


def test_election_totals_no_inflation():
    """/elections/48/total-votes 回 2020 實際有效票數（歷史 bug: 2x/5x）"""
    r = client.get("/elections/48/total-votes")
    assert r.status_code == 200
    body = r.json()
    total = body["total_votes"] if isinstance(body, dict) else body
    assert total == 14_300_940, f"2020 總統有效票應為 14,300,940，got {total}"


def test_unknown_candidate_404():
    r = client.get("/candidates/99999999")
    assert r.status_code == 404


def test_unknown_person_404():
    r = client.get("/people/不存在的人xyz")
    assert r.status_code == 404


def test_unknown_topic_404():
    for suffix in ("", "/stats", "/targets"):
        r = client.get(f"/topics/不存在主題xyz{suffix}")
        assert r.status_code == 404, f"/topics/...{suffix} -> {r.status_code}"


def test_unknown_legislature_year_404():
    r = client.get("/legislature/1888")
    assert r.status_code == 404


def test_candidate_platforms_filtered():
    """政見端點只回該候選人的條目"""
    r = client.get("/platforms/elections/51")
    assert r.status_code == 200
    rows = r.json()
    assert rows, "election 51 應有政見"
    cid = rows[0]["candidate_id"]
    r2 = client.get(f"/platforms/candidates/{cid}?election_id=51")
    assert r2.status_code == 200
    assert all(p["candidate_id"] == cid for p in r2.json())


def test_election_milestones():
    """選舉時程里程碑：最近投票日 2026-11-28，含關鍵里程碑且來源皆為中選會

    不斷言精確筆數——里程碑會隨選務進度增補（例：2026-09 加入登記完成統計），
    硬編數字只會製造假性失敗。改為檢查結構與必要項目。
    """
    # 指定投票日：不帶參數時回傳「下一個」未來投票日，2026-11-28 投完票後就是空的
    r = client.get("/elections/milestones", params={"vote_date": "2026-11-28"})
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) >= 12
    assert rows[-1]["date"] == "2026-11-28"          # 最後一筆是投票日
    assert rows == sorted(rows, key=lambda m: m["date"])  # 依日期遞增
    labels = " ".join(m["label"] for m in rows)
    for must in ("受理候選人登記", "審定候選人名單", "投票"):
        assert must in labels
    assert all(m["source_url"].startswith("https://web.cec.gov.tw") for m in rows)


def test_flagship_closed_target_uses_final_value():
    """結案 target 的 latest 取最終修正值（同日多筆以 progress_id 最新為準）——柯文哲 684 應為 5,062 而非 12,926"""
    r = client.get("/platforms/targets/flagship")
    assert r.status_code == 200
    ko = next(t for t in r.json() if t["target_id"] == 684)
    assert ko["status"] == "failed"
    assert ko["latest_value"] == 5062.0
    assert ko["progress_pct"] < 100


def test_recall_results():
    """罷免結果：33案全數否決、7案達門檻、每案同意+不同意=有效票"""
    r = client.get("/elections/recalls")
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 33
    assert all(x["passed"] == 0 for x in rows)
    assert sum(x["threshold_met"] for x in rows) == 7
    for x in rows:
        if x["valid_votes"] is not None:
            assert x["agree_votes"] + x["disagree_votes"] == x["valid_votes"], x["target_name"]
    ko = next(x for x in rows if x["target_name"] == "高虹安")
    assert ko["agree_votes"] == 86291 and ko["disagree_votes"] == 124360


def test_referendums():
    """公投：23 案（第 1–22 案＋修憲複決），縣市加總＝全國，第 22 案通過數字對中選會"""
    r = client.get("/elections/referendums")
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 23
    for x in rows:
        assert x["agree_ticket"] + x["disagree_ticket"] == x["valid_ticket"]
        assert sum(a["agree_ticket"] for a in x["areas"]) == x["agree_ticket"]
        assert x["source_url"].startswith("https://db.cec.gov.tw/")
    n22 = next(x for x in rows if x["case_type"] == "N" and x["case_no"] == 22)
    assert n22["passed"] == 1
    assert n22["agree_ticket"] == 7434677 and n22["disagree_ticket"] == 4557768
    assert sum(x["passed"] for x in rows) == 8


def test_asset_declarations():
    """財產申報索引：每份都連到中選會 PDF；同人多份只有一份 is_latest；個人頁帶出連結"""
    import sqlite3
    conn = sqlite3.connect("data/db.sqlite")
    n, bad_url = conn.execute(
        "SELECT COUNT(*), SUM(pdf_url NOT LIKE 'https://pdps-dec.cec.gov.tw/release/formal/files/%.pdf') "
        "FROM asset_declarations").fetchone()
    assert n >= 1500 and bad_url == 0
    dup = conn.execute(
        "SELECT COUNT(*) FROM (SELECT name, district FROM asset_declarations WHERE is_latest=1 "
        "GROUP BY name, district HAVING COUNT(*) > 1)").fetchone()[0]
    assert dup == 0
    r = client.get("/people/張善政")
    decl = r.json()["asset_declarations"]
    assert len(decl) == 1 and decl[0]["pdf_url"].endswith("/2412.pdf")


def test_asset_declaration_totals():
    """財產申報總額：有價證券＝四項合計（申報表本身不符、註記「照申報表所印／所寫」者除外）；張善政數字對申報表原件"""
    import sqlite3
    conn = sqlite3.connect("data/db.sqlite")
    rows = conn.execute("""
        SELECT t.decl_id,
          MAX(CASE WHEN field='securities_total' THEN value END),
          SUM(CASE WHEN field IN ('stocks','bonds','funds','other_securities') THEN value END),
          COUNT(*), COALESCE(MAX(ad.totals_note), ''),
          SUM(field IN ('stocks','bonds','funds','other_securities'))
        FROM asset_declaration_totals t JOIN asset_declarations ad USING (decl_id)
        GROUP BY t.decl_id""").fetchall()
    assert rows
    for did, tot, parts, n, note, nparts in rows:
        if tot is not None and nparts == 4 and "照申報表所印" not in note and "照申報表所寫" not in note:
            assert abs(tot - parts) <= 1, did
        assert n <= 18, did
    # 少於 18 欄的必須有說明（空白或無法辨識）
    short = conn.execute("""
        SELECT ad.decl_id FROM asset_declarations ad
        JOIN asset_declaration_totals t USING (decl_id)
        GROUP BY ad.decl_id HAVING COUNT(*) < 18 AND COALESCE(MAX(ad.totals_note), '') = ''""").fetchall()
    assert not short, short
    r = client.get("/people/張善政")
    t = r.json()["asset_declarations"][0]["totals"]
    assert t["deposits"] == 47703944.74 and t["stocks"] == 66584012.32 and t["land_count"] == 5


def test_mayoral_2026_in_history():
    """2026 縣市長分直轄市長／縣市長兩場（description 標場別），歷屆查詢不能漏掉"""
    winners = client.get("/trends/mayoral/county-winners").json()
    assert sum(1 for w in winners if w["year"] == "2026") == 22
