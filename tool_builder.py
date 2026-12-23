"""업무 도구 만들기 (바이브코딩) — 말로 설명하면 AI가 HTML 한 파일짜리 업무 도구를 만들고, 대화로 고친다.

안전 원칙
- 만든 코드는 PC에서 직접 실행하지 않는다. 화면에서는 격리된(sandbox) 칸 안에서만 돌고,
  자동 점검은 Edge 를 헤드리스로 띄워 외부 접속을 막은(CSP) 사본으로만 돌린다.
- 외부 라이브러리·인터넷 접속을 쓰지 않는 순수 HTML/CSS/JavaScript 만 만든다(폐쇄망에서도 동작).

문맥 한도(8k 토큰) 때문에 코드가 짧으면 통째로 다시 쓰고, 길면 '찾아 바꾸기' 조각만 받아 고친다.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time

FULL_LIMIT = 9000          # 이 길이(자) 이하면 고칠 때 파일 전체를 다시 받음
MAX_LEN = 18000            # 이보다 길면 이 PC의 AI 문맥 한도로는 고치기 어려움
EDGE = next((p for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                         r"C:\Program Files\Microsoft\Edge\Application\msedge.exe") if os.path.exists(p)), None)

RULES = """[만드는 규칙]
1. 결과는 HTML 파일 하나. CSS는 <style>, 코드는 <script> 안에 모두 넣는다. 외부 라이브러리·CDN·웹폰트·이미지 주소·fetch 등 인터넷 접속은 절대 쓰지 않는다(폐쇄망에서 씀).
2. 화면 글자는 모두 한국어. 공공기관 업무용답게 깔끔하고 차분한 디자인(흰 바탕, 진한 남색 포인트, 'Malgun Gothic' 글꼴, 넉넉한 여백, 둥근 모서리).
3. 순수 JavaScript(ES2020)만 쓴다. 차트가 필요하면 <canvas> 나 SVG 로 직접 그린다.
4. 입력값이 비었거나 잘못되면 alert 대신 화면에 안내 문구를 보여 준다. 숫자는 천 단위 쉼표로 보여 준다.
5. 표 형태 결과가 있으면 'CSV로 저장' 버튼(Blob + a.download, 한글 깨짐 방지 BOM \\uFEFF 포함)을 넣는다.
6. 사용자가 입력한 목록·기록을 계속 써야 하는 도구는 localStorage 에 저장하되, try/catch 로 감싸 저장이 막혀도 동작하게 한다.
7. 코드는 간결하게(전체 300줄 이내). 주석은 짧게 한국어로.
8. 설명 없이 ```html 코드 블록 하나만 출력한다."""

SYS_MAKE = "당신은 공공기관 직원을 위해 작은 업무 도구를 만드는 웹 개발자입니다.\n" + RULES

SYS_FULL = ("당신은 업무 도구(HTML 한 파일)를 고치는 웹 개발자입니다. 요청한 부분만 고치고 나머지 기능·디자인은 그대로 둡니다.\n"
            + RULES.replace("8. 설명 없이 ```html 코드 블록 하나만 출력한다.", "8. 설명 없이 고친 파일 전체를 ```html 코드 블록 하나로 출력한다."))

SYS_PATCH = """당신은 업무 도구(HTML 한 파일)를 고치는 웹 개발자입니다. 파일이 길어서 바꿀 부분만 '찾아 바꾸기' 조각으로 답합니다.
[답 형식] 조각마다 아래 형식을 그대로 쓰고, 다른 설명은 쓰지 않습니다.
<<<<<<< 찾기
(원본에 있는 그대로의 줄들 — 공백·들여쓰기까지 똑같이, 바꿀 곳을 찾을 수 있을 만큼만 3~10줄)
=======
(바꾼 뒤의 줄들)
>>>>>>> 끝
- 새 기능을 넣을 때는 넣을 자리 바로 앞뒤 줄을 '찾기'에 쓰고, '바꾼 뒤'에 그 줄과 새 코드를 함께 씁니다.
- 외부 라이브러리·인터넷 접속은 쓰지 않습니다. 화면 글자는 한국어입니다."""


# ------------------------------------------------------------------ AI 답에서 코드 꺼내기
def extract_html(text: str) -> str:
    """AI 답에서 HTML 파일 부분만 꺼냄. 없으면 빈 문자열."""
    t = text or ""
    m = re.search(r"```(?:html|HTML)?\s*\n(.*?)```", t, re.S)
    if m and "<" in m.group(1):
        t = m.group(1)
    elif "```" in t:                                          # 닫는 ``` 없이 끊긴 경우
        t = t.split("```", 1)[1]
        t = re.sub(r"^(?:html|HTML)?\s*\n", "", t)
    s = re.search(r"<!doctype html|<html", t, re.I)
    if not s:
        return ""
    t = t[s.start():]
    e = t.lower().rfind("</html>")
    t = t[: e + 7] if e >= 0 else t
    return t.strip() + "\n"


