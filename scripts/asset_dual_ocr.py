"""財產申報合計：第二套 OCR（PaddleOCR）逐欄複核 Apple Vision 抽到的值（2026-12-21 起用於議員）。

    python scripts/asset_dual_ocr.py <decl_id>...

前提：已跑 `extract_asset_totals.py extract <id>`（Vision 整頁 OCR → <id>.json）。
每個 Vision 抽到的欄位，裁出該行原圖給 PaddleOCR 重讀；兩套讀到同一串數字才收
（method = vision_ocr+paddle_ocr）。以下情況整份不自動收，列進 review 清單給人眼看：
  - Paddle 讀到的數字與 Vision 不同
  - extract 已標「≠」問題（同欄兩值、節次順序不對、有價證券總額≠四項合計）
  - 欄位出現順序與申報表節次順序不符（頁面方向混雜時節次會配錯，例：吳淑瑾）
  - 節次佐證不足：筆數行往上到前一個合計行之間找不到該節表頭用語，或金額行寫的是別節名稱
    （大節標題漏讀時，存款筆數曾被記成航空器筆數，兩套 OCR 讀同一行都一致，比對抓不到）
兩套都讀不到的欄位不填（手寫、空白都可能），欄名記進 blank_note。
使用者 2026-12-21 同意：議員改「兩套 OCR 一致即收、有疑義才目視」，縣市長仍是逐欄目視。
"""
import json
import os
import re
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))
from extract_asset_totals import ROOT as _R, lines_in_order, ocr, parse_amount  # noqa: E402,F401

ROOT = Path("data/downloads/asset_totals")
TMP = ROOT / f"_dual_{os.getpid()}.png"  # 每個程序各自一檔：平行跑時共用暫存檔會讀到別份的裁切圖
ORDER = ["land_count", "building_count", "ship_count", "car_count", "aircraft_count",
         "cash", "deposits", "securities_total", "stocks", "bonds", "funds", "other_securities",
         "valuables", "insurance_count", "virtual_assets", "claims", "debts", "business_investment"]
LABEL = {"land_count": "土地筆數", "building_count": "建物筆數", "ship_count": "船舶筆數",
         "car_count": "汽車筆數", "aircraft_count": "航空器筆數", "cash": "現金", "deposits": "存款",
         "securities_total": "有價證券總額", "stocks": "股票", "bonds": "債券", "funds": "基金",
         "other_securities": "其他有價證券", "valuables": "珠寶古董字畫", "insurance_count": "保險筆數",
         "virtual_assets": "虛擬資產", "claims": "債權", "debts": "債務", "business_investment": "事業投資"}
AMT_RE = re.compile(r"幣\s*([\d,，.．\s]+?)\s*[.．]?\s*元")
COUNT_RE = re.compile(r"[數数]\s*[：:]?\s*(\d+)(?!\d)")

_ocr = None


def paddle(img: Image.Image) -> str:
    global _ocr
    if _ocr is None:
        from paddleocr import PaddleOCR
        _ocr = PaddleOCR(use_doc_orientation_classify=False, use_doc_unwarping=False,
                         use_textline_orientation=False)
    img.save(TMP)
    return "".join(_ocr.predict(str(TMP))[0]["rec_texts"])


def digits(v: float) -> str:
    return re.sub(r"\D", "", f"{v:.2f}".rstrip("0").rstrip("."))


def match(k: str, t: str, value: float):
    if k.endswith("_count"):
        m = COUNT_RE.search(t)
        got = int(m.group(1)) if m else None
    else:
        m = AMT_RE.search(t)
        got = parse_amount(m.group(1)) if m else None
        if got is None:  # 手寫金額常落在「幣」「元」框外：取整行唯一一串數字
            nums = re.findall(r"\d[\d,，.．]*", t)
            got = parse_amount(nums[0]) if len(nums) == 1 else None
    return got is not None and abs(got - value) < 0.005, got


# 筆數欄：該節表格表頭／明細常見用語；金額欄：本行應含的節名
COUNT_CTX = {"land_count": "土地|地號", "building_count": "建物|房屋|建號", "ship_count": "船",
             "car_count": "汽車|廠牌|汽缸|機車", "aircraft_count": "航空|製造廠|國籍",
             "insurance_count": "保險|要保|保單"}
AMT_NAME = {"cash": "現金", "deposits": "存款", "securities_total": "有價", "stocks": "股票",
            "bonds": "債券", "funds": "基金", "other_securities": "其他有價", "valuables": "珠寶|古董|字畫",
            "virtual_assets": "擬", "claims": "債權", "debts": "債務", "business_investment": "事業"}


