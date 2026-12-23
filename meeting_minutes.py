"""회의 녹음 → 받아쓰기(음성 인식) → 회의록 초안.
- 음성 인식: faster-whisper + whisper-large-v3-turbo (PC 안에서만 처리, 외부 전송 없음)
- 같은 녹음은 받아쓰기 결과를 디스크에 보관해 두 번째부터는 바로 씀
- 발언자 구분은 하지 않음 (회의록에는 '누가'보다 '무엇을 정했나'를 중심으로 정리)"""
import hashlib
import json
import os
import re
import tempfile

BASE = os.path.dirname(os.path.abspath(__file__))
MODEL_DIR = os.environ.get("LAI_STT_MODEL") or os.path.join(BASE, "stt_models", "large-v3-turbo")
HF_REPO = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
CACHE_DIR = os.path.join(os.environ.get("LAI_CACHE_DIR") or os.path.join(BASE, "outputs", ".cache"), "stt")
AUDIO_TYPES = ["mp3", "m4a", "wav", "ogg", "webm", "mp4", "aac", "flac", "wma", "3gp", "amr"]
CHUNK = 9000            # 회의록 정리 때 한 번에 AI에 넘기는 받아쓰기 글자 수

_MODEL = None


def available() -> bool:
    try:
        import faster_whisper  # noqa: F401
    except Exception:
        return False
    return True


def model_ready() -> bool:
    return os.path.isfile(os.path.join(MODEL_DIR, "model.bin"))


def download_model():
    """음성 인식 모델(약 1.6GB)을 처음 한 번 내려받음."""
    from huggingface_hub import snapshot_download
    snapshot_download(HF_REPO, local_dir=MODEL_DIR,
                      allow_patterns=["config.json", "preprocessor_config.json", "model.bin", "tokenizer.json", "vocabulary.*"])


def _model():
    global _MODEL
    if _MODEL is None:
        from faster_whisper import WhisperModel
        if not model_ready():
            download_model()
        _MODEL = WhisperModel(MODEL_DIR, device="cpu", compute_type="int8",
                              cpu_threads=max(2, (os.cpu_count() or 4) - 2))
    return _MODEL


def fmt_ts(sec: float) -> str:
    sec = int(sec)
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def transcribe(data: bytes, filename: str = "audio", hint: str = "", progress=None) -> dict:
    """반환: {'segments': [(시작초, 끝초, 글)], 'duration': 초, 'language': 'ko'}.
    hint: 고유명사·전문용어 (인식 정확도 향상용, 200자 이내)."""
    key = hashlib.sha1(data).hexdigest() + "_" + hashlib.sha1(hint.encode("utf-8")).hexdigest()[:8]
    cpath = os.path.join(CACHE_DIR, key + ".json")
    try:
        with open(cpath, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):                              # 없거나, 저장하다 꺼져서 깨진 기록 → 다시 받아씀
        pass
    ext = os.path.splitext(filename)[1] or ".audio"
    fd, tmp = tempfile.mkstemp(suffix=ext)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        segs, info = _model().transcribe(
            tmp, language="ko", beam_size=5, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 700},
            initial_prompt=(("회의 녹음입니다. 용어: " + hint.strip()[:200]) if hint.strip() else "회의 녹음입니다."),
            condition_on_previous_text=False)
        out = []
        for s in segs:
            t = s.text.strip()
            if t and not (out and out[-1][2] == t):            # 같은 문장 반복(음성 인식 흔한 오류) 제거
                out.append((round(s.start, 1), round(s.end, 1), t))
            if progress and info.duration:
                progress(min(s.end / info.duration, 1.0), f"받아쓰는 중… {fmt_ts(s.end)} / {fmt_ts(info.duration)}")
        res = {"segments": out, "duration": round(info.duration or 0, 1), "language": info.language}
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cpath + ".tmp", "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False)
    os.replace(cpath + ".tmp", cpath)
    return res


def transcript_text(res: dict, stamps: bool = True) -> str:
    if stamps:
        return "\n".join(f"[{fmt_ts(a)}] {t}" for a, _, t in res["segments"])
    return " ".join(t for _, _, t in res["segments"])


SYS_NOTE = """너는 공공기관 회의록 작성 담당자다. [받아쓰기]는 회의 녹음을 음성 인식으로 옮긴 글이라 오타·끊김이 있고 발언자 구분이 없다.
이 부분에서 실제로 오간 내용만 뽑아 아래 형식의 메모로 정리한다. 받아쓰기에 없는 내용은 절대 지어내지 않는다.
수치·날짜·기관명·사업명은 받아쓰기 표기를 살리되, 명백한 음성 인식 오타는 문맥에 맞게 바로잡는다.
### 논의
- (안건·주제별 핵심 논의, 개조식)
### 결정
- (확정·합의된 사항. 없으면 '없음')
### 조치
- 할 일 | 담당(언급된 경우, 없으면 미정) | 기한(언급된 경우, 없으면 미정)"""

