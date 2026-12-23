"""지식보관함 질의응답 기록·평가 (팀 시범 운영용).
AI 비서가 지식보관함을 근거로 답할 때마다 질문·답·근거를 남기고, 사용자가 👍/👎 로 평가한 결과를 모아
'어떤 질문에 틀리는지'를 관리자가 엑셀로 받아 볼 수 있게 함. PC(서버) 안에만 저장."""
import io
import json
import os
import time

import rag_engine

LOG = os.path.join(rag_engine.CACHE_DIR, "kb_qa_log.jsonl")


def log_answer(question: str, answer: str, sources, model: str) -> str:
    """답변 하나를 기록하고 기록 번호를 돌려줌. sources: [(번호, 파일, 쪽, 발췌)]"""
    qid = f"{time.time():.3f}"
    _append({"id": qid, "t": time.strftime("%Y-%m-%d %H:%M"), "q": question, "a": answer, "model": model,
             "src": [f"{os.path.basename(f)} {pg}" for _, f, pg, _ in sources]})
    return qid


def rate(qid: str, good: bool, note: str = ""):
    _append({"id": qid, "rate": "좋음" if good else "틀림", "note": note.strip()[:300],
             "t": time.strftime("%Y-%m-%d %H:%M")})


def _append(rec: dict):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def records() -> list:
    """질문별로 합친 기록 (마지막 평가가 우선), 최신순."""
    rows = {}
    try:
        with open(LOG, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if "q" in r:
                    rows[r["id"]] = {**r, "rate": "", "note": ""}
                elif r.get("id") in rows:
                    rows[r["id"]].update(rate=r["rate"], note=r.get("note", ""))
    except FileNotFoundError:
        pass
    return sorted(rows.values(), key=lambda r: r["id"], reverse=True)


def stats() -> dict:
    rs = records()
    return {"total": len(rs), "good": sum(r["rate"] == "좋음" for r in rs), "bad": sum(r["rate"] == "틀림" for r in rs)}


def to_xlsx() -> bytes:
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = "질의응답 기록"
    head = ["일시", "질문", "답변", "근거 문서", "평가", "의견", "AI 모델"]
    ws.append(head)
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="EDE7DF")
    for r in records():
        ws.append([ILLEGAL_CHARACTERS_RE.sub("", str(v)) for v in   # PDF에서 온 제어문자는 엑셀 저장을 막음
                   (r["t"], r["q"], r["a"], "\n".join(r["src"]), r["rate"], r["note"], r.get("model", ""))])
        for c in ws[ws.max_row]:
            if c.data_type == "f":                             # '=' 로 시작하는 글이 수식으로 바뀌지 않게
                c.data_type = "s"
    for col, w in zip("ABCDEFG", (16, 40, 80, 36, 8, 30, 22)):
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
        if row[4].value == "틀림":
            row[4].fill = PatternFill("solid", fgColor="F4CCCC")
    ws.freeze_panes = "B2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
