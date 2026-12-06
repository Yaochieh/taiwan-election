"""政見量化承諾進度追蹤：寫入 platform_target_progress。

P0 MVP（roadmap_2026H2.md）：把 targets → progress → 開放資料 的斷鏈接起來。
每筆進度記錄必附 source_url（資料一定標來源）。

模式：
  1. 手動記錄（人工查證後寫入，v1 主力）：
     python scripts/track_target_progress.py record <target_id> <current_value> \
         --source-url URL [--note 說明]
  2. 自動抓取（可插拔 fetcher，目前支援北市社宅戰情 API）：
     python scripts/track_target_progress.py fetch taipei_social_housing --target-id 684 [--dry-run]
  3. 列出旗艦承諾與最新進度：
     python scripts/track_target_progress.py list
"""
import argparse
import json
import sqlite3
import sys
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).parent.parent
DB = ROOT / "data" / "db.sqlite"


def get_conn():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_flagship_column(conn):
    cols = [r[1] for r in conn.execute("PRAGMA table_info(platform_targets)")]
    if "flagship" not in cols:
        conn.execute("ALTER TABLE platform_targets ADD COLUMN flagship INTEGER DEFAULT 0")
    # 政見公布時的實際數值（2026-10-27 使用者回饋）：承諾提出當下已達到多少。
    # 與 baseline（就任時、算任內進度用）分開——例如租金補貼 50 萬戶，
    # 政見公布時（2023-12）已核定 39.6 萬戶，是延續既有計畫的低標承諾。
    for col, typ in (("announce_value", "REAL"), ("announce_date", "DATE"),
                     ("announce_source_url", "TEXT"), ("announce_note", "TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE platform_targets ADD COLUMN {col} {typ}")
    conn.commit()


def record_announce(conn, target_id: int, value: float, as_of: str, source_url: str,
                    note: str | None, dry: bool):
    """記錄政見公布時的官方數值。as_of 是統計時點（盡量取公報發布前後最近一期）。"""
    t = conn.execute(
        "SELECT person_name, title, target_value, metric_unit FROM platform_targets WHERE target_id=?",
        (target_id,)).fetchone()
    if not t:
        sys.exit(f"✗ target_id {target_id} 不存在")
    if not source_url:
        sys.exit("✗ 必須提供 --source-url（資料一定標來源）")
    share = f"{value / t['target_value'] * 100:.1f}%" if t["target_value"] else "?"
    print(f"  {t['person_name']}｜{t['title']}")
    print(f"  政見公布時（{as_of}）{value} {t['metric_unit'] or ''}，已是目標的 {share}")
    if dry:
        print("  [dry-run] 未寫入")
        return
    conn.execute(
        "UPDATE platform_targets SET announce_value=?, announce_date=?, announce_source_url=?, "
        "announce_note=? WHERE target_id=?", (value, as_of, source_url, note, target_id))
    conn.commit()
    print("  ✓ 已寫入")


# 來源網域 → (publisher, source_type, authority_level 1官方/2監督/3媒體/4其他)
_DOMAIN_AUTH: list[tuple[str, tuple[str, str, int]]] = [
    # 由具體到一般：先比對機關網域，再落到 .gov.tw
    ("nhi.gov.tw", ("衛生福利部中央健康保險署", "gov_open_data", 1)),
    ("health.ntpc.gov.tw", ("新北市政府衛生局", "gov_open_data", 1)),
    ("ntpc.gov.tw", ("新北市政府", "gov_open_data", 1)),
    (".gov.tw", ("政府機關", "gov_open_data", 1)),
    (".gov.taipei", ("臺北市政府", "gov_open_data", 1)),
    ("tn.edu.tw", ("臺南市政府教育局", "gov_open_data", 1)),
    ("cna.com.tw", ("中央社", "news", 3)),
    ("udn.com", ("聯合報系", "news", 3)),
    ("ltn.com.tw", ("自由時報", "news", 3)),
    ("cw.com.tw", ("天下雜誌", "news", 3)),
    ("e-info.org.tw", ("環境資訊中心", "news", 3)),
    ("newtalk.tw", ("新頭殼", "news", 3)),
    ("ksnews.com.tw", ("更生日報", "news", 3)),
    ("ctee.com.tw", ("工商時報", "news", 3)),
    ("chinatimes.com", ("中國時報", "news", 3)),
    ("tfc-taiwan.org.tw", ("台灣事實查核中心", "fact_check", 2)),
    ("takao.kcg.gov.tw", ("高雄市政府", "gov_open_data", 1)),
]


def classify_source(url: str) -> tuple[str, str, int]:
    for dom, meta in _DOMAIN_AUTH:
        if dom in url:
            return meta
    return ("其他來源", "other", 4)


def record(conn, target_id: int, value: float, source_urls: list[str],
           note: str | None, dry: bool,
           breakdown: list[tuple[str, float, int]] | None = None):
    """breakdown：[(label, value, delivered)]，官方合計的逐項組成（回饋 R1）。
    有拆解的承諾每筆新進度都要附上，否則前端的「已交付／未交付」分段條會消失。"""
    t = conn.execute(
        "SELECT person_name, title, target_value, metric_unit FROM platform_targets WHERE target_id=?",
        (target_id,),
    ).fetchone()
    if not t:
        sys.exit(f"✗ target_id {target_id} 不存在")
    if not source_urls:
        sys.exit("✗ 必須提供至少一個 --source-url（資料一定標來源）")
    pct = f"{value / t['target_value'] * 100:.1f}%" if t["target_value"] else "?"
    print(f"  {t['person_name']}｜{t['title']}")
    print(f"  進度 {value} / {t['target_value']} {t['metric_unit'] or ''}（{pct}）")
    for u in source_urls:
        pub, _, lv = classify_source(u)
        print(f"  來源[{pub}·L{lv}] {u}")
    # 數值與最新一筆相同就跳過（每日自動抓取不該累積重複列）
    last = conn.execute(
        "SELECT current_value FROM platform_target_progress WHERE target_id=? "
        "ORDER BY recorded_at DESC, progress_id DESC LIMIT 1", (target_id,)).fetchone()
    if last is not None and last["current_value"] == value:
        print("  = 數值未變，跳過寫入")
        return
    if dry:
        print("  [dry-run] 未寫入")
        return
    cur = conn.execute(
        """INSERT INTO platform_target_progress
           (target_id, recorded_at, current_value, note, source_url)
           VALUES (?, ?, ?, ?, ?)""",
        (target_id, date.today().isoformat(), value, note, source_urls[0]),
    )
    progress_id = cur.lastrowid
    # 全部來源寫入 platform_progress_sources（多來源，含權威分級）
    for u in source_urls:
        pub, stype, lv = classify_source(u)
        conn.execute(
            """INSERT INTO platform_progress_sources
               (progress_id, url, source_type, publisher, authority_level, retrieved_at)
               VALUES (?, ?, ?, ?, ?, datetime('now'))""",
            (progress_id, u, stype, pub, lv),
        )
    if breakdown:
        total = sum(v for _, v, _ in breakdown)
        if abs(total - value) >= 0.5:
            conn.rollback()
            sys.exit(f"✗ 拆解總和 {total} != 進度值 {value}，未寫入")
        for rank, (label, v, delivered) in enumerate(breakdown, 1):
            conn.execute(
                """INSERT INTO platform_progress_breakdown
                   (progress_id, label, value, delivered, rank) VALUES (?, ?, ?, ?, ?)""",
                (progress_id, label, v, delivered, rank))
    conn.commit()
    print(f"  ✓ 已寫入 progress + {len(source_urls)} 個來源"
          + (f" + {len(breakdown)} 項拆解" if breakdown else ""))


# ── 自動 fetcher（可插拔）───────────────────────────────────────────────────
# 每個 fetcher 回傳 (value, source_url, note) 或 (value, source_url, note, breakdown)

def fetch_taipei_social_housing() -> tuple[float, str, str]:
    """北市社宅戰情中心 BigData API：加總已完工戶數。"""
    url = "https://hms.udd.gov.taipei/api/BigData/project"
    with urllib.request.urlopen(url, timeout=30) as r:
        data = json.loads(r.read().decode("utf-8"))
    rows = data if isinstance(data, list) else data.get("data", data.get("result", []))
    # schema (2026-07 確認): name/distict/houseHolds/progress，progress ∈
    # {已完工, 施工中及待開工, 規劃中, 都更聯開分回}
    done = 0
    n_done = 0
    for p in rows:
        status = str(p.get("progress") or "")
        try:
            units = float(str(p.get("houseHolds") or 0).replace(",", ""))
        except ValueError:
            units = 0
        if "已完工" in status:
            done += units
            n_done += 1
    if done == 0:
        raise RuntimeError(f"API 回傳 {len(rows)} 案但解析不到完工戶數，schema 可能變了: "
                           f"keys={list(rows[0].keys()) if rows else 'empty'}")
    return done, url, f"北市社宅「已完工」{n_done} 案共 {done:.0f} 戶（戰情中心 API 即時值）"


def _get_html(url: str, retries: int = 3, wait: int = 20, expect: str | None = None) -> str:
    """抓頁面；CI runner 偶被政府網站擋（連線失敗或回擋爬蟲頁），
    連線例外或內容缺少 expect 關鍵字時重試（線性退避）"""
    import time
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"})
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
            if expect and expect not in html:
                raise RuntimeError(f"頁面內容缺少「{expect}」（被擋或改版），len={len(html)}")
            return html
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(wait * (attempt + 1))
    raise last_err  # type: ignore[misc]


MOI_SH_URL = "https://pip.moi.gov.tw/v3/b/SCRB0501.aspx?mode=7"


def _moi_sh_row(label_scope: str, row_label: str) -> tuple[dict, str]:
    """內政部社宅統計表：取某區域段(label_scope)內某列(row_label)的數字，含加總驗算。

    回傳 dict：既有／新完工／興建中／達成／規劃中／總計（無該欄者不出現）。
    版面兩種（依表頭判斷，2026-12-06 發現改版）：
      新：既有｜新完工｜興建中｜小計｜規劃中｜總計
          （既有 = 民國106年前完工；興建中 = 取得建照並完成開工申報）
      舊：完工｜興建中｜決標待開工｜小計｜規劃中｜總計
    改版後舊程式照舊欄名讀，會把「既有」當「完工」、「新完工」當「興建中」。
    """
    import re
    html = _get_html(MOI_SH_URL, expect="合計")
    m_date = re.search(r"截至\s*(\d{3,4})年(\d{1,2})月(\d{1,2})日", html)
    if m_date:
        y = int(m_date.group(1))
        y = y + 1911 if y < 1000 else y
        as_of = f"{y}-{int(m_date.group(2)):02d}-{int(m_date.group(3)):02d}"
    else:
        as_of = "?"
    head = re.sub(r"<[^>]+>", " ", html[:html.find(label_scope) if label_scope in html else len(html)])
    if "新完工" in head and "既有" in head:
        cols = ["既有", "新完工", "興建中", "達成", "規劃中", "總計"]
    elif "決標待開工" in head:
        cols = ["完工", "興建中", "決標待開工", "達成", "規劃中", "總計"]
    else:
        raise RuntimeError("社宅統計表表頭無法辨識（頁面改版？）")
    i = html.find(label_scope)
    if i < 0:
        raise RuntimeError(f"找不到區域「{label_scope}」（頁面改版？）")
    seg = html[i:i + 4000]
    cells = re.findall(r"<t[dh][^>]*>\s*([^<]*?)\s*</t[dh]>", seg)
    if row_label not in cells:
        raise RuntimeError(f"「{label_scope}」段找不到列「{row_label}」")
    j = cells.index(row_label)
    vals = [int(c.replace(",", "")) for c in cells[j + 1:j + 7]]
    if vals[0] + vals[1] + vals[2] != vals[3] or vals[3] + vals[4] != vals[5]:
        raise RuntimeError(f"社宅統計表驗算失敗（頁面改版？）: {vals}")
    return dict(zip(cols, vals)), as_of


def _sh_breakdown(v: dict, with_planned: bool) -> list[tuple[str, float, int]]:
    """拆解：完工類 delivered=1，其餘 0；值為 0 的欄位略過。"""
    order = [("既有", 1), ("新完工", 1), ("完工", 1), ("興建中", 0), ("決標待開工", 0)]
    if with_planned:
        order.append(("規劃中", 0))
    return [(k, v[k], d) for k, d in order if k in v and v[k]]


def _sh_done(v: dict) -> int:
    return v.get("既有", 0) + v.get("新完工", 0) + v.get("完工", 0)


def _sh_desc(v: dict) -> str:
    return "+".join(f"{k}{v[k]:,}" for k in ("既有", "新完工", "完工", "興建中", "決標待開工") if k in v)


def fetch_moi_social_housing():
    """全國社宅：直接興建達成（全國小計的「小計」欄）。

    target 31 賴清德公報原文：「至2032年累計達成興辦25萬戶社會住宅、25萬戶包租代管、
    50萬戶租金補貼」—— 社宅與包租代管是兩個分開的目標，包租代管不可計入
    （2026-10-27 修正；此前誤把包租代管有效契約加進來，進度從 14% 灌成 86%）。
    """
    v, as_of = _moi_sh_row("合計", "小計")
    note = (f"內政部社宅專區統計（截至{as_of}）直接興建達成{v['達成']:,}戶"
            f"（{_sh_desc(v)}）。包租代管為公報另列之 25 萬戶目標，不計入。")
    return float(v["達成"]), MOI_SH_URL, note, _sh_breakdown(v, False)


def fetch_taichung_social_housing():
    """台中市府興辦社宅（target 3297 盧秀燕 1.8 萬戶）：臺中市「地方」列總計。

    口徑：盧政見「持續建置達1.8萬戶」為含規劃中之累計，取總計欄；
    note 揭露分解與規劃中占比。
    """
    v, as_of = _moi_sh_row("臺中市", "地方")
    note = (f"內政部社宅專區統計（截至{as_of}）臺中市地方興辦：總計{v['總計']:,}戶"
            f"（{_sh_desc(v)}+規劃中{v['規劃中']:,}）。"
            f"口徑為其政見「建置」之累計數，含前任期興辦")
    return float(v["總計"]), MOI_SH_URL, note, _sh_breakdown(v, True)


def fetch_taoyuan_social_housing():
    """桃園社宅完工（target 3647 張善政「與2030年社宅完工萬戶並進」）：桃園市「小計」列。

    口徑：公報原文只說「社宅完工萬戶」，未限市府興辦，取全市（中央＋地方）
    既有＋新完工；興建中、規劃中寫在 note，不計入進度值。
    """
    v, as_of = _moi_sh_row("桃園市", "小計")
    local, _ = _moi_sh_row("桃園市", "地方")
    done = _sh_done(v)
    note = (f"內政部社宅專區統計（截至{as_of}）桃園市社宅已完工{done:,}戶"
            f"（中央＋地方；其中市府興辦{_sh_done(local):,}戶）。"
            f"另興建中{v['興建中']:,}戶、規劃中{v['規劃中']:,}戶，未完工不計入")
    bd = [(k, v[k], 1) for k in ("既有", "新完工", "完工") if v.get(k)]
    return float(done), MOI_SH_URL, note, bd


def fetch_hsinchu_city_social_housing():
    """新竹市社宅（target 4124 高虹安「持續推動4,000戶社會住宅」）：新竹市「小計」列總計。

    口徑：「推動」不限完工，取全市（中央＋地方）含規劃中之總計；
    拆解揭露完工僅占少數。
    """
    v, as_of = _moi_sh_row("新竹市", "小計")
    note = (f"內政部社宅專區統計（截至{as_of}）新竹市（中央＋地方）總計{v['總計']:,}戶"
            f"（{_sh_desc(v)}+規劃中{v['規劃中']:,}）。口徑為政見「推動」之累計數，含規劃中")
    return float(v["總計"]), MOI_SH_URL, note, _sh_breakdown(v, True)


NHI_BEDS_URL = "https://info.nhi.gov.tw/api/iode0000s01/Dataset?rId=A21030000I-D02001-01A"


def fetch_ntuh_yunlin_beds():
    """台大雲林分院病床（target 3860 劉建國「斗六＋虎尾 1,500床」）。

    來源：健保署「全民健保特約醫院之保險病床比率」（data.gov.tw/dataset/9402，月資料）。
    口徑：急性病床數＋慢性病床數；不含加護等特殊病床、不分院區（兩院區共用機構代碼
    0439010518）。院方自述總床數含特殊病床，比此數高，note 揭露。
    """
    import csv
    import io
    req = urllib.request.Request(NHI_BEDS_URL, headers={"User-Agent": "Mozilla/5.0"})
    text = urllib.request.urlopen(req, timeout=60).read().decode("utf-8-sig")
    rows = [r for r in csv.DictReader(io.StringIO(text))
            if r["機構代碼"].lstrip("0") == "439010518"]
    if not rows:
        raise RuntimeError("健保署病床表找不到台大雲林分院（機構代碼 0439010518）")
    r = max(rows, key=lambda x: int(x["統計年月"]))
    acute, chronic = int(r["急性病床數"]), int(r["慢性病床數"])
    ym = r["統計年月"]
    note = (f"健保署特約醫院保險病床比率（統計年月 {ym}）台大雲林分院急性病床 {acute}"
            f"＋慢性病床 {chronic}。不含加護等特殊病床、斗六虎尾合計（同一機構代碼）")
    breakdown = [("急性病床", acute, 1), ("慢性病床", chronic, 1)]
    return float(acute + chronic), NHI_BEDS_URL, note, breakdown


def fetch_moea_renewable_share() -> tuple[float, str, str]:
    """經濟部能源署發電概況頁：再生能源占比（靜態HTML句型解析）。"""
    import re
    url = "https://www.moeaea.gov.tw/ECW/populace/content/Content.aspx?menu_id=14437"
    text = re.sub(r"<[^>]+>", "", _get_html(url, expect="再生能源占比"))
    # 錨定「再生能源占比由…」句，避免抓到太陽光電/風力等內部占比句
    m = re.search(
        r"再生能源占比由民國\s*\d{2,3}\s*年為\s*[\d.]+\s*[%％]?[，,]?\s*至民國\s*(\d{2,3})\s*年增加為\s*([\d.]+)\s*[%％]",
        text)
    if not m:
        raise RuntimeError("能源署頁面句型變了，找不到再生能源占比")
    year = int(m.group(1)) + 1911
    share = float(m.group(2))
    return share, url, f"能源署發電概況：民國{m.group(1)}年（{year}）再生能源發電占比 {share}%"


FETCHERS = {
    "taipei_social_housing": fetch_taipei_social_housing,
    "moi_social_housing": fetch_moi_social_housing,           # target 31 賴清德社宅
    "taichung_social_housing": fetch_taichung_social_housing, # target 3297 盧秀燕
    "taoyuan_social_housing": fetch_taoyuan_social_housing,   # target 3647 張善政（2026 當選）
    "hsinchu_city_social_housing": fetch_hsinchu_city_social_housing,  # target 4124 高虹安（2026 當選）
    "ntuh_yunlin_beds": fetch_ntuh_yunlin_beds,               # target 3860 劉建國（2026 當選）
    # target 813「再生能源 60–70%」於 2026-10-27 刪除：公報全文無此承諾（腦補殘留）
    "moea_renewable_share": fetch_moea_renewable_share,
}


# 例行抓取清單（fetch-all 依序跑；本機 scripts/run_progress_local.sh 與 CI 共用）
# 684 柯文哲已結案(failed)不再更新
ROUTINE_FETCHES = [
    ("moi_social_housing", 31),
    ("taichung_social_housing", 3297),
    ("taoyuan_social_housing", 3647),
    ("hsinchu_city_social_housing", 4124),
    ("ntuh_yunlin_beds", 3860),
]


def cmd_fetch_all(conn, dry: bool) -> int:
    """逐一抓；單一來源失敗不影響其他，回傳失敗數。"""
    failed = 0
    for name, tid in ROUTINE_FETCHES:
        print(f"[{name} → {tid}]")
        try:
            value, url, note, *rest = FETCHERS[name]()
            record(conn, tid, value, [url], note, dry, breakdown=rest[0] if rest else None)
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  ✗ {type(e).__name__}: {e}")
    return failed


def cmd_list(conn):
    rows = conn.execute("""
        SELECT t.target_id, t.person_name, t.title, t.target_value, t.metric_unit,
               t.flagship,
               (SELECT current_value FROM platform_target_progress pp
                WHERE pp.target_id = t.target_id ORDER BY recorded_at DESC LIMIT 1) AS latest,
               (SELECT recorded_at FROM platform_target_progress pp
                WHERE pp.target_id = t.target_id ORDER BY recorded_at DESC LIMIT 1) AS at
        FROM platform_targets t
        WHERE t.flagship = 1
        ORDER BY t.person_name
    """).fetchall()
    if not rows:
        print("（尚無旗艦承諾，先用 UPDATE platform_targets SET flagship=1 WHERE target_id IN (...)）")
    for r in rows:
        prog = f"{r['latest']} @ {r['at']}" if r["latest"] is not None else "—"
        print(f"  #{r['target_id']:>5} {r['person_name']}｜{r['title'][:36]}"
              f"｜目標 {r['target_value']} {r['metric_unit'] or ''}｜最新 {prog}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_rec = sub.add_parser("record", help="人工查證後記錄進度")
    p_rec.add_argument("target_id", type=int)
    p_rec.add_argument("current_value", type=float)
    p_rec.add_argument("--source-url", required=True, action="append",
                       help="可重複多次以附多個來源（官方+媒體交叉）")
    p_rec.add_argument("--note")
    p_rec.add_argument("--dry-run", action="store_true")
    p_fetch = sub.add_parser("fetch", help="自動抓取開放資料")
    p_fetch.add_argument("fetcher", choices=sorted(FETCHERS))
    p_fetch.add_argument("--target-id", type=int, required=True)
    p_fetch.add_argument("--dry-run", action="store_true")
    p_ann = sub.add_parser("announce", help="記錄政見公布時的官方數值")
    p_ann.add_argument("target_id", type=int)
    p_ann.add_argument("value", type=float)
    p_ann.add_argument("--as-of", required=True, help="統計時點 YYYY-MM-DD")
    p_ann.add_argument("--source-url", required=True)
    p_ann.add_argument("--note")
    p_ann.add_argument("--dry-run", action="store_true")
    sub.add_parser("list", help="列出旗艦承諾與最新進度")
    p_all = sub.add_parser("fetch-all", help="跑 ROUTINE_FETCHES 全部")
    p_all.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    conn = get_conn()
    ensure_flagship_column(conn)
    if args.cmd == "list":
        cmd_list(conn)
    elif args.cmd == "record":
        record(conn, args.target_id, args.current_value, args.source_url, args.note, args.dry_run)  # list
    elif args.cmd == "announce":
        record_announce(conn, args.target_id, args.value, args.as_of, args.source_url,
                        args.note, args.dry_run)
    elif args.cmd == "fetch-all":
        failed = cmd_fetch_all(conn, args.dry_run)
        conn.close()
        sys.exit(1 if failed == len(ROUTINE_FETCHES) else 0)
    elif args.cmd == "fetch":
        value, url, note, *rest = FETCHERS[args.fetcher]()
        record(conn, args.target_id, value, [url], note, args.dry_run,
               breakdown=rest[0] if rest else None)
    conn.close()


if __name__ == "__main__":
    main()
