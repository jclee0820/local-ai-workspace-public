"""데이터 처리 (파이썬 바이브코딩) — 올린 엑셀·CSV 를 말로 시킨 대로 AI 가 파이썬 코드로 처리하고, 결과 파일을 돌려준다.

안전 울타리 (Docker 없이 Windows 에서 쓰는 방식이라 '완전한 격리'는 아님 — 실수·사고 방지 수준)
1) 실행 전 코드 검사(AST): 허용한 라이브러리만 import, eval/exec/__import__·밑줄 두 개 속성 등 금지
2) 실행 중 감시(sys.addaudithook — 한 번 걸면 끌 수 없음):
   - 파일 쓰기·지우기·이름 바꾸기는 작업 폴더 안에서만, 읽기는 작업 폴더와 파이썬 설치 폴더만
   - 다른 프로그램 실행·인터넷 접속·레지스트리·DLL 불러오기 금지
3) 별도 프로세스, 임시 작업 폴더(입력 파일 사본), 최소 환경 변수, 시간 제한(기본 120초)
"""
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

TIMEOUT = 120
OUT_DIR = "결과"
ALLOWED_IMPORTS = {"pandas", "numpy", "openpyxl", "scipy", "math", "statistics", "datetime", "re", "json", "csv",
                   "collections", "itertools", "functools", "decimal", "fractions", "string", "textwrap",
                   "unicodedata", "calendar", "io", "os", "pathlib", "glob", "copy", "operator", "random", "time",
                   "zoneinfo", "warnings", "typing", "dataclasses", "difflib", "heapq", "bisect", "docx"}
BANNED_CALLS = {"eval", "exec", "compile", "__import__", "globals", "locals", "vars", "breakpoint", "input",
                "help", "exit", "quit", "memoryview", "setattr", "delattr"}
