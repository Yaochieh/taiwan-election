"""財產申報合計：第二套 OCR（PaddleOCR）逐欄複核 Apple Vision 抽到的值（2026-12-21 起用於議員）。

    python scripts/asset_dual_ocr.py <decl_id>...

前提：已跑 `extract_asset_totals.py extract <id>`（Vision 整頁 OCR → <id>.json）。
每個 Vision 抽到的欄位，裁出該行原圖給 PaddleOCR 重讀；兩套讀到同一串數字才收
（method = vision_ocr+paddle_ocr）。以下情況整份不自動收，列進 review 清單給人眼看：
  - Paddle 讀到的數字與 Vision 不同
  - extract 已標「≠」問題（同欄兩值、節次順序不對、有價證券總額≠四項合計）
  - 欄位出現順序與申報表節次順序不符（頁面方向混雜時節次會配錯，例：吳淑瑾）
兩套都讀不到的欄位不填（手寫、空白都可能），欄名記進 blank_note。
使用者 2026-12-21 同意：議員改「兩套 OCR 一致即收、有疑義才目視」，縣市長仍是逐欄目視。
"""
import json
import re
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))
from extract_asset_totals import parse_amount  # noqa: E402

ROOT = Path("data/downloads/asset_totals")
TMP = ROOT / "_dual.png"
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


def check(decl_id: int) -> dict:
    p = ROOT / f"{decl_id}.json"
    d = json.loads(p.read_text())
    review, agreed = [], {}
    if any("≠" in x for x in d["problems"]):
        review += [x for x in d["problems"] if "≠" in x]
    seq = [(f["page"], (f.get("box") or [0, 0])[1], k) for k, f in d["fields"].items() if f.get("box")]
    ranks = [ORDER.index(k) for _, _, k in sorted(seq)]
    if ranks != sorted(ranks):
        review.append("欄位出現順序與節次不符，可能頁面方向混雜")
    for k, f in d["fields"].items():
        if f.get("method"):  # 已人工核對過
            agreed[k] = f
            continue
        im = Image.open(ROOT / "pages" / str(decl_id) / f"p{f['page']:02d}.png")
        x0, y0, x1, y1 = f["box"]
        crop = im.crop((max(0, int(x0) - 12), max(0, int(y0) - 10), min(im.width, int(x1) + 12), min(im.height, int(y1) + 10)))
        t = paddle(crop)
        if k.endswith("_count"):
            m = COUNT_RE.search(t)
            got = m.group(1) if m else None
            ok = got is not None and int(got) == int(f["value"])
        else:
            m = AMT_RE.search(t)
            got = parse_amount(m.group(1)) if m else None
            if got is None:  # 手寫金額常落在「幣」「元」框外：取整行唯一一串數字
                nums = re.findall(r"\d[\d,，.．]*", t)
                got = parse_amount(nums[0]) if len(nums) == 1 else None
            ok = got is not None and abs(got - f["value"]) < 0.005
        if ok:
            agreed[k] = dict(f, method="vision_ocr+paddle_ocr", paddle_text=t)
        else:
            review.append(f"{k} Vision={f['value']} Paddle={got!r}（{t[-30:]}）")
    v = {k: f["value"] for k, f in agreed.items()}
    parts = ("stocks", "bonds", "funds", "other_securities")
    if "securities_total" in v and all(x in v for x in parts) and abs(sum(v[x] for x in parts) - v["securities_total"]) > 1:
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


if __name__ == "__main__":
    for i in map(int, sys.argv[1:]):
        d = check(i)
        r = d["dual"]
        print(f"{i} {d['name']}：一致 {len(r['agreed'])} 欄" + (f"；待目視 {r['review']}" if r["review"] else "；verified"))
