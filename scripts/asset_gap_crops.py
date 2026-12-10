"""財產申報總額：自動抽取缺漏欄位的補件工具（extract_asset_totals.py 的輔助）。

對每份申報 json 的 missing 欄位，依節次找出該行（標題或「總申報筆數」），
裁出原圖、單獨再跑一次 OCR（單行辨識常比整頁準），輸出：
  data/downloads/asset_totals/<decl_id>_gaps.png    左欄＝欄位名＋單行 OCR 結果，右欄＝原圖
  data/downloads/asset_totals/<decl_id>_gaps.json   {field: {"ocr": 值或 null, "page", "box", "text"}}
人眼核對後，用 fill 子命令把「單行 OCR 值＝人眼讀值」的欄位寫回 json（method 記 crop_ocr+visual）。
"""
import importlib.util
import json
import re
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

spec = importlib.util.spec_from_file_location("ext", "scripts/extract_asset_totals.py")
ext = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ext)
ROOT = ext.ROOT
SECTION_OF = {v: k for k, v in ext.AMOUNT_BY_SECTION.items()} | {v: k for k, v in ext.COUNT_BY_SECTION.items()}
SECTION_OF["valuables"] = ("九", None)


def find_lines(decl_id: int, pages: list[dict], missing: set[str]):
    out = {}
    major, minor = None, None
    for pno, text, box in ext.lines_in_order(pages):
        hm = ext.MAJOR_RE.match(text)
        if hm and hm.group(1) == "十三":
            break
        if hm:
            major, minor = hm.group(1), None
        else:
            sm = ext.MINOR_RE.match(text)
            if sm and major in ("二", "八", "九"):
                minor = int(sm.group(1))
        key = (major, minor)
        is_header = bool(hm or ext.MINOR_RE.match(text))
        for f in missing:
            if f in out:
                continue
            if f.endswith("_count"):
                if SECTION_OF[f] == key and re.search(r"筆數", text):
                    out[f] = (pno, text, box)
            elif is_header and SECTION_OF[f] == key:
                out[f] = (pno, text, box)
    return out


def gaps(decl_id: int):
    d = json.loads((ROOT / f"{decl_id}.json").read_text())
    paths = sorted((ROOT / "pages" / str(decl_id)).glob("p*.png"))
    pages = ext.ocr(paths)
    found = find_lines(decl_id, pages, set(d["missing"]))
    font = ImageFont.load_default(size=26)
    rows, res = [], {}
    tmp = ROOT / "_crop.png"
    for f in d["missing"]:
        if f not in found:
            res[f] = {"ocr": None, "page": None, "note": "找不到該節"}
            continue
        pno, text, box = found[f]
        img = Image.open(paths[pno - 1])
        x0, y0, x1, y1 = box
        crop = img.crop((max(0, x0 - 20), max(0, y0 - 15), min(img.width, max(x1, x0 + 1400) + 20), min(img.height, y1 + 15)))
        crop.save(tmp)
        t2 = "".join(it["t"] for it in sorted(ext.ocr([tmp])[0]["items"], key=lambda x: x["box"][0]))
        val = None
        m = ext.AMT_RE.search(t2)
        if m:
            val = ext.parse_amount(m.group(1))
        c = ext.COUNT_RE.search(t2)
        if f.endswith("_count") and c:
            val = int(c.group(1))
        res[f] = {"ocr": val, "page": pno, "box": box, "text": t2}
        rows.append((f"{f}  OCR={val}  p{pno}", crop))
    tmp.unlink(missing_ok=True)
    (ROOT / f"{decl_id}_gaps.json").write_text(json.dumps(res, ensure_ascii=False, indent=1))
    if rows:
        W = 560 + max(c.width for _, c in rows)
        sheet = Image.new("RGB", (W, sum(c.height + 10 for _, c in rows)), "white")
        dr = ImageDraw.Draw(sheet)
        y = 0
        for label, c in rows:
            dr.text((4, y + 6), label, fill="blue", font=font)
            sheet.paste(c, (560, y))
            y += c.height + 10
        sheet.save(ROOT / f"{decl_id}_gaps.png")
    return res


def fill(decl_id: int, visual: dict):
    """visual：人眼讀值 {field: value}。只有與單行 OCR 相同才寫回。"""
    d = json.loads((ROOT / f"{decl_id}.json").read_text())
    g = json.loads((ROOT / f"{decl_id}_gaps.json").read_text())
    for f, v in visual.items():
        if g.get(f, {}).get("ocr") is None or abs(g[f]["ocr"] - v) > 0.001:
            print(f"{decl_id} {f}：單行 OCR={g.get(f, {}).get('ocr')} 與人眼 {v} 不符，不寫")
            continue
        d["fields"][f] = {"value": v, "page": g[f]["page"], "box": g[f]["box"], "text": g[f]["text"],
                          "method": "crop_ocr+visual"}
        d["missing"].remove(f)
    (ROOT / f"{decl_id}.json").write_text(json.dumps(d, ensure_ascii=False, indent=1))
    print(decl_id, "缺", d["missing"])


if __name__ == "__main__":
    if sys.argv[1] == "gaps":
        for i in map(int, sys.argv[2:]):
            r = gaps(i)
            print(i, {k: v["ocr"] for k, v in r.items()})
    elif sys.argv[1] == "fill":
        fill(int(sys.argv[2]), json.loads(sys.argv[3]))
