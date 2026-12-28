"""財產申報表：抽各類別「總額」與「總申報筆數」（候選人申報 PDF，掃描影像）。

只讀申報表各節標題上印好的合計，例如
  （七）存款（指新臺幣、外幣之存款）（總金額：新臺幣 47,703,944.74元）
  1.股票（總價額：新臺幣 66,584,012.32 元）
  總申報筆數：5筆
不轉錄任何明細列（不碰配偶／子女姓名、地號、存放機構）。
這些合計是「申報人＋配偶＋未成年子女」合併的數字（申報表本身的定義）。

流程（兩步，中間要人工／視覺核對）：
  1. extract <decl_id>...   下載 PDF → 轉正渲染 → Apple Vision OCR → 抽合計
                            → data/downloads/asset_totals/<decl_id>.json（含每欄頁碼與框）
                            → 每份輸出一張裁切拼圖 <decl_id>_sheet.png 給人眼核對
  2. commit <decl_id>...    只寫入 json 內 "verified": true 的申報；寫入前再跑一次內部驗算

內部驗算：有價證券總額 ＝ 股票＋債券＋基金受益憑證＋其他有價證券（差額 ≤ 1 元）。
"""
import json
import re
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path

import fitz  # PyMuPDF（requirements-dev）
from PIL import Image

DB = "data/db.sqlite"
ROOT = Path("data/downloads/asset_totals")
OCR_BIN = "scripts/tools/vision_ocr"
DPI = int(__import__("os").environ.get("ASSET_DPI", "200"))

# 標題關鍵字 → 欄位；順序有意義（「其他有價證券」要在「有價證券」前比對）
AMOUNT_FIELDS = [
    ("cash", r"現金"),
    ("deposits", r"存款"),
    ("other_securities", r"其他有價證券"),
    ("securities_total", r"有價證券"),
    ("stocks", r"股票"),
    ("bonds", r"債券"),
    ("funds", r"基金受益憑證"),
    ("valuables", r"珠|古董|字畫"),
    ("virtual_assets", r"虛擬資產"),
    ("claims", r"債權"),
    ("debts", r"債務"),
    ("business_investment", r"事業投資"),
]
COUNT_SECTIONS = [  # 只有筆數、沒有總額的節
    ("land_count", r"土地"),
    ("building_count", r"建物"),
    ("ship_count", r"船舶"),
    ("car_count", r"汽車"),
    ("aircraft_count", r"航空器"),
    ("insurance_count", r"保險"),
]

MAJOR_RE = re.compile(r"^\s*[（(]\s*([一二三四五六七八九十]+)\s*[）)]")
MINOR_RE = re.compile(r"^\s*(\d)\s*[.．、]\s*\D")
# 申報表節次固定：（六）現金（七）存款（八）有價證券 1.股票 2.債券 3.基金 4.其他
# （九）珠寶古董字畫等 1.珠寶… 2.保險 3.虛擬資產（十）債權（十一）債務（十二）事業投資
AMOUNT_BY_SECTION = {
    ("六", None): "cash", ("七", None): "deposits",
    ("八", None): "securities_total", ("八", 1): "stocks", ("八", 2): "bonds",
    ("八", 3): "funds", ("八", 4): "other_securities",
    ("九", None): "valuables", ("九", 1): "valuables", ("九", 3): "virtual_assets",
    ("十", None): "claims", ("十一", None): "debts", ("十二", None): "business_investment",
}
COUNT_BY_SECTION = {
    ("二", 1): "land_count", ("二", 2): "building_count", ("三", None): "ship_count",
    ("四", None): "car_count", ("五", None): "aircraft_count", ("九", 2): "insurance_count",
}
# 子項名稱 → (大節, 子項號)；子項號也要對得上才採用
MINOR_KEYWORDS = (
    ("土地", ("二", 1)), ("建物", ("二", 2)),
    ("股票", ("八", 1)), ("債券", ("八", 2)), ("基金", ("八", 3)), ("其他有價", ("八", 4)),
    ("珠寶", ("九", 1)), ("保險", ("九", 2)), ("虛擬", ("九", 3)),
)
AMT_RE = re.compile(r"總.{1,2}[：:]\s*新.?幣\s*([\d,，.．:\s]+?)\s*[.．]?\s*元")
COUNT_RE = re.compile(r"總.報筆數\s*[：:]\s*(\d+)\s*筆")
HEADER_RE = re.compile(r"^\s*(?:[（(][一二三四五六七八九十]+[）)]|\d\s*[.．、])")


