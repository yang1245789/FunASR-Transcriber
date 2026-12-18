"""SRT 生成与时间轴整理（纯逻辑，无第三方依赖）。

职责：
- 时间戳格式化 / 解析
- 长句按标点切分并按字数比例分配时间
- 碎片合并、重复剔除、重叠修正
- 双语排版（每条：原文一行 + 中文一行）
- 原子写文件（临时文件 + os.replace，避免写一半被播放器读到）
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass

# 句末标点（优先断句位置）
SENTENCE_END = "。！？!?…；;"
# 句内标点（次优断句位置）
CLAUSE_END = "，、,.:："
_ALL_PUNCT = SENTENCE_END + CLAUSE_END

# 字幕行尾去掉这些标点更干净
_STRIP_TAIL = "，、,.:：;； "


@dataclass
class Segment:
    start: float
    end: float
    text: str
    translation: str = ""

    @property
    def duration(self):
        return max(0.0, self.end - self.start)

    def to_dict(self):
        return {
            "start": round(float(self.start), 3),
            "end": round(float(self.end), 3),
            "text": self.text,
            "translation": self.translation,
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            start=float(data.get("start", 0.0)),
            end=float(data.get("end", 0.0)),
            text=str(data.get("text", "")),
            translation=str(data.get("translation", "") or ""),
        )


# ---------- 时间戳 ----------

def format_timestamp(seconds):
    if seconds is None or seconds < 0:
        seconds = 0.0
    ms = int(round(float(seconds) * 1000))
    hours, ms = divmod(ms, 3600000)
    minutes, ms = divmod(ms, 60000)
    secs, ms = divmod(ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


_TS_RE = re.compile(r"(\d+):(\d{1,2}):(\d{1,2})[,.](\d{1,3})")


def parse_timestamp(text):
    match = _TS_RE.search(text or "")
    if not match:
        return None
    hours, minutes, secs, frac = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + int(secs) + int(frac.ljust(3, "0")) / 1000.0


# ---------- 文本处理 ----------

def is_cjk(ch):
    return ord(ch) >= 0x2E80


def join_text(left, right):
    """拼接两段文本：中日文直接接，拉丁文中间补空格。"""
    left = (left or "").strip()
    right = (right or "").strip()
    if not left:
        return right
    if not right:
        return left
    if is_cjk(left[-1]) or is_cjk(right[0]):
        return left + right
    return left + " " + right


def strip_tail_punct(text):
    text = (text or "").rstrip()
    while text and text[-1] in _STRIP_TAIL:
        text = text[:-1]
    return text


def split_clauses(text):
    """按标点切成小句，标点跟随前一句。"""
    clauses = []
    buf = []
    for ch in text:
        buf.append(ch)
        if ch in _ALL_PUNCT:
            clauses.append("".join(buf))
            buf = []
    if buf:
        clauses.append("".join(buf))
    return [c for c in clauses if c.strip()]


def _hard_split(text, max_chars):
    """整段没有标点时的兜底切分：拉丁文按单词，CJK 按字。"""
    words = text.split(" ")
    if len(words) > 1:
        chunks = []
        cur = ""
        for word in words:
            if cur and len(cur) + 1 + len(word) > max_chars:
                chunks.append(cur)
                cur = word
            else:
                cur = word if not cur else cur + " " + word
        if cur:
            chunks.append(cur)
        return chunks
    return [text[i:i + max_chars] for i in range(0, len(text), max_chars)]


def split_text(text, max_chars=42):
    """把长文本切成若干行，每行尽量不超过 max_chars。"""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    chunks = []
    cur = ""
    for clause in split_clauses(text):
        if cur and len(cur) + len(clause) > max_chars:
            chunks.append(cur)
            cur = clause
        else:
            cur += clause
    if cur:
        chunks.append(cur)

    out = []
    for chunk in chunks:
        if len(chunk) <= int(max_chars * 1.4):
            out.append(chunk)
        else:
            out.extend(_hard_split(chunk, max_chars))
    return out


def split_segment(seg, max_chars=42):
    """长句拆分，时间按字数比例分配。"""
    parts = split_text(seg.text, max_chars)
    if len(parts) <= 1:
        return [seg]

    weights = [max(1, len(p)) for p in parts]
    total = float(sum(weights))
    duration = seg.duration
    out = []
    acc = 0
    for part, weight in zip(parts, weights):
        start = seg.start + duration * acc / total
        acc += weight
        end = seg.start + duration * acc / total
        out.append(Segment(start, end, part, seg.translation))
    return out


def split_all(segments, max_chars=42):
    out = []
    for seg in segments:
        out.extend(split_segment(seg, max_chars))
    return out


def merge_short(segments, min_duration=0.8, max_gap=0.5, max_chars=42):
    """把过短的碎片并入相邻段，避免一闪而过。"""
    out = []
    for seg in segments:
        if out:
            prev = out[-1]
            gap = seg.start - prev.end
            short = prev.duration < min_duration or seg.duration < min_duration
            if short and gap <= max_gap and len(prev.text) + len(seg.text) <= max_chars:
                prev.text = join_text(prev.text, seg.text)
                prev.translation = join_text(prev.translation, seg.translation)
                prev.end = max(prev.end, seg.end)
                continue
        out.append(Segment(seg.start, seg.end, seg.text, seg.translation))
    return out


def _norm(text):
    return re.sub(r"\s+", "", (text or "")).lower()


def dedupe(segments, max_gap=1.0):
    """剔除 VAD 重叠导致的重复片段（与上一条文本相同且时间相邻）。"""
    out = []
    for seg in segments:
        text = (seg.text or "").strip()
        if not text:
            continue
        if out:
            prev = out[-1]
            if _norm(prev.text) == _norm(text) and seg.start - prev.end <= max_gap:
                prev.end = max(prev.end, seg.end)
                continue
        out.append(Segment(seg.start, seg.end, text, seg.translation))
    return out


def sanitize(segments, total_duration=None, min_duration=0.05):
    """排序、裁掉负数、修正重叠、保证 end > start。"""
    cleaned = []
    for seg in sorted(segments, key=lambda s: (s.start, s.end)):
        text = (seg.text or "").strip()
        if not text:
            continue
        start = max(0.0, float(seg.start))
        end = float(seg.end)
        if total_duration is not None:
            end = min(end, float(total_duration))
            start = min(start, max(0.0, float(total_duration) - min_duration))
        if end - start < min_duration:
            end = start + min_duration
        if cleaned and start < cleaned[-1].end:
            start = cleaned[-1].end
            if end - start < min_duration:
                end = start + min_duration
        cleaned.append(Segment(start, end, text, seg.translation))
    return cleaned


def apply_translations(segments, translations):
    """按索引把译文写回片段；数量对不上时多余/缺失都不报错。"""
    for i, seg in enumerate(segments):
        if i < len(translations):
            seg.translation = (translations[i] or "").strip()
    return segments


# ---------- 渲染 / 解析 / 写盘 ----------

def render_srt(segments, bilingual=True):
    blocks = []
    index = 0
    for seg in segments:
        text = strip_tail_punct(seg.text)
        if not text:
            continue
        lines = [text]
        if bilingual:
            trans = strip_tail_punct(seg.translation)
            if trans and trans != text:
                lines.append(trans)
        index += 1
        blocks.append(
            f"{index}\n{format_timestamp(seg.start)} --> {format_timestamp(seg.end)}\n"
            + "\n".join(lines)
        )
    if not blocks:
        return ""
    return "\n\n".join(blocks) + "\n"


def parse_srt(content):
    """解析 SRT（用于测试与已有字幕读取）。"""
    segments = []
    for block in re.split(r"\n\s*\n", (content or "").replace("\r\n", "\n").strip()):
        lines = [ln for ln in block.split("\n") if ln.strip() != ""]
        if len(lines) < 2:
            continue
        arrow_line = next((ln for ln in lines if "-->" in ln), None)
        if arrow_line is None:
            continue
        left, _, right = arrow_line.partition("-->")
        start = parse_timestamp(left)
        end = parse_timestamp(right)
        if start is None or end is None:
            continue
        body = [ln for ln in lines if ln is not arrow_line and not ln.strip().isdigit()]
        text = body[0] if body else ""
        trans = " ".join(body[1:]) if len(body) > 1 else ""
        segments.append(Segment(start, end, text, trans))
    return segments


def write_text_atomic(path, content):
    """原子写：先写同目录临时文件，再 os.replace。"""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".srt_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def write_srt(path, segments, bilingual=True):
    return write_text_atomic(path, render_srt(segments, bilingual=bilingual))
