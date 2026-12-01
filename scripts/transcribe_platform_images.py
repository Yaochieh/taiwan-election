"""公報「圖片版政見」轉成文字政見（platforms），雙通道驗證。

圖源：data/downloads/platform_hires/hi{cid}.png（公報 PDF 同一區塊以 400 dpi 重新算圖，
  用像素比對 platform_sources.local_path 的 webp 找回位置）；沒有就用 webp。
通道 1：Claude 視覺逐行轉寫圖片（只抄字，不改寫、不補字）。
通道 2：同一張圖跑 Apple Vision OCR（scripts/tools/vision_ocr）。
檢查：(a) 每行字元 2-gram ≥ LINE_MIN 出現在 OCR、全部合計 ≥ TOTAL_MIN；
      (b) 把每行 OCR 對齊到轉寫全文，列出所有一兩字的「轉寫 vs OCR」不一致。
(a) 沒過或 (b) 有不一致 → 人工看圖裁定：用 --fix CID:原字串:改成 更正轉寫（記入 note），
再以 --accept CID 寫入。2026-12-01 首例：蔡易餘「數位孿生」轉寫讀成「學生」、OCR 讀成「攣生」。

用法：
  python scripts/transcribe_platform_images.py --winners 77 78 --dry-run
  python scripts/transcribe_platform_images.py --winners 77 78
  python scripts/transcribe_platform_images.py --cid 9050 --accept 9050
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "db.sqlite"
CACHE = ROOT / "data" / "downloads" / "platform_transcripts"
HIRES = ROOT / "data" / "downloads" / "platform_hires"
VISION = ROOT / "scripts" / "tools" / "vision_ocr"
MODEL = "claude-opus-5-5"
LINE_MIN = 0.8
TOTAL_MIN = 0.93

ENV = ROOT / ".env"
if ENV.exists():
    for line in ENV.read_text().splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

PROMPT = """這是台灣選舉公報上某位候選人的「政見」欄圖片。請逐字轉寫圖片上的文字。