def parse_amount(s: str) -> float | None:
    s = s.replace("，", ",").replace("．", ".").replace(":", ".").replace("：", ".")
    s = re.sub(r"(?<=\d)\s+(?=\d{3}(?:\D|$))", ",", s)  # 30,657 818.52 → 30,657,818.52
    s = s.replace(" ", "").rstrip(".,")
    # OCR 把千分位逗號讀成句點：15.110.163.30 → 15,110,163.30
    if s.count(".") > 1:
        head, _, tail = s.rpartition(".")
        s = head.replace(".", ",") + "." + tail
    if not re.fullmatch(r"\d{1,3}(,\d{3})*(\.\d{1,2})?|\d+(\.\d{1,2})?", s):
        return None
    return float(s.replace(",", ""))


def download(decl_id: int, url: str) -> Path:
    p = ROOT / "pdf" / f"{decl_id}.pdf"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=120) as r:
            p.write_bytes(r.read())
    return p


def ocr(paths: list[Path]) -> list[dict]:
    res = subprocess.run([OCR_BIN, *map(str, paths)], capture_output=True, text=True, check=True)
    return [json.loads(l) for l in res.stdout.splitlines() if l.strip()]


def _orientation_score(res: dict) -> float:
    """頁尾「第 N 頁」在下半部才算正向；分數＝辨識出的橫排文字總長。"""
    foot = [it for it in res["items"] if re.search(r"共\s*\d+\s*.?$|第\s*\d+\s*[頁页复]|列印時間", it["t"])]
    if foot and sum(it["box"][1] < res["h"] / 2 for it in foot) > len(foot) / 2:
        return -1
    # 第二個依據：「★」「（」「總」開頭的行在正向頁面上靠左
    starts = [it for it in res["items"] if it["t"][:1] in "★（(總"]
    if starts and sum(it["box"][0] > res["w"] * 0.5 for it in starts) > len(starts) / 2:
        return -1
    return sum(len(it["t"]) for it in res["items"]
               if (it["box"][2] - it["box"][0]) > 2 * (it["box"][3] - it["box"][1]))


def render_and_ocr(decl_id: int, pdf: Path) -> tuple[list[Path], list[dict]]:
    """各份 PDF 頁面方向不一：低解析度試四個方向挑最佳，再以 DPI 渲染正式 OCR。"""
    out = ROOT / "pages" / str(decl_id)
    out.mkdir(parents=True, exist_ok=True)
    probe = out / "_probe.png"
    doc = fitz.open(pdf)
    paths, pages = [], []
    best_rot = None
    for i, page in enumerate(doc):
        base = page.rotation
        cands = [best_rot] if best_rot is not None else []
        cands += [r for r in (270, 90, 0, 180) if r not in cands]
        cands = sorted(cands[:2], key=lambda r: r != best_rot) + cands[2:] if best_rot is not None else cands
        scored = []
        for r in cands:
            page.set_rotation((base + r) % 360)
            page.get_pixmap(dpi=80).save(probe)
            sc = _orientation_score(ocr([probe])[0])
            scored.append((sc, r))
            # 只在找到頁尾且在下方時才提早結束（上下顛倒的頁文字一樣讀得到，只能靠頁尾位置分辨）
            if sc > 200 and any(r2 == (r + 180) % 360 for _, r2 in scored):
                break
        rot = max(scored)[1]
        best_rot = rot
        p = out / f"p{i + 1:02d}.png"
        page.set_rotation((base + rot) % 360)
        page.get_pixmap(dpi=DPI).save(p)
        paths.append(p)
        pages.append(ocr([p])[0])
    probe.unlink(missing_ok=True)
    return paths, pages


def lines_in_order(pages: list[dict]):
    """把每頁 OCR 片段合併成「行」：垂直範圍重疊一半以上視為同一行，依 x 串接。
    回傳 (page_no, text, box)。標題與「（總金額：…）」常被切成兩段，要先合併才比對得到。"""
    for pno, pg in enumerate(pages, 1):
        rows: list[list[dict]] = []
        for it in sorted(pg["items"], key=lambda x: x["box"][1]):
            y0, y1 = it["box"][1], it["box"][3]
            for r in rows:
                ry0 = min(x["box"][1] for x in r); ry1 = max(x["box"][3] for x in r)
                ov = min(y1, ry1) - max(y0, ry0)
                if ov > 0.5 * min(y1 - y0, ry1 - ry0):
                    r.append(it)
                    break
            else:
                rows.append([it])
        for r in sorted(rows, key=lambda r: min(x["box"][1] for x in r)):
            r.sort(key=lambda x: x["box"][0])
            box = [min(x["box"][0] for x in r), min(x["box"][1] for x in r),
                   max(x["box"][2] for x in r), max(x["box"][3] for x in r)]
            yield pno, "".join(x["t"] for x in r), box


KEYWORDS = ("申報", "新臺幣", "所有人", "總額", "取得", "筆數", "登記", "價額", "存款", "保險")