def title_of(html: str) -> str:
    m = re.search(r"<title>(.*?)</title>", html or "", re.I | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip()[:60] if m else "업무 도구"


# ------------------------------------------------------------------ 찾아 바꾸기 조각 적용
_BLOCK = re.compile(r"<{5,}\s*찾기\s*\n(.*?)\n={5,}\s*\n(.*?)\n?>{5,}\s*끝", re.S)


def _find_loose(src: str, old: str):
    """공백·들여쓰기 차이를 무시하고 old 줄 묶음의 위치(시작, 끝)를 찾음."""
    lines = src.split("\n")
    want = [l.strip() for l in old.strip("\n").split("\n")]
    want = [w for w in want if w]
    if not want:
        return None
    pos, starts, hits = 0, [], []
    for l in lines:
        starts.append(pos)
        pos += len(l) + 1
    for i in range(len(lines)):
        j, k = i, 0
        while j < len(lines) and k < len(want):
            if not lines[j].strip():
                j += 1
                continue
            if lines[j].strip() != want[k]:
                break
            j, k = j + 1, k + 1
        if k == len(want):
            hits.append((starts[i], starts[j - 1] + len(lines[j - 1])))
    # 빈 줄에서 시작하면 같은 자리가 두 번 잡히므로 끝 위치로 묶고, 정말 여러 곳이면 엉뚱한 곳을 고치지 않게 실패로 봄
    ends = {e: s for s, e in hits}
    return (next(iter(ends.values())), next(iter(ends))) if len(ends) == 1 else None


def apply_patches(src: str, reply: str):
    """조각을 차례로 적용. (새 코드, 적용 수, 실패한 '찾기' 목록)"""
    blocks = _BLOCK.findall(reply or "")
    out, ok, bad = src, 0, []
    for old, new in blocks:
        if old and old in out and out.count(old) == 1:
            out = out.replace(old, new, 1)
            ok += 1
            continue
        hit = _find_loose(out, old)
        if hit:
            out = out[: hit[0]] + new + out[hit[1]:]
            ok += 1
        else:
            bad.append(old.strip()[:200])
    return out, ok, bad


# ------------------------------------------------------------------ 자동 점검 (Edge 헤드리스)
CSP = ("<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; script-src 'unsafe-inline'; "
       "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; form-action 'none'\">")

PROBE = (r"""<script>(function(){var E=[];window.__laiE=E;var bs=[];
function add(m){if(E.length<20&&E.indexOf(m)<0)E.push(m)}
window.addEventListener('error',function(e){add('실행 오류: '+(e.message||'알 수 없음')+(e.lineno?' (줄 '+e.lineno+')':''))});
window.addEventListener('unhandledrejection',function(e){add('실행 오류: '+((e.reason&&e.reason.message)||e.reason))});
window.alert=function(){};window.confirm=function(){return true};window.prompt=function(){return '1'};
document.addEventListener('submit',function(e){e.preventDefault()},true);
document.addEventListener('click',function(e){var a=e.target.closest&&e.target.closest('a[href]');if(a&&!/^#|^blob:|^data:/.test(a.getAttribute('href')))e.preventDefault()},true);
window.addEventListener('load',function(){setTimeout(function(){
 try{document.querySelectorAll('input,textarea,select').forEach(function(i){try{
  var t=(i.type||'').toLowerCase();if(['button','submit','reset','file','hidden','checkbox','radio','color','range'].indexOf(t)>=0)return;
  if(i.tagName==='SELECT'){if(i.options.length>1)i.selectedIndex=1}
  else if(!i.value){i.value=t==='date'?'2026-12-14':t==='month'?'2026-12':t==='time'?'09:00':t==='number'?'3':t==='email'?'a@b.kr':'시험'}
  i.dispatchEvent(new Event('input',{bubbles:true}));i.dispatchEvent(new Event('change',{bubbles:true}))}catch(x){}});
 bs=[].slice.call(document.querySelectorAll('button,input[type=button],input[type=submit],[onclick]')).slice(0,40);
 bs.forEach(function(b){try{if(!/삭제|초기화|지우기|모두 지우|reset|clear|delete/i.test(b.textContent+b.value))b.click()}catch(x){add('버튼 오류: '+x.message)}});
 }catch(x){add(String(x))}
 setTimeout(function(){var p=document.createElement('pre');p.id='__lai_report';
  console.log('__LAI__'+JSON.stringify({errors:E,buttons:bs.length,text:((document.body&&document.body.innerText)||'').trim().length}));
  },800)},300)});})();</script>""").replace("\n", "")   # 한 줄로: 오류 줄 번호가 원본과 같게


def _inject_head(html: str, snippet: str) -> str:
    m = re.search(r"<head[^>]*>", html, re.I)
    if m:
        return html[: m.end()] + snippet + html[m.end():]
    m = re.search(r"<html[^>]*>", html, re.I)
    if m:
        return html[: m.end()] + "<head>" + snippet + "</head>" + html[m.end():]
    return snippet + html


def static_issues(html: str):
    """코드만 보고 찾는 문제 (실행 없이)."""
    iss = []
    low = html.lower()
    if "</html>" not in low:
        iss.append("파일 끝(</html>)이 없습니다 — 코드가 중간에 끊겼을 수 있습니다.")
    if re.search(r"<(?:script|link|img|iframe)[^>]+(?:src|href)\s*=\s*[\"']?(?:https?:)?//", html, re.I):
        iss.append("외부 인터넷 파일(CDN·이미지 주소)을 불러옵니다 — 폐쇄망에서는 동작하지 않습니다.")
    if re.search(r"\bfetch\s*\(|XMLHttpRequest|WebSocket", html):
        iss.append("인터넷 접속 코드(fetch 등)가 있습니다.")
    if low.count("<script") != low.count("</script>"):
        iss.append("<script> 여닫기 수가 맞지 않습니다.")
    return iss


def _kill_edge(tag, proc):
    """이 점검이 띄운 Edge(명령줄에 임시 폴더 이름이 든 것)만 정리. 사용자의 Edge 는 건드리지 않음."""
    nw = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        if proc and proc.poll() is None:
            proc.kill()
        ps = (f"Get-CimInstance Win32_Process -Filter \"name='msedge.exe'\" | "
              f"Where-Object {{ $_.CommandLine -like '*{tag}*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}")
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=20, creationflags=nw)
    except Exception:
        pass


