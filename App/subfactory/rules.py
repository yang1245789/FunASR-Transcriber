"""字幕判定规则：默认规则 + JSON 覆盖。

规则文件默认位置：App/subfactory_rules.json
GUI 的「规则」页可以编辑，也可以直接改 JSON。
"""

from __future__ import annotations

import json
import os
import re

DEFAULT_RULES = {
    # 视频扩展名（不含点号，大小写不敏感）
    "video_exts": [
        ".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".webm", ".m4v",
        ".3gp", ".ts", ".m2ts", ".mts", ".rmvb", ".rm", ".vob", ".mpg",
        ".mpeg", ".asf", ".f4v", ".ogv", ".divx",
    ],
    # 外挂字幕扩展名
    "subtitle_exts": [
        ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".smi", ".sbv",
    ],
    # 允许出现在文件名里的语言/类型标记，例如 movie.zh.srt、movie.ja.forced.srt
    "lang_tags": [
        "zh", "zh-cn", "zh-hans", "zh-hant", "chs", "cht", "sc", "tc", "cn",
        "ja", "jp", "jpn", "en", "eng", "ko", "kor", "bilingual",
        "中文", "简体", "繁体", "日文", "英文", "双语",
    ],
    "extra_tags": ["forced", "sdh", "cc", "hi"],
    # 常见的字幕子目录（大小写不敏感）
    "subtitle_dirs": ["subs", "subtitles", "subtitle", "sub", "字幕", "字幕文件"],
    # 文件名标记：命中即视为「已有字幕」。默认覆盖结尾的 -C / -c
    "name_mark_patterns": [
        r"(?i)[-_. ]c$",
        r"(?i)[-_. ](chs|cht|中字|简繁|双语|中英|中日)$",
        r"(?i)[\[(](中字|双语|简繁|中英|中日)[\])]",
    ],
    # 各类「已有字幕」证据的开关（关掉后该类证据不再参与判定）
    "use_name_marks": True,        # 文件名标记（如 -C）
    "use_sidecars": True,          # 同目录同名外挂字幕
    "use_subdir_sidecars": True,   # 字幕子目录里的同名字幕
    "use_embedded_text": True,     # 内嵌文本字幕流
    # 内嵌图形字幕（PGS / VobSub）是否算「已有字幕」
    "bitmap_counts_as_subtitle": True,
    # 内嵌字幕 codec 分类
    "text_subtitle_codecs": [
        "subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text",
        "subviewer", "microdvd", "stl", "sami", "jacosub", "mpl2",
    ],
    "bitmap_subtitle_codecs": [
        "hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub",
    ],
    # 扫描时跳过的目录名
    "skip_dirs": [
        ".git", ".svn", "@eaDir", "#recycle", "$RECYCLE.BIN", ".DS_Store",
        "@appdata", "@appcenter", "@apphome", "@appconf", "@appmeta",
        "__pycache__", "venv", "node_modules",
    ],
    # 小于该体积的视频不处理（MB），0 表示不限制
    "min_size_mb": 0,
}

_RULES_FILENAME = "subfactory_rules.json"


def default_rules_path():
    override = os.environ.get("SUBFACTORY_RULES")
    if override:
        return override
    app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(app_dir, _RULES_FILENAME)


class Rules:
    """规则容器：dict + 编译后的正则缓存。"""

    def __init__(self, data=None):
        merged = json.loads(json.dumps(DEFAULT_RULES))
        if data:
            for key, value in data.items():
                if key in merged and isinstance(merged[key], type(value)):
                    merged[key] = value
                elif key in merged and isinstance(merged[key], list) and isinstance(value, list):
                    merged[key] = value
        self.data = merged
        self._mark_cache = None
        self._ext_cache = None

    # ---------- 读写 ----------

    @classmethod
    def load(cls, path=None):
        path = path or default_rules_path()
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return cls(json.load(f))
            except (json.JSONDecodeError, OSError) as exc:
                print(f"[Rules] 读取规则失败，使用默认规则: {exc}")
        return cls()

    def save(self, path=None):
        path = path or default_rules_path()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2, ensure_ascii=False)

    # ---------- 便捷访问 ----------

    def __getitem__(self, key):
        return self.data[key]

    def get(self, key, default=None):
        return self.data.get(key, default)

    @property
    def video_exts(self):
        return {e.lower() for e in self.data["video_exts"]}

    @property
    def subtitle_exts(self):
        return {e.lower() for e in self.data["subtitle_exts"]}

    @property
    def subtitle_dirs(self):
        return {d.lower() for d in self.data["subtitle_dirs"]}

    @property
    def skip_dirs(self):
        return {d.lower() for d in self.data["skip_dirs"]}

    @property
    def text_codecs(self):
        return {c.lower() for c in self.data["text_subtitle_codecs"]}

    @property
    def bitmap_codecs(self):
        return {c.lower() for c in self.data["bitmap_subtitle_codecs"]}

    @property
    def min_size_bytes(self):
        return int(float(self.data.get("min_size_mb") or 0) * 1024 * 1024)

    def mark_patterns(self):
        if self._mark_cache is None:
            compiled = []
            for raw in self.data["name_mark_patterns"]:
                try:
                    compiled.append(re.compile(raw))
                except re.error as exc:
                    print(f"[Rules] 忽略无效正则 {raw!r}: {exc}")
            self._mark_cache = compiled
        return self._mark_cache

    def sidecar_regex(self):
        """同目录同名外挂字幕的匹配正则（按视频主名拼装）。"""
        if self._ext_cache is None:
            tags = [re.escape(t) for t in self.data["lang_tags"]]
            extra = [re.escape(t) for t in self.data["extra_tags"]]
            exts = [re.escape(e.lstrip(".")) for e in self.data["subtitle_exts"]]
            tag_part = r"(?:\.(?:" + "|".join(tags + extra) + r"))*"
            ext_part = r"(?:\.(?:" + "|".join(exts) + r"))"
            self._ext_cache = (tag_part, ext_part)
        return self._ext_cache