def _kw(res: dict) -> int:
    """表單固定用語出現次數：倒置的頁面 OCR 出來是亂碼，不會出現這些詞。"""
    text = "".join(it["t"] for it in res["items"])
    return sum(text.count(k) for k in KEYWORDS)


def reorient(decl_id: int) -> list[int]:
    """已渲染的頁面逐頁比較 0°／180° 的表單用語命中數，180° 明顯較多就轉正（覆寫 PNG）。
    render_and_ocr 的頁尾判斷在同一份 PDF 內方向混雜時會漏（陳亭妃、許淑華 p5）。"""
    flipped = []
    tmp = ROOT / f"_flip_{__import__('os').getpid()}.png"  # 每個程序各自一檔，平行跑才不會互蓋
    for p in sorted((ROOT / "pages" / str(decl_id)).glob("p*.png")):
        im = Image.open(p)
        im.rotate(180).save(tmp)
        a, b = ocr([p, tmp])
        if _kw(b) > 2 * _kw(a) + 2:
            im.rotate(180).save(p)
            flipped.append(int(p.stem[1:]))
    tmp.unlink(missing_ok=True)
    return flipped


def extract(decl_id: int, reuse_pages: bool = False) -> dict:
    conn = sqlite3.connect(DB)
    row = conn.execute("SELECT name, pdf_url FROM asset_declarations WHERE decl_id=?", (decl_id,)).fetchone()
    name, url = row
    if reuse_pages:
        paths = sorted((ROOT / "pages" / str(decl_id)).glob("p*.png"))
        pages = ocr(paths)
    else:
        pdf = download(decl_id, url)
        paths, pages = render_and_ocr(decl_id, pdf)

    found: dict[str, dict] = {}
    problems: list[str] = []
    major, minor = None, None
    for pno, text, box in lines_in_order(pages):
        hm = MAJOR_RE.match(text)
        if hm and hm.group(1) == "十三":
            break  # （十三）備註之後是附表（信託等），節次重新編號，不讀
        if hm:
            major, minor = hm.group(1), None
        else:
            sm = MINOR_RE.match(text)
            inferred = sm and next((s for kw, s in MINOR_KEYWORDS if kw in text[:12]), None)
            if inferred and inferred[1] == int(sm.group(1)):
                # 大節標題常漏 OCR（頁首被切），由子項名稱反推大節，不然股票會被記成存款
                major, minor = inferred
            elif sm and major in ("二", "八", "九"):
                minor = int(sm.group(1))
        is_header = bool(hm or MINOR_RE.match(text))
        m = AMT_RE.search(text)
        if m and is_header:
            field = AMOUNT_BY_SECTION.get((major, minor))
            amt = parse_amount(m.group(1))
            if field is None:
                problems.append(f"p{pno} 節次（{major},{minor}）無對應欄位：{text}")
            elif amt is None:
                problems.append(f"p{pno} 金額格式異常：{text}")
            elif field in found:
                if found[field]["value"] != amt:
                    problems.append(f"{field} 出現兩次且不同：{found[field]['value']} vs {amt} ≠")
            else:
                found[field] = {"value": amt, "page": pno, "box": box, "text": text}
            continue
        c = COUNT_RE.search(text)
        if c:
            field = COUNT_BY_SECTION.get((major, minor))
            if field and field not in found:
                found[field] = {"value": int(c.group(1)), "page": pno, "box": box, "text": text}

    v = {k: d["value"] for k, d in found.items()}
    parts = [v.get(k) for k in ("stocks", "bonds", "funds", "other_securities")]
    if "securities_total" in v and None not in parts:
        if abs(sum(parts) - v["securities_total"]) > 1:
            problems.append(f"有價證券總額 {v['securities_total']} ≠ 四項合計 {sum(parts)}")
    else:
        problems.append("有價證券四項或總額缺漏，無法驗算")
    order = [found[f]["page"] * 10000 + found[f]["box"][1]
             for f in ("land_count", "building_count", "ship_count", "car_count", "aircraft_count") if f in found]
    if order != sorted(order):
        problems.append("不動產／動產筆數的出現順序不對，節別可能對錯 ≠")
    missing = [f for f, _ in AMOUNT_FIELDS + COUNT_SECTIONS if f not in found]

    out = {"decl_id": decl_id, "name": name, "pdf_url": url, "fields": found,
           "missing": missing, "problems": problems, "verified": False}
    (ROOT / f"{decl_id}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    contact_sheet(decl_id, paths, found)
    return out


def contact_sheet(decl_id: int, paths: list[Path], found: dict):
    """每個抽到的欄位裁一條原圖，左側標欄位名與 OCR 值，疊成一張，供人眼核對。"""
    from PIL import ImageDraw, ImageFont
    font = ImageFont.load_default(size=22)
    LABEL_W = 420
    crops = []
    for field, d in sorted(found.items(), key=lambda kv: (kv[1]["page"], (kv[1]["box"] or [0, 0])[1])):
        if not d.get("box"):
            continue  # 目視讀值的欄位沒有 OCR 框，已在讀值時看過原圖
        img = Image.open(paths[d["page"] - 1])
        x0, y0, x1, y1 = d["box"]
        crop = img.crop((max(0, x0 - 10), max(0, y0 - 6), min(img.width, x1 + 10), min(img.height, y1 + 6)))
        crops.append((f"{field} = {d['value']:,.2f}  p{d['page']}", crop))
    if not crops:
        return
    W = LABEL_W + max(c.width for _, c in crops)
    sheet = Image.new("RGB", (W, sum(max(c.height, 30) + 8 for _, c in crops)), "white")
    draw = ImageDraw.Draw(sheet)
    y = 0
    for label, c in crops:
        draw.text((4, y + 4), label, fill="blue", font=font)
        sheet.paste(c, (LABEL_W, y))
        y += max(c.height, 30) + 8
    sheet.save(ROOT / f"{decl_id}_sheet.png")


def resheet(decl_id: int):
    d = json.loads((ROOT / f"{decl_id}.json").read_text())
    paths = sorted((ROOT / "pages" / str(decl_id)).glob("p*.png"))
    contact_sheet(decl_id, paths, d["fields"])


def ensure_schema(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS asset_declaration_totals (
        decl_id   INTEGER NOT NULL REFERENCES asset_declarations(decl_id),
        field     TEXT NOT NULL,     -- deposits / stocks / debts / land_count …
        value     REAL NOT NULL,     -- 元（金額）或筆數
        page      INTEGER NOT NULL,  -- PDF 頁碼（1 起）
        method    TEXT NOT NULL,     -- vision_ocr+visual_check
        verified_at TEXT NOT NULL,
        PRIMARY KEY (decl_id, field)
    );
    """)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(asset_declarations)")}
    if "totals_note" not in cols:
        # 申報表空白或無法辨識而不轉錄的欄位說明（前端照登）
        conn.execute("ALTER TABLE asset_declarations ADD COLUMN totals_note TEXT")


def commit(decl_ids: list[int]):
    import datetime as dt
    conn = sqlite3.connect(DB)
    ensure_schema(conn)
    n = 0
    for did in decl_ids:
        d = json.loads((ROOT / f"{did}.json").read_text())
        if not d.get("verified"):
            print(f"{did} {d['name']}：未標 verified，跳過")
            continue
        # 申報表本身印的總額與細項對不上（非 OCR 錯）：人工逐欄核對後設 printed_mismatch，照印收錄並註記
        ack = d.get("printed_mismatch")
        if any("≠" in p and not (ack and p.startswith("有價證券總額")) for p in d["problems"]):
            print(f"{did} {d['name']}：內部驗算不過，跳過")
            continue
        if d["missing"]:
            print(f"{did} {d['name']}：仍有未讀欄位 {d['missing']}（空白欄要列在 blank），跳過")
            continue
        v = {k: f["value"] for k, f in d["fields"].items()}
        parts = ("stocks", "bonds", "funds", "other_securities")
        if "securities_total" in v and all(k in v for k in parts) and abs(sum(v[k] for k in parts) - v["securities_total"]) > 1 and not ack:
            print(f"{did} {d['name']}：有價證券總額≠四項合計，跳過")
            continue
        conn.execute("DELETE FROM asset_declaration_totals WHERE decl_id=?", (did,))
        for field, f in d["fields"].items():
            conn.execute("INSERT INTO asset_declaration_totals VALUES (?,?,?,?,?,?)",
                         (did, field, f["value"], f["page"], f.get("method", "vision_ocr+visual_check"),
                          dt.date.today().isoformat()))
        conn.execute("UPDATE asset_declarations SET totals_note=? WHERE decl_id=?", ("；".join(x for x in (d.get("blank_note"), ack) if x) or None, did))
        n += 1
    conn.commit()
    print(f"寫入 {n} 份")


if __name__ == "__main__":
    cmd, ids = sys.argv[1], [int(x) for x in sys.argv[2:]]
    if cmd == "extract":
        for i in ids:
            r = extract(i)
            print(f"{i} {r['name']}：{len(r['fields'])} 欄，缺 {r['missing']}，問題 {r['problems']}")
    elif cmd == "reorient":   # 方向混雜的頁面轉正後，用現有頁面重抽
        for i in ids:
            print(i, "轉正頁：", reorient(i))
            r = extract(i, reuse_pages=True)
            print(f"{i} {r['name']}：{len(r['fields'])} 欄，缺 {r['missing']}，問題 {r['problems']}")
    elif cmd == "sheet":
        for i in ids:
            resheet(i)
    elif cmd == "commit":
        commit(ids)