規則：
- 只抄圖片上看得到的字，不改寫、不摘要、不補字、不更正錯字；看不清楚的字用「□」。
- 依閱讀順序（多欄時先左欄由上到下，再右欄），每一行或每一條列一行輸出；標題也各自一行。
- 條列符號（•、◆、♥、一、1. 等）照抄。
- 略過 QR code 與其說明文字、簽名或手寫字樣、裝飾圖案。
- 只輸出轉寫文字，不要任何說明。"""


def grams(s: str) -> list[str]:
    s = re.sub(r"[^\w]", "", s)
    return [s[i:i + 2] for i in range(len(s) - 1)]


def vision_ocr(path: Path) -> list[str]:
    out = subprocess.run([str(VISION), str(path)], capture_output=True, text=True, check=True).stdout
    return [it["t"] for it in json.loads(out.splitlines()[0])["items"]]


def disagreements(text: str, ocr_lines: list[str]) -> list[str]:
    """OCR 每行對齊到轉寫全文，列出長度相同的一兩字替換（轉寫／OCR）。"""
    import difflib
    norm = lambda x: re.sub(r"[^\w]", "", x)
    T = norm(text)
    out = []
    for o in {norm(x) for x in ocr_lines}:
        if len(o) < 5:
            continue
        mb = max(difflib.SequenceMatcher(None, o, T, autojunk=False).get_matching_blocks(), key=lambda b: b.size)
        if mb.size < 3:
            continue
        start = max(0, mb.b - mb.a - 3)
        seg = T[start:start + len(o) + 6]
        sm = difflib.SequenceMatcher(None, o, seg, autojunk=False)
        if sum(b.size for b in sm.get_matching_blocks()) < 0.75 * len(o):
            continue
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "replace" and i2 - i1 == j2 - j1 <= 2 and i1 > 0 and i2 < len(o):
                out.append(f"{seg[max(0, j1 - 4):j1]}[{seg[j1:j2]}／OCR {o[i1:i2]}]{seg[j2:j2 + 4]}")
    return sorted(set(out))


def transcribe(client, path: Path) -> str:
    im = Image.open(path).convert("RGB")
    buf = io.BytesIO()
    im.save(buf, "PNG")
    msg = client.messages.create(
        model=MODEL, max_tokens=4000,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                         "data": base64.b64encode(buf.getvalue()).decode()}},
            {"type": "text", "text": PROMPT},
        ]}],
    )
    return "".join(b.text for b in msg.content if b.type == "text").strip()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--winners", type=int, nargs="*", default=[], help="election_id：只做當選人")
    ap.add_argument("--cid", type=int, nargs="*", default=[])
    ap.add_argument("--accept", type=int, nargs="*", default=[], help="人工對圖確認過、允許寫入的 candidate_id")
    ap.add_argument("--fix", nargs="*", default=[], help="CID:原字串:改成（人工看圖裁定）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(DB)
    where, params = [], []
    if args.winners:
        where.append(f"""ps.candidate_id IN (SELECT candidate_id FROM election_results
                         WHERE elected=1 AND election_id IN ({','.join('?' * len(args.winners))}))""")
        params += args.winners
    if args.cid:
        where.append(f"ps.candidate_id IN ({','.join('?' * len(args.cid))})")
        params += args.cid
    rows = conn.execute(f"""
        SELECT ps.source_id, ps.candidate_id, ps.election_id, c.name, ps.url, ps.local_path, ps.ocr_text
        FROM platform_sources ps JOIN candidates c USING (candidate_id)
        WHERE ps.source_type='image_platform' AND ({' OR '.join(where) or '1'})
          AND NOT EXISTS (SELECT 1 FROM platforms p WHERE p.candidate_id=ps.candidate_id
                          AND p.election_id=ps.election_id)
        ORDER BY ps.candidate_id, ps.local_path""", params).fetchall()
    print(f"{len(rows)} 張圖")

    fixes: dict[int, list[tuple[str, str]]] = {}
    for f in args.fix:
        c, a, b = f.split(":", 2)
        fixes.setdefault(int(c), []).append((a, b))

    client = None
    for sid, cid, eid, name, url, local, ocr in rows:
        img = HIRES / f"hi{cid}.png"
        img = img if img.exists() else ROOT / local
        cache = CACHE / f"{cid}_{img.stem}.txt"
        if cache.exists():
            text = cache.read_text(encoding="utf-8")
        else:
            if client is None:
                from anthropic import Anthropic
                client = Anthropic()
            text = transcribe(client, img)
            cache.write_text(text, encoding="utf-8")
        applied = []
        for a, b in fixes.get(cid, []):
            if text.count(a) != 1:
                sys.exit(f"--fix {cid}:{a}:{b} 原字串出現 {text.count(a)} 次，需唯一")
            text = text.replace(a, b)
            applied.append(f"{a}→{b}")
        ocr_lines = vision_ocr(img) if img.parent == HIRES else (ocr or "").splitlines()
        ocr = "\n".join(ocr_lines)
        diffs = disagreements(text, ocr_lines)
        ocr_grams = set(grams(ocr or ""))
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        hit = tot = 0
        bad = []
        for ln in lines:
            g = grams(ln)
            h = sum(x in ocr_grams for x in g)
            hit, tot = hit + h, tot + len(g)
            if g and h / len(g) < LINE_MIN:
                bad.append(f"{ln}（{h}/{len(g)}）")
        ratio = hit / tot if tot else 0
        ok = (ratio >= TOTAL_MIN and not bad and not diffs) or cid in args.accept
        print(f"\n{'✓' if ok else '✗'} {cid} {name}：{len(lines)} 行，2-gram 對上 OCR {ratio:.0%}"
              + (f"；人工更正 {'、'.join(applied)}" if applied else ""))
        for b in bad:
            print("   ? 行對不上", b)
        for d in diffs:
            print("   ? 字不一致", d)
        if args.dry_run or not ok:
            continue
        note = (f"[公報圖片轉寫 {date.today()}；LLM（{MODEL}）視覺逐行轉寫，"
                f"對 Apple Vision OCR 2-gram 重疊 {ratio:.0%}"
                + (f"；{len(bad)} 行 OCR 對不上、{len(diffs)} 處字不一致，人工對圖確認" if bad or diffs else "")
                + (f"；人工看圖更正：{'、'.join(applied)}" if applied else "") + "]")
        content = "\n".join(lines)
        cur = conn.execute(
            """INSERT INTO platforms (candidate_id, election_id, seq, content, content_raw, source_url, note)
               VALUES (?,?,1,?,?,?,?)""", (cid, eid, content, content, url, note))
        conn.execute("UPDATE platform_sources SET platform_id=? WHERE source_id=?", (cur.lastrowid, sid))
        conn.commit()
    conn.close()


if __name__ == "__main__":
    main()