def run_check(html: str, timeout: int = 25):
    """Edge 헤드리스로 열어 입력칸을 채우고 버튼을 눌러 보며 오류를 모음.
    {'errors': [...], 'warnings': [...], 'buttons': n, 'ran': bool}"""
    res = {"errors": [], "warnings": static_issues(html), "buttons": 0, "ran": False}
    if not EDGE:
        res["warnings"].append("Edge 를 찾지 못해 실행 점검은 건너뛰었습니다.")
        return res
    tmp, proc = tempfile.mkdtemp(prefix="lai_tool_"), None
    try:
        page = os.path.join(tmp, "tool.html")
        with open(page, "w", encoding="utf-8") as f:
            f.write(_inject_head(html, '<meta charset="utf-8">' + CSP + PROBE))
        prof = os.path.join(tmp, "profile")
        # Edge 는 화면 내용(--dump-dom)을 이 환경에서 돌려주지 않아, 콘솔 기록(chrome_debug.log)으로 결과를 받음
        proc = subprocess.Popen([EDGE, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                          f"--user-data-dir={prof}", "--disable-extensions", "--enable-logging", "--v=0",
                          "--virtual-time-budget=6000", "--dump-dom", "file:///" + page.replace("\\", "/")],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        logf, rep, logtxt, t0 = os.path.join(prof, "chrome_debug.log"), None, "", time.time()
        while time.time() - t0 < timeout:
            time.sleep(0.5)
            try:
                with open(logf, encoding="utf-8", errors="replace") as f:
                    logtxt = f.read()
            except OSError:
                continue
            m = re.search(r'"__LAI__(\{.*\})", source:', logtxt)
            if m:
                rep = json.loads(m.group(1))
                break
        if rep is None:
            syn = re.findall(r'CONSOLE[^"]*"(Uncaught [^"]+)", source:[^(]*\((\d+)\)', logtxt)
            res["errors"] += [f"실행 오류: {a} (줄 {b})" for a, b in syn[:5]] or \
                ["화면을 끝까지 불러오지 못했습니다(문법 오류로 스크립트가 멈췄거나 무한 반복일 수 있음)."]
            return res
        res.update(ran=True, buttons=rep.get("buttons", 0))
        res["errors"] += rep.get("errors", [])
        if rep.get("text", 0) < 3:
            res["errors"].append("화면에 보이는 글자가 거의 없습니다.")
    except Exception as e:
        res["warnings"].append(f"실행 점검을 하지 못했습니다: {e}")
    finally:
        _kill_edge(os.path.basename(tmp), proc)
        time.sleep(0.3)
        shutil.rmtree(tmp, ignore_errors=True)
    return res


def check_text(res) -> str:
    return "\n".join(f"- {x}" for x in res["errors"] + [w for w in res["warnings"] if "Edge" not in w])


# ------------------------------------------------------------------ 만들기·고치기
def _ask(chat_fn, sys_prompt, user, stream_callback=None, num_predict=7000):
    return chat_fn([{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}],
                   {"temperature": 0.2, "num_predict": num_predict}, stream_callback=stream_callback)


def _revise_once(html, instruction, chat_fn, stream_callback=None):
    """한 번 고치기. (새 코드, 방법 설명)"""
    if len(html) <= FULL_LIMIT:
        out = extract_html(_ask(chat_fn, SYS_FULL, f"[현재 파일]\n```html\n{html}```\n\n[고칠 내용]\n{instruction}",
                                stream_callback))
        if "</html>" in out.lower():
            return out, "전체 다시 쓰기"
        if not out:
            raise ValueError("AI 답에서 코드를 찾지 못했습니다.")
        # 답이 중간에 끊김 → 끊긴 파일로 바꾸지 않고 바꿀 부분만 받는 방식으로 넘어감
    reply = _ask(chat_fn, SYS_PATCH, f"[현재 파일]\n```html\n{html}```\n\n[고칠 내용]\n{instruction}", stream_callback, 3000)
    new, ok, bad = apply_patches(html, reply)
    if not ok:
        raise ValueError("AI가 고칠 위치를 정확히 짚지 못했습니다. 고칠 내용을 더 구체적으로 적어 주세요.")
    note = f"부분 수정 {ok}곳" + (f" (위치를 못 찾은 {len(bad)}곳은 건너뜀)" if bad else "")
    return new, note


def make(request, chat_fn, progress=None, stream_callback=None, auto_fix=2):
    """새 도구 만들기 → 자동 점검 → 오류가 있으면 고쳐서 다시 점검.
    반환: {'html', 'check', 'log': [단계 설명]}"""
    p = progress or (lambda f, m: None)
    p(0.05, "🛠️ 도구 만드는 중…")
    html = extract_html(_ask(chat_fn, SYS_MAKE, f"[만들 도구]\n{request}", stream_callback))
    if not html:
        raise ValueError("AI 답에서 HTML 코드를 찾지 못했습니다. 다시 시도해 주세요.")
    return _check_and_fix(html, chat_fn, p, stream_callback, auto_fix, ["처음 만들기"])


def revise(html, instruction, chat_fn, progress=None, stream_callback=None, auto_fix=2):
    p = progress or (lambda f, m: None)
    if len(html) > MAX_LEN:
        raise ValueError(f"도구 코드가 너무 깁니다({len(html):,}자). 이 PC의 AI는 {MAX_LEN:,}자 이하만 안정적으로 고칠 수 있습니다.")
    p(0.05, "✏️ 고치는 중…")
    new, note = _revise_once(html, instruction, chat_fn, stream_callback)
    return _check_and_fix(new, chat_fn, p, stream_callback, auto_fix, [note])


def _check_and_fix(html, chat_fn, p, stream_callback, auto_fix, log):
    p(0.7, "🔎 자동 점검 중 (입력칸 채우고 버튼 눌러 보기)…")
    res = run_check(html)
    for i in range(auto_fix):
        if not res["errors"] and not [w for w in res["warnings"] if "Edge" not in w and "실행 점검" not in w]:
            break
        p(0.75 + 0.1 * i, f"🩹 점검에서 찾은 문제 고치는 중… ({i + 1}/{auto_fix})")
        try:
            fixed, note = _revise_once(html, "자동 점검에서 아래 문제가 나왔습니다. 원인을 고쳐 주세요. 기능은 그대로 둡니다.\n"
                                       + check_text(res), chat_fn, stream_callback)
        except ValueError:
            break
        r2 = run_check(fixed)
        log.append(f"자동 수정 {i + 1}: {note}")
        if len(r2["errors"]) <= len(res["errors"]) and len(r2["errors"] + r2["warnings"]) <= len(res["errors"] + res["warnings"]):
            html, res = fixed, r2
    p(1.0, "✅ 완료")
    return {"html": html, "check": res, "log": log}


# ------------------------------------------------------------------ 화면 미리보기용 감싸기
STORAGE_SHIM = r"""<script>(function(){try{localStorage.getItem('_')}catch(e){var m={};var s={getItem:function(k){return k in m?m[k]:null},
setItem:function(k,v){m[k]=String(v)},removeItem:function(k){delete m[k]},clear:function(){m={}},key:function(i){return Object.keys(m)[i]||null},
get length(){return Object.keys(m).length}};try{Object.defineProperty(window,'localStorage',{value:s,configurable:true});
Object.defineProperty(window,'sessionStorage',{value:s,configurable:true})}catch(x){}}})();</script>"""


def preview_html(html: str, height: int = 640) -> str:
    """앱 화면에 넣을 격리 미리보기. 도구는 앱과 다른 출처(opaque origin)에서 돌고 인터넷 접속이 막힘."""
    import html as _h
    inner = _inject_head(html, '<meta charset="utf-8">' + CSP + STORAGE_SHIM)
    return (f'<iframe sandbox="allow-scripts allow-forms allow-modals allow-downloads" '
            f'style="width:100%;height:{height - 8}px;border:1px solid #ddd;border-radius:8px;background:#fff" '
            f'srcdoc="{_h.escape(inner, quote=True)}"></iframe>')