def section_context(decl_id: int, fields: dict) -> list[str]:
    out = []
    for k, f in fields.items():
        t = f.get("text") or ""
        # OCR 錯字（價權、竹務）常見，只在本行明確寫著別節名稱時才擋
        if k in AMT_NAME and t and not re.search(AMT_NAME[k], t) and any(
                re.search(v, t) for o, v in AMT_NAME.items() if o != k and o != "securities_total"):
            out.append(f"{k} 金額行是別節：{t[:30]}")
    cf = {k: f for k, f in fields.items() if k in COUNT_CTX and f.get("page") and f.get("box")}
    if not cf:
        return out
    pages = sorted({f["page"] for f in cf.values()} | {f["page"] - 1 for f in cf.values() if f["page"] > 1})
    res = dict(zip(pages, ocr([_R / "pages" / str(decl_id) / f"p{p:02d}.png" for p in pages])))
    lines = [(p, t, b) for p in pages for _, t, b in lines_in_order([res[p]])]
    for k, f in cf.items():
        cand = [j for j, (p, t, b) in enumerate(lines) if p == f["page"] and "筆" in t]
        if not cand:
            out.append(f"{k} 找不到筆數行")
            continue
        idx = min(cand, key=lambda j: abs(lines[j][2][1] - f["box"][1]))
        ctx = []
        for p, t, b in reversed(lines[:idx]):
            if p < f["page"] - 1 or re.search(r"總.報筆數|總.{1,2}[：:]\s*新", t):
                break
            ctx.append(t)
        if not re.search(COUNT_CTX[k], "".join(ctx)):
            out.append(f"{k}={f['value']:g} p{f['page']} 上方無該節表頭，節次存疑")
    return out


def check(decl_id: int) -> dict:
    p = ROOT / f"{decl_id}.json"
    d = json.loads(p.read_text())
    review, agreed = [], {}
    if any("≠" in x for x in d["problems"]) and not d.get("sections_ok"):
        review += [x for x in d["problems"] if "≠" in x]
    seq = [(f["page"], (f.get("box") or [0, 0])[1], k) for k, f in d["fields"].items() if f.get("box")]
    ranks = [ORDER.index(k) for _, _, k in sorted(seq)]
    if ranks != sorted(ranks) and not d.get("sections_ok"):
        review.append("欄位出現順序與節次不符，可能頁面方向混雜")
    for k, f in d["fields"].items():
        if f.get("method"):  # 已人工核對過
            agreed[k] = f
            continue
        im = Image.open(ROOT / "pages" / str(decl_id) / f"p{f['page']:02d}.png")
        x0, y0, x1, y1 = f["box"]
        crop = im.crop((max(0, int(x0) - 12), max(0, int(y0) - 10), min(im.width, int(x1) + 12), min(im.height, int(y1) + 10)))
        t = paddle(crop)
        ok, got = match(k, t, f["value"])
        kw = lambda x: sum(x.count(c) for c in "總申報筆數幣元額")
        t180 = paddle(crop.rotate(180)) if not ok else ""
        if not ok and (match(k, t180, f["value"])[0] or kw(t180) > kw(t) + 1):
            # 該頁 PNG 上下顛倒：Vision 讀得出但行序反了，節次可能配錯 → 要先 reorient 重抽
            review.append(f"upside_down p{f['page']}")
            continue
        if ok:
            agreed[k] = dict(f, method="vision_ocr+paddle_ocr", paddle_text=t)
        else:
            review.append(f"{k} Vision={f['value']} Paddle={got!r}（{t[-30:]}）")
    if not review and not d.get("sections_ok"):
        review += section_context(decl_id, {k: f for k, f in agreed.items() if f.get("box")})
    v = {k: f["value"] for k, f in agreed.items()}
    parts = ("stocks", "bonds", "funds", "other_securities")
    if "securities_total" in v and all(x in v for x in parts) and abs(sum(v[x] for x in parts) - v["securities_total"]) > 1 \
            and not d.get("printed_mismatch"):
        review.append("有價證券總額≠四項合計 ≠")
    blank = [k for k in ORDER if k not in agreed]
    d["dual"] = {"agreed": sorted(agreed), "review": review}
    if not review:
        d["fields"] = agreed
        d["missing"] = []
        d["blank_note"] = ("兩套 OCR 未讀出一致數字（手寫、空白或不清），未填：" + "、".join(LABEL[k] for k in blank)) if blank else None
        d["problems"] = []
        d["verified"] = True
    p.write_text(json.dumps(d, ensure_ascii=False, indent=1))
    return d


def resolve(decl_id: int, args: list[str]):
    """目視裁切圖後裁定：field=數值（人眼讀值，且與 Vision 或 Paddle 其一相同）、field=blank（不填）、
    sections=ok（已看整份裁切表確認節次對應正確）。裁定後重跑 check。"""
    p = ROOT / f"{decl_id}.json"
    d = json.loads(p.read_text())
    for a in args:
        k, v = a.split("=")
        if k == "sections":
            d["sections_ok"] = True
        elif v == "blank":
            d["fields"].pop(k, None)
        else:
            f = d["fields"].get(k, {"page": None, "box": None})
            d["fields"][k] = dict(f, value=float(v), method="visual+one_ocr")
    p.write_text(json.dumps(d, ensure_ascii=False, indent=1))
    return check(decl_id)


if __name__ == "__main__":
    if sys.argv[1] == "resolve":
        d = resolve(int(sys.argv[2]), sys.argv[3:])
        print(d["decl_id"], d["name"], d["dual"])
        sys.exit()
    for i in map(int, sys.argv[1:]):
        d = check(i)
        r = d["dual"]
        print(f"{i} {d['name']}：一致 {len(r['agreed'])} 欄" + (f"；待目視 {r['review']}" if r["review"] else "；verified"))
