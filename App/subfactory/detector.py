"""字幕判定引擎。

输入：目录里的文件名、NAS 端 ffprobe 的探测结果、规则。
输出：四态结论 + 命中原因（可审计）。

结论状态：
- has_subtitle   已有字幕，跳过
- needs_subtitle 没有字幕证据，需要转写
- unreadable     无法处理（探测失败 / 无音轨 / 无权限）
硬字幕（烧录在画面里）无法自动识别，统一在 needs_subtitle 上打标记，
由人工覆盖（强制跳过 / 强制转写）兜底。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from .rules import Rules

STATE_HAS = "has_subtitle"
STATE_NEEDS = "needs_subtitle"
STATE_UNREADABLE = "unreadable"

OVERRIDE_FORCE_TRANSCRIBE = "force_transcribe"
OVERRIDE_FORCE_SKIP = "force_skip"


@dataclass
class Decision:
    state: str
    reasons: list = field(default_factory=list)
    sidecars: list = field(default_factory=list)
    embedded: list = field(default_factory=list)
    hard_sub_unknown: bool = False

    def to_dict(self):
        return {
            "state": self.state,
            "reasons": list(self.reasons),
            "sidecars": list(self.sidecars),
            "embedded": list(self.embedded),
            "hard_sub_unknown": self.hard_sub_unknown,
        }


def split_stem_ext(filename):
    stem, ext = os.path.splitext(filename)
    return stem, ext.lower()


def is_video(filename, rules: Rules):
    _, ext = split_stem_ext(filename)
    return ext in rules.video_exts


def name_marks(filename, rules: Rules):
    """文件名标记命中列表。"""
    stem, _ = split_stem_ext(filename)
    hits = []
    for pattern in rules.mark_patterns():
        for match in pattern.finditer(stem):
            hits.append(f"文件名标记:{match.group(0).strip()}")
    return hits


def _sidecar_pattern(stem, rules: Rules):
    tag_part, ext_part = rules.sidecar_regex()
    return re.compile(r"^" + re.escape(stem) + tag_part + ext_part + r"$", re.IGNORECASE)


def find_sidecars(stem, sibling_names, rules: Rules):
    """同目录同名外挂字幕（含语言/类型后缀）。"""
    pattern = _sidecar_pattern(stem, rules)
    hits = []
    for name in sibling_names:
        if pattern.match(name):
            hits.append(name)
    # .sub + .idx 成对才算一个字幕，去掉孤立的 .idx
    exts = {split_stem_ext(n)[1] for n in hits}
    if ".idx" in exts and ".sub" not in exts:
        hits = [n for n in hits if split_stem_ext(n)[1] != ".idx"]
    return sorted(hits)


def find_sidecars_in_subdirs(stem, subdir_files, rules: Rules):
    """字幕子目录（Subs/字幕/Subtitles）里的同名字幕。"""
    hits = []
    for dirname, names in subdir_files.items():
        if dirname.lower() not in rules.subtitle_dirs:
            continue
        for name in find_sidecars(stem, names, rules):
            hits.append(os.path.join(dirname, name))
    return sorted(hits)


def classify_embedded(probe, rules: Rules):
    """把 ffprobe 的字幕流分成文本型 / 图形型。"""
    text_subs, bitmap_subs = [], []
    for stream in (probe or {}).get("subtitles", []) or []:
        codec = (stream.get("codec") or "").lower()
        item = {
            "index": stream.get("index"),
            "codec": codec,
            "language": stream.get("language") or "",
            "title": stream.get("title") or "",
        }
        if codec in rules.bitmap_codecs:
            item["kind"] = "bitmap"
            bitmap_subs.append(item)
        elif codec in rules.text_codecs:
            item["kind"] = "text"
            text_subs.append(item)
        else:
            item["kind"] = "unknown"
            text_subs.append(item)
    return text_subs, bitmap_subs


def decide(filename, sibling_names, probe, rules: Rules, override=None,
           subdir_files=None, size=None):
    """综合判定。

    probe 为 None 表示探测失败（无法读取 / 文件损坏）。
    """
    reasons = []
    sidecars = []
    embedded = []

    if override == OVERRIDE_FORCE_SKIP:
        return Decision(STATE_HAS, ["人工覆盖：强制跳过"])
    if override == OVERRIDE_FORCE_TRANSCRIBE:
        return Decision(STATE_NEEDS, ["人工覆盖：强制转写"])

    if size is not None and rules.min_size_bytes and size < rules.min_size_bytes:
        return Decision(STATE_HAS, [f"体积小于阈值 {rules.get('min_size_mb')}MB，跳过"])

    if rules.get("use_name_marks", True):
        marks = name_marks(filename, rules)
        if marks:
            reasons.extend(marks)

    stem, _ = split_stem_ext(filename)
    if rules.get("use_sidecars", True):
        sidecars = find_sidecars(stem, sibling_names or [], rules)
    if subdir_files and rules.get("use_subdir_sidecars", True):
        sidecars += find_sidecars_in_subdirs(stem, subdir_files, rules)
    for name in sidecars:
        reasons.append(f"外挂字幕:{name}")

    if probe is None:
        if reasons:
            return Decision(STATE_HAS, reasons, sidecars=sidecars)
        return Decision(STATE_UNREADABLE, ["探测失败（无权限或文件损坏）"])

    if not probe.get("has_video"):
        return Decision(STATE_UNREADABLE, ["容器内没有视频流"])

    audio = probe.get("audio") or []
    if not audio:
        return Decision(STATE_UNREADABLE, ["没有音轨，无法转写"])

    text_subs, bitmap_subs = classify_embedded(probe, rules)
    if rules.get("use_embedded_text", True):
        embedded += text_subs
        for item in text_subs:
            reasons.append(f"内嵌文本字幕:{item['codec']}{'/' + item['language'] if item['language'] else ''}")
    if bitmap_subs and rules.get("bitmap_counts_as_subtitle", True):
        embedded += bitmap_subs
        for item in bitmap_subs:
            reasons.append(f"内嵌图形字幕:{item['codec']}{'/' + item['language'] if item['language'] else ''}")

    if reasons:
        return Decision(STATE_HAS, reasons, sidecars=sidecars, embedded=embedded)

    return Decision(
        STATE_NEEDS,
        ["未发现文件名标记、外挂字幕或内嵌字幕流"],
        hard_sub_unknown=True,
    )