# 감시(audit)에 잡히지 않고 파일을 직접 여는 통로(lxml)와 실행 환경 내부를 들여다보는 이름
BANNED_ATTRS = {"etree", "getroottree", "_getframe", "f_globals", "f_back", "tb_frame", "gi_frame"}
MAX_STDOUT = 20 * 2**20
DATA_EXT = (".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".txt", ".json", ".docx")


# ------------------------------------------------------------------ 1) 실행 전 코드 검사
def check_code(code: str):
    """문제 목록(빈 목록이면 통과)."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"문법 오류: {e.msg} (줄 {e.lineno})"]
    bad = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name.split(".")[0] not in ALLOWED_IMPORTS:
                    bad.append(f"허용하지 않은 라이브러리: {a.name}")
        elif isinstance(n, ast.ImportFrom):
            if (n.module or "").split(".")[0] not in ALLOWED_IMPORTS or n.level:
                bad.append(f"허용하지 않은 라이브러리: {n.module}")
            elif (n.module or "").startswith("openpyxl.xml") or any(a.name in BANNED_ATTRS for a in n.names):
                bad.append(f"쓸 수 없는 기능: {n.module} 의 XML 직접 처리")
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in BANNED_CALLS:
            bad.append(f"쓸 수 없는 기능: {n.func.id}()")
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "getattr" and len(n.args) > 1 \
                and not (isinstance(n.args[1], ast.Constant) and isinstance(n.args[1].value, str)
                         and not n.args[1].value.startswith("_")):
            bad.append("getattr 는 밑줄로 시작하지 않는 고정 이름에만 쓸 수 있습니다")
        elif isinstance(n, ast.Attribute) and (n.attr.startswith("__") or n.attr in BANNED_ATTRS):
            bad.append(f"쓸 수 없는 속성: {n.attr}")
        elif isinstance(n, ast.Name) and n.id.startswith("__") and n.id not in ("__name__",):
            bad.append(f"쓸 수 없는 이름: {n.id}")
    return sorted(set(bad))


# ------------------------------------------------------------------ 2) 실행 중 감시 (자식 프로세스 첫머리에서 실행)
GUARD = r'''
import sys, os, runpy
WD = os.path.realpath(os.getcwd())
import pandas, numpy, openpyxl                     # 필요한 DLL 을 감시 전에 미리 불러 둠
try:
    import scipy.stats
except Exception:
    pass
try:
    import docx
except Exception:
    pass
ROOTS = sorted({os.path.realpath(p) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix,
                                             os.path.dirname(os.__file__))})
DENY = ("subprocess.", "os.system", "os.startfile", "os.spawn", "os.exec", "os.posix_spawn", "os.kill", "os.fork",
        "socket.", "urllib.", "http.", "ftplib.", "smtplib.", "ctypes.", "winreg.", "_winapi.", "msvcrt.",
        "webbrowser.", "os.add_dll_directory", "sys.settrace", "sys.setprofile", "code.__new__", "cpython.run_")
PATH_W = ("os.remove", "os.unlink", "os.rmdir", "os.rename", "os.replace", "os.mkdir", "os.chmod", "os.symlink",
          "os.link", "os.truncate", "shutil.", "os.utime")
PATH_R = ("os.listdir", "os.scandir", "glob.glob", "os.chdir")
def _make_hook(WD, ROOTS, DENY, PATH_W, PATH_R, realpath=os.path.realpath, fsdecode=os.fsdecode, sep=os.sep,
               PathLike=os.PathLike, WFLAGS=os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
    # 필요한 함수·값을 미리 붙잡아 둠: 작업 코드가 os.path.realpath 등을 바꿔도 감시가 흔들리지 않게
    def _in(p, roots):
        if isinstance(p, int):
            return True
        try:
            rp = realpath(fsdecode(p))
        except Exception:
            return False
        return any(rp == r or rp.startswith(r + sep) for r in roots)
    def hook(ev, args):
        if ev.startswith(DENY):
            raise PermissionError(f"안전 울타리: '{ev}' 는 쓸 수 없습니다 (프로그램 실행·인터넷·시스템 접근 금지)")
        if ev == "open":
            path, mode = args[0], (args[1] or "")
            flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0      # os.open 은 mode 없이 flags 로만 옴
            if any(c in str(mode) for c in "wax+") or flags & WFLAGS:
                if not _in(path, [WD]):
                    raise PermissionError(f"안전 울타리: 작업 폴더 밖에는 쓸 수 없습니다 ({path})")
            elif not _in(path, [WD] + ROOTS):
                raise PermissionError(f"안전 울타리: 작업 폴더 밖 파일은 읽을 수 없습니다 ({path})")
        elif ev.startswith(PATH_W):
            for a in args[:2]:
                if isinstance(a, (str, bytes, PathLike)) and not _in(a, [WD]):
                    raise PermissionError(f"안전 울타리: 작업 폴더 밖은 바꿀 수 없습니다 ({a})")
        elif ev.startswith(PATH_R):
            a = args[0] if args else "."
            if isinstance(a, (str, bytes, PathLike)) and not _in(a or ".", [WD] + ROOTS):
                raise PermissionError(f"안전 울타리: 작업 폴더 밖은 볼 수 없습니다 ({a})")
    return hook
sys.dont_write_bytecode = True
sys.addaudithook(_make_hook(WD, ROOTS, DENY, PATH_W, PATH_R))
sys.argv = ["작업.py"]
runpy.run_path(os.path.join(WD, "_lai_job.py"), run_name="__main__")
'''


def _kill_tree(proc):
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=15,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def _tail(f, n):
    size = f.seek(0, 2)
    f.seek(max(0, size - n))
    return f.read()


def execute(code: str, files: dict, timeout: int = TIMEOUT):
    """files: {이름: bytes}. 반환 {'ok', 'stdout', 'error', 'outputs': {이름: bytes}, 'sec', 'blocked'}"""
    res = {"ok": False, "stdout": "", "error": "", "outputs": {}, "sec": 0.0, "blocked": False}
    bad = check_code(code)
    if bad:
        res.update(error="실행 전 검사에서 막힘:\n- " + "\n- ".join(bad), blocked=True)
        return res
    wd = tempfile.mkdtemp(prefix="lai_code_")
    try:
        for name, data in files.items():
            with open(os.path.join(wd, os.path.basename(name)), "wb") as f:
                f.write(data)
        os.makedirs(os.path.join(wd, OUT_DIR), exist_ok=True)
        os.makedirs(os.path.join(wd, "_tmp"), exist_ok=True)
        with open(os.path.join(wd, "_lai_job.py"), "w", encoding="utf-8") as f:
            f.write(code)
        with open(os.path.join(wd, "_lai_guard.py"), "w", encoding="utf-8") as f:
            f.write(GUARD)
        env = {"SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"), "PYTHONIOENCODING": "utf-8",
               "PYTHONUTF8": "1", "TEMP": os.path.join(wd, "_tmp"), "TMP": os.path.join(wd, "_tmp"),
               "PATH": os.path.dirname(sys.executable), "OPENBLAS_NUM_THREADS": "2", "OMP_NUM_THREADS": "2"}
        t0 = time.time()
        # 화면 출력은 파일로 받아 크기를 살핌: 끝없이 print 하는 코드가 앱의 메모리를 다 쓰지 않게
        with tempfile.TemporaryFile() as fo, tempfile.TemporaryFile() as fe:
            proc = subprocess.Popen([sys.executable, "-I", "-X", "utf8", os.path.join(wd, "_lai_guard.py")], cwd=wd, env=env,
                                    stdout=fo, stderr=fe, stdin=subprocess.DEVNULL,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            while True:
                try:
                    proc.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if time.time() - t0 > timeout:
                    res["error"] = f"{timeout}초 안에 끝나지 않아 멈췄습니다 (끝없이 반복하는 코드이거나 데이터가 너무 큽니다)."
                elif os.fstat(fo.fileno()).st_size + os.fstat(fe.fileno()).st_size > MAX_STDOUT:
                    res["error"] = "화면 출력(print)이 너무 많아 멈췄습니다 (끝없이 반복하는 코드일 수 있습니다)."
                if res["error"]:
                    _kill_tree(proc)
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    break
            out, err = _tail(fo, 80000), _tail(fe, 80000)
        res["sec"] = round(time.time() - t0, 1)
        res["stdout"] = out.decode("utf-8", "replace")[-20000:]
        e = err.decode("utf-8", "replace")
        if not res["error"] and proc.returncode != 0:
            res["error"] = _short_tb(e)
            res["blocked"] = "안전 울타리" in e
        total = 0
        od = os.path.join(wd, OUT_DIR)
        for root, _, names in os.walk(od):
            for n in sorted(names):
                p = os.path.join(root, n)
                total += os.path.getsize(p)
                if total > 50 * 2**20:
                    res["error"] = (res["error"] + "\n결과 파일이 50MB를 넘어 일부만 받았습니다.").strip()
                    break
                with open(p, "rb") as f:
                    res["outputs"][os.path.relpath(p, od).replace("\\", "/")] = f.read()
        res["ok"] = not res["error"]
    finally:
        shutil.rmtree(wd, ignore_errors=True)
    return res


def _short_tb(err: str) -> str:
    """트레이스백에서 감시 코드 부분을 빼고, 사용자 코드 줄 번호와 마지막 오류만 남김."""
    lines = err.strip().splitlines()
    keep, take = [], False
    for l in lines:
        if "_lai_job.py" in l:
            take = True
        if take:
            keep.append(l.replace(os.sep, "/").split("/_lai_job.py")[-1] if "_lai_job.py" in l else l)
    txt = "\n".join(keep[-12:]) if keep else "\n".join(lines[-6:])
    return txt.replace('", line', '줄').strip() or "알 수 없는 오류로 멈췄습니다."


# ------------------------------------------------------------------ 입력 파일 미리보기 (AI 에게 보여 줄 구조)
def describe(files: dict, limit: int = 6000) -> str:
    """파일이 많아도 이름은 모두 남기고, 미리보기 분량을 파일 수에 맞춰 나눔."""
    import io
    import pandas as pd
    each = max(500, limit // max(1, len(files)))
    parts, used = [], 0
    for name, data in files.items():
        low = name.lower()
        head = f"■ 파일 '{name}' ({len(data):,}바이트)"
        if used + each > limit + 500:
            parts.append(head + " — 미리보기 생략 (위 파일들과 같은 양식인지 코드에서 확인)")
            continue
        try:
            if low.endswith((".csv", ".tsv")):
                enc, sep = _encoding(data), "\t" if low.endswith(".tsv") else ","
                rows, skip = _csv_head(data, enc, sep)
                raw = pd.DataFrame(rows)
                n = len(data.decode(enc, "replace").splitlines())
                part = (f"{head}\n읽는 법: pd.read_csv('{name}', encoding='{enc}'" + (", sep='\\t'" if sep == "\t" else "")
                        + (f", skiprows={skip}" if skip else "") + f")  · 약 {n:,}줄"
                        + (f" · 위 {skip}줄은 제목으로 보임" if skip else "")
                        + f"\n앞 8줄(머리글 판단용, header=None 로 읽은 모습):\n{raw.to_string(max_colwidth=24)}")
            elif low.endswith((".xlsx", ".xlsm", ".xls")):
                xl = pd.ExcelFile(io.BytesIO(data))
                sub = [f"{head}\n시트: {xl.sheet_names}"]
                for sh in xl.sheet_names[:4]:
                    full = xl.parse(sh, header=None, dtype=str)
                    if full.empty:
                        sub.append(f"- 시트 '{sh}' (빈 시트)")
                        continue
                    sub.append(f"- 시트 '{sh}' (약 {len(full):,}행) 앞 8줄 (header=None 로 읽은 모습):\n"
                               f"{full.head(8).to_string(max_colwidth=24)}")
                part = "\n".join(sub)
            elif low.endswith(".docx"):
                part = f"{head}\n워드 문서 — python-docx(import docx)로 읽으세요."
            else:
                enc = _encoding(data)
                part = f"{head}\n읽는 법: open('{name}', encoding='{enc}')\n앞부분:\n{data.decode(enc, 'replace')[:1500]}"
        except Exception as e:
            part = f"{head}\n(미리보기 실패: {e})"
        part = part[:each]
        parts.append(part)
        used += len(part)
    return "\n\n".join(parts)


def _csv_head(data, enc, sep, n=8):
    """앞 n줄(칸 수가 달라도 버리지 않음)과, 표 위에 붙은 제목 줄 수."""
    import csv
    import io
    from itertools import islice
    rows = list(islice(csv.reader(io.StringIO(data.decode(enc, "replace")), delimiter=sep), n))
    fill = [sum(bool(c.strip()) for c in r) for r in rows]
    skip = next((i for i, k in enumerate(fill) if k == max(fill)), 0) if fill and max(fill) > 1 else 0
    return rows, skip if all(k <= 1 for k in fill[:skip]) else 0


def _encoding(data) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):                    # 엑셀 '유니코드 텍스트'
        return "utf-16"
    return next((e for e in ("utf-8-sig", "cp949") if _decodes(data, e)), "utf-8-sig")


def _decodes(data, enc):
    import codecs
    try:                                                       # 앞부분만 볼 때 글자 중간에서 잘려도 오류로 보지 않게
        codecs.getincrementaldecoder(enc)().decode(data[:200000], len(data) <= 200000)
        return True
    except UnicodeDecodeError:
        return False


# ------------------------------------------------------------------ AI 에게 코드 받기
SYS = f"""당신은 공공기관 직원의 엑셀·CSV 자료를 처리해 주는 파이썬 개발자입니다. 요청을 처리하는 파이썬 3.12 코드 한 개를 씁니다.
[규칙]
1. 입력 파일은 현재 폴더에 있습니다. 파일 이름은 아래 [입력 파일]에 적힌 그대로 쓰고, 입력 파일은 고치지 않습니다.
2. 결과 파일은 반드시 '{OUT_DIR}' 폴더에 저장합니다: os.makedirs('{OUT_DIR}', exist_ok=True). 파일 이름은 한국어로 알기 쉽게.
3. 쓸 수 있는 라이브러리: pandas, numpy, openpyxl, scipy, python-docx(import docx)와 파이썬 기본 모듈(math, datetime, re, json, csv, collections, os, pathlib 등).
   인터넷 접속·다른 프로그램 실행·현재 폴더 밖 파일 접근·eval/exec 는 쓰지 않습니다(막혀 있음). matplotlib 은 없습니다.
4. 엑셀 결과는 pandas 의 to_excel(engine='openpyxl')로 저장하고, 차트가 필요하면 openpyxl.chart(BarChart, LineChart, PieChart)로 엑셀 안에 차트를 넣습니다.
   엑셀 머리글은 굵게, 열 너비는 내용에 맞게, 숫자는 천 단위 쉼표 서식('#,##0')을 씁니다.
5. 미리보기를 보고 실제 머리글이 몇 번째 줄인지 판단해 header= 를 정합니다(공문서 엑셀은 위에 제목 줄이 있는 경우가 많음).
   숫자 열이 글자로 읽히면(예: '1,250,000') 먼저 쉼표·공백·'원'을 지운 뒤 숫자로 바꿉니다:
   df[c] = pd.to_numeric(df[c].astype(str).str.replace(r'[,\\s원]', '', regex=True), errors='coerce').
   바꾼 뒤 값이 모두 비거나 0이면 읽는 방법이 틀린 것이니 fillna(0) 로 덮지 말고 원인을 고칩니다.
6. 마지막에 print 로 한국어 요약을 출력합니다: 처리한 행 수, 핵심 수치(합계·건수 등), 만든 결과 파일 이름.
7. openpyxl 로 서식·색을 넣을 때 열 위치를 숫자로 짐작하지 말고, 1행 머리글에서 열 이름으로 열 번호를 찾아 씁니다
   (예: col = {{c.value: c.column for c in ws[1]}}['집행률(%)']). 비율·평균은 round 로 소수 자리를 정리합니다.
8. 설명 없이 ```python 코드 블록 하나만 출력합니다. 코드는 간결하게(150줄 이내), 주석은 짧은 한국어."""


def extract_code(text: str) -> str:
    m = re.search(r"```(?:python|py)?\s*\n(.*?)```", text or "", re.S)
    if m:
        return m.group(1).strip() + "\n"
    if "```" in (text or ""):
        return re.sub(r"^(?:python|py)?\s*\n", "", text.split("```", 1)[1]).strip() + "\n"
    return (text or "").strip() + "\n" if re.search(r"^\s*(import|from)\s", text or "", re.M) else ""


def _ask(chat_fn, user, stream_callback=None):
    out = chat_fn([{"role": "system", "content": SYS}, {"role": "user", "content": user}],
                  {"temperature": 0.1, "num_predict": 3000}, stream_callback=stream_callback)
    code = extract_code(out)
    if not code.strip():
        raise ValueError("AI 답에서 파이썬 코드를 찾지 못했습니다. 다시 시도해 주세요.")
    return code


def read_tables(name: str, data: bytes, nrows=None):
    """결과 파일 → ({시트: 표}, 차트가 있는 시트들). 엑셀 수식은 아직 계산 전이라 값 대신 수식 글자를 그대로 보여 줌."""
    import io
    import pandas as pd
    if name.lower().endswith(".csv"):
        return {"": pd.read_csv(io.BytesIO(data), encoding=_encoding(data), nrows=nrows)}, set()
    import openpyxl
    wb, out, charts = openpyxl.load_workbook(io.BytesIO(data)), {}, set()
    for ws in wb.worksheets:
        rows = [list(r) for r in ws.iter_rows(values_only=True, max_row=min(ws.max_row, nrows + 1) if nrows else None)]
        if ws._charts or ws._images:
            charts.add(ws.title)
        cols, seen = [], {}
        for i, c in enumerate(rows[0] if rows else []):
            c = f"Unnamed: {i}" if c is None else str(c)
            seen[c] = seen.get(c, 0) + 1
            cols.append(c if seen[c] == 1 else f"{c}.{seen[c] - 1}")
        out[ws.title] = pd.DataFrame(rows[1:], columns=cols)
    return out, charts


# 비어 있으면 이상한 열(숫자가 들어갈 이름). '비고'·'의견'처럼 비어 있어도 되는 열은 문제 삼지 않음
_NUM_COL = re.compile(r"(액|금|수|율|률|계|균|량|비용|예산|%|건|원|시간)\s*(\([^)]*\))?\s*$")


def sanity(outputs: dict):
    """결과 엑셀·CSV 의 흔한 '조용한 오류' 점검: 숫자처럼 보여야 할 열이 전부 0·빈칸, 표가 비어 있음."""
    import pandas as pd
    warn = []
    for fn, data in outputs.items():
        if not fn.lower().endswith((".csv", ".xlsx", ".xlsm")):
            continue
        try:
            sheets, charts = read_tables(fn, data)
        except Exception as e:
            warn.append(f"'{fn}' 을 열 수 없습니다: {e}")
            continue
        for sn, df in sheets.items():
            where = f"'{fn}'" + (f" 시트 '{sn}'" if sn else "")
            if df.empty or df.dropna(how="all").empty:
                if sn not in charts:
                    warn.append(f"{where} 에 내용이 없습니다.")
                continue
            if len(df) < 2:
                continue
            for i, c in enumerate(df.columns):
                col = df.iloc[:, i]
                if str(c).startswith("Unnamed"):
                    continue
                num = pd.to_numeric(col, errors="coerce")
                if col.isna().all():
                    if _NUM_COL.search(str(c)):
                        warn.append(f"{where} 의 '{c}' 열이 모두 비어 있습니다.")
                elif num.notna().sum() == col.notna().sum() and (num.fillna(0) == 0).all():
                    warn.append(f"{where} 의 '{c}' 열 값이 모두 0입니다 — 숫자를 잘못 읽었을 가능성이 큽니다.")
    return warn[:8]


def run(task: str, files: dict, chat_fn, progress=None, stream_callback=None, auto_fix=2, base_code=None):
    """요청 → 코드 → 실행 → 오류면 고쳐서 다시 실행. 고치다 나빠지면 그전까지 가장 나은 결과를 돌려줌.
    base_code 를 주면 그 코드를 task 대로 고침. 반환 {'code', 'result', 'log': [...]}"""
    p = progress or (lambda f, m: None)
    desc = describe(files) if files else "(입력 파일 없음)"
    p(0.05, "🧑‍💻 코드 쓰는 중…" if not base_code else "✏️ 코드 고치는 중…")
    if base_code:
        user = f"[입력 파일]\n{desc}\n\n[현재 코드]\n```python\n{base_code}```\n\n[고칠 내용]\n{task}\n\n고친 코드 전체를 출력하세요."
    else:
        user = f"[입력 파일]\n{desc}\n\n[할 일]\n{task}"
    code = _ask(chat_fn, user, stream_callback)
    log = ["코드 고치기" if base_code else "처음 쓰기"]
    best = None                                                # (점수, 코드, 결과)
    for i in range(auto_fix + 1):
        p(0.6 + 0.12 * i, "▶️ 실행 중… (안전 울타리 안에서)")
        r = execute(code, files)
        r["warnings"] = sanity(r["outputs"]) if r["ok"] else []
        made = r["ok"] and bool(r["outputs"] or r["stdout"].strip())
        score = (3 if not r["warnings"] else 2) if made else 1 if r["ok"] else 0
        same = bool(best and best[0] == 2 and r["warnings"] == best[2]["warnings"])   # 다시 해도 같으면 정말 0·빈칸인 자료
        if best is None or score >= best[0]:
            best = (score, code, r)
        if score == 3 or same or i == auto_fix or r["blocked"] and i >= 1:
            break
        why = r["error"] or ("실행은 됐지만 결과가 이상합니다(원본도 정말 그렇다면 그대로 두세요):\n- " + "\n- ".join(r["warnings"])
                             if r["warnings"] else
                             "실행은 됐지만 결과 파일도 출력도 없습니다. 결과를 '결과' 폴더에 저장하고 요약을 print 하세요.")
        p(0.65 + 0.12 * i, f"🩹 오류 고치는 중… ({i + 1}/{auto_fix})")
        try:
            code = _ask(chat_fn, f"[입력 파일]\n{desc}\n\n[할 일]\n{task}\n\n[현재 코드]\n```python\n{code}```\n\n"
                                 f"[실행 결과 오류]\n{why[-2500:]}\n\n오류를 None 검사·try 로 덮지 말고, 왜 그 값이 나왔는지(열 이름·위치·자료형) 원인을 찾아 고친 코드 전체를 출력하세요.", stream_callback)
        except Exception:
            if best[0] < 2:
                raise
            break                                              # 이미 쓸 만한 결과가 있으면 그것을 돌려줌
        log.append(f"자동 수정 {i + 1}: {why.splitlines()[-1][:120] if why.strip() else ''}")
    _, code, r = best
    p(1.0, "✅ 완료" if r["ok"] else "⚠️ 오류가 남았습니다")
    return {"code": code, "result": r, "log": log}