SYS_MIN = """너는 공공기관 회의록 작성 담당자다. [회의 메모]를 합쳐 정식 회의록 본문을 마크다운으로 쓴다.
- 받아쓰기·메모에 없는 내용은 지어내지 않는다. 중복은 합치고, 안건별로 묶는다.
- 문체: 개조식, '~함', '~하기로 함', '~ 예정' 같은 공문 종결. 띄어쓰기는 표준 맞춤법대로(예: 5월 말, 같은 장소).
- [용어 표기]가 있으면 받아쓰기에서 소리로 적힌 말(예: 스패트, 케이에스알)을 그 표기로 바로잡는다.
- 담당자는 받아쓰기에 나온 직함까지 적는다(예: 김민수 책임).
- 반드시 아래 세 절만 이 순서로 쓴다 (제목·개요는 쓰지 않음):
## 주요 논의 내용
### 1. (안건명)
- (논의 내용)
## 결정 사항
- (결정·합의 사항. 없으면 '- 별도 결정 사항 없음')
## 조치 사항
| 번호 | 조치 내용 | 담당 | 기한 |
|---|---|---|---|
| 1 | ... | (언급 없으면 미정) | (언급 없으면 미정) |"""


def _chunks(res: dict):
    buf, n = [], 0
    for a, _, t in res["segments"]:
        line = f"[{fmt_ts(a)}] {t}"
        if n + len(line) > CHUNK and buf:
            yield "\n".join(buf)
            buf, n = [], 0
        buf.append(line)
        n += len(line) + 1
    if buf:
        yield "\n".join(buf)


def make_minutes(res: dict, meta: dict, chat_fn, progress=None, stream_callback=None) -> str:
    """받아쓰기 → 회의록 마크다운 (제목·개요 표 + 논의·결정·조치)."""
    parts = list(_chunks(res))
    if not parts:
        raise ValueError("녹음에서 말소리를 찾지 못했습니다.")
    agenda = (meta.get("agenda") or "").strip()
    ag = f"\n[미리 알려 준 안건]\n{agenda}\n" if agenda else ""
    hint = (meta.get("hint") or "").strip()[:300]
    ag += f"\n[용어 표기]\n{hint}\n" if hint else ""
    notes = []
    if len(parts) == 1:
        notes = [parts[0]]
        label = "[받아쓰기]"
    else:
        label = "[회의 메모]"
        for i, p in enumerate(parts, 1):
            if progress:
                progress(i / (len(parts) + 1), f"회의 내용 정리 중… {i}/{len(parts)} 구간")
            notes.append(chat_fn([{"role": "system", "content": SYS_NOTE},
                                  {"role": "user", "content": f"{ag}[받아쓰기 {i}/{len(parts)}]\n{p}"}],
                                 {"temperature": 0.2}))
        for _ in range(3):                                     # 아주 긴 회의: 메모를 다시 묶어 AI 문맥 한도(8k 토큰) 안으로
            if sum(len(n) for n in notes) <= CHUNK or len(notes) < 2:
                break
            groups, size = [[]], 0
            for n in notes:
                if groups[-1] and size + len(n) > CHUNK:
                    groups.append([])
                    size = 0
                groups[-1].append(n)
                size += len(n)
            if progress:
                progress(len(parts) / (len(parts) + 1), "긴 회의라 메모를 한 번 더 줄이는 중…")
            notes = [chat_fn([{"role": "system", "content": SYS_NOTE},
                              {"role": "user", "content": f"{ag}[앞서 정리한 메모 — 결정·조치는 빠짐없이 남기고 중복만 합쳐 "
                                                          f"{CHUNK // max(2, len(groups) + 1)}자 이내로]\n" + "\n\n".join(g)}],
                             {"temperature": 0.2}) for g in groups]
        tot = sum(len(n) for n in notes)
        if tot > CHUNK:                                        # 그래도 길면 같은 비율로 잘라 오류로 멈추지 않게
            notes = [n[: int(len(n) * CHUNK / tot)] for n in notes]
    if progress:
        progress(len(parts) / (len(parts) + 1), "회의록 쓰는 중…")
    body = chat_fn([{"role": "system", "content": SYS_MIN},
                    {"role": "user", "content": f"{ag}{label}\n" + "\n\n".join(notes)}],
                   {"temperature": 0.2}, stream_callback=stream_callback)
    body = re.sub(r"^\s*#\s+.*\n", "", body.strip())                 # 모델이 붙인 제목은 버림
    title = (meta.get("title") or "회의").strip()
    rows = [("일시", meta.get("when") or "미기재"), ("장소", meta.get("where") or "미기재"),
            ("참석자", meta.get("who") or "미기재"),
            ("녹음 길이", fmt_ts(res.get("duration", 0)))]
    rows = [(a, re.sub(r"\s*\n\s*", " ", str(b)).replace("|", "｜")) for a, b in rows]    # 표가 깨지지 않게
    head = f"# {title} 회의록\n\n## 회의 개요\n| 구분 | 내용 |\n|---|---|\n" + "\n".join(f"| {a} | {b} |" for a, b in rows)
    foot = ("\n\n---\n※ 이 회의록은 녹음을 PC 안에서 자동으로 받아써 정리한 초안입니다. "
            "발언자 구분이 없으므로 담당·기한과 고유명사는 확인 후 확정하세요.")
    return head + "\n\n" + body + foot
