"""財產申報總額交叉驗證：把某一節明細表最右欄（新臺幣總額）逐列加總，與該節總額比對。

只做算術核對，不轉錄明細（明細含家屬姓名、帳戶等，不進資料庫）。
做法：該節標題之後、「總申報筆數」之前，各行最右側的金額（x 在頁寬 70% 以右）。
頁面上下顛倒時行序會亂，對不上的一律列出來給人眼看，不自動改值。

用法：python scripts/asset_detail_check.py [decl_id ...]   （不給就跑全部已寫入的）
"""
import importlib.util
import json
import re
import sqlite3
import sys
from pathlib import Path

from PIL import Image

spec = importlib.util.spec_from_file_location("ext", Path(__file__).parent / "extract_asset_totals.py")
ext = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ext)

SECTIONS = {"deposits": "七", "debts": "十一"}
AMT = re.compile(r"^\s*-?([\d,，.．]+\d)\s*(?:[（(].*)?$")
NEXT_MAJOR = {"七": "八", "十一": "十二"}


def detail_sum(decl_id: int, field: str):
    sec = SECTIONS[field]
    paths = sorted((ext.ROOT / "pages" / str(decl_id)).glob("p*.png"))
    pages = ext.ocr(paths)
    on, vals = False, []
    for k, pg in enumerate(pages):
        W = Image.open(paths[k]).width
        # 「新臺幣總額或折合新臺幣總額」欄的左界；找不到就用頁寬 70%（外幣欄在它左邊，不能混進來）
        heads = [it["box"][0] for it in pg["items"] if re.search(r"折合新|新.幣總額或", it["t"])]
        colx = (min(heads) - 0.02 * W) if heads else 0.70 * W
        for it in sorted(pg["items"], key=lambda x: (x["box"][1], x["box"][0])):
            t = it["t"]
            m = ext.MAJOR_RE.match(t)
            if m and m.group(1) == sec:
                on = True
                continue
            if on and (re.search(r"筆數", t) or (m and m.group(1) == NEXT_MAJOR[sec])):
                return vals
            if on and it["box"][0] > colx:
                a = AMT.match(t.replace(" ", ""))
                if a:
                    v = ext.parse_amount(a.group(1))
                    if v is not None:
                        vals.append((k + 1, v))
    return vals if on else None


def main():
    conn = sqlite3.connect(ext.DB)
    ids = [int(x) for x in sys.argv[1:]] or [r[0] for r in conn.execute(
        "SELECT DISTINCT decl_id FROM asset_declaration_totals ORDER BY decl_id")]
    for did in ids:
        name = conn.execute("SELECT name FROM asset_declarations WHERE decl_id=?", (did,)).fetchone()[0]
        tot = dict(conn.execute("SELECT field, value FROM asset_declaration_totals WHERE decl_id=?", (did,)))
        for field in SECTIONS:
            if field not in tot:
                print(f"{did} {name} {field}: 未收錄")
                continue
            vals = detail_sum(did, field)
            if vals is None:
                print(f"{did} {name} {field}: 找不到節標題 → 人工看")
                continue
            s = round(sum(v for _, v in vals), 2)
            ok = abs(s - tot[field]) <= 1
            print(f"{did} {name} {field}: 總額 {tot[field]:,.2f} 明細 {len(vals)} 列 {s:,.2f} {'OK' if ok else '≠ 人工看'}")


if __name__ == "__main__":
    main()
