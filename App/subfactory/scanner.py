"""目录扫描：全部走 NAS HTTP 接口，逐目录 ls + 判定。

不挂 SMB：列目录、探测、读文件属性都通过 audiosrv 完成，
避免大批量 SMB 读写把局域网拖死。
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field

from . import detector as D
from .nas_client import NasClient, NasError
from .rules import Rules


@dataclass
class ScanItem:
    path: str
    dir: str
    name: str
    size: int
    mtime: int
    decision: D.Decision
    duration: float = 0.0
    probe_error: str = ""

    @property
    def state(self):
        return self.decision.state


@dataclass
class ScanResult:
    items: list = field(default_factory=list)
    dirs: int = 0
    errors: list = field(default_factory=list)

    def counts(self):
        out = {}
        for item in self.items:
            out[item.state] = out.get(item.state, 0) + 1
        return out


def subtitle_subdir_files(client, rules, directory, subdirs):
    """只对字幕子目录再 ls 一次，拿里面的文件名。"""
    out = {}
    for name in subdirs:
        if name.lower() not in rules.subtitle_dirs:
            continue
        try:
            data = client.ls(posixpath.join(directory, name))
        except NasError:
            continue
        out[name] = [e["name"] for e in data.get("entries", []) if not e.get("is_dir")]
    return out


def sibling_context(client, rules, path):
    """单个文件的判定上下文：同目录文件名 + 字幕子目录文件名。"""
    directory = posixpath.dirname(path) or "/"
    data = client.ls(directory)
    entries = data.get("entries", []) or []
    files = [e for e in entries if not e.get("is_dir")]
    subdirs = [e["name"] for e in entries if e.get("is_dir")]
    return ([e["name"] for e in files],
            subtitle_subdir_files(client, rules, directory, subdirs))


class Scanner:
    def __init__(self, client: NasClient, rules: Rules, store=None):
        self.client = client
        self.rules = rules
        self.store = store

    def _override(self, path):
        if not self.store:
            return ""
        record = self.store.get_file(path)
        return (record or {}).get("override") or ""

    def _decide(self, directory, entry, sibling_names, subdir_files, do_probe):
        name = entry["name"]
        path = posixpath.join(directory, name)
        size = int(entry.get("size") or 0)
        override = self._override(path)

        # 先不探测：文件名标记 / 外挂字幕命中就直接定性，省一次 ffprobe
        pre = D.decide(name, sibling_names, None, self.rules, override=override,
                       subdir_files=subdir_files, size=size)
        if pre.state == D.STATE_HAS:
            return path, pre, 0.0, ""

        if not do_probe:
            pre.reasons = ["未探测（扫描时关闭了 ffprobe）"]
            return path, pre, 0.0, ""

        try:
            probe = self.client.probe(path)
        except NasError as exc:
            decision = D.decide(name, sibling_names, None, self.rules, override=override,
                                subdir_files=subdir_files, size=size)
            if decision.state != D.STATE_HAS:
                decision.state = D.STATE_UNREADABLE
                decision.reasons = [f"探测失败: {exc}"]
            return path, decision, 0.0, str(exc)

        decision = D.decide(name, sibling_names, probe, self.rules, override=override,
                            subdir_files=subdir_files, size=size)
        duration = float(probe.get("duration") or 0.0)
        return path, decision, duration, ""

    def scan(self, root, recursive=True, do_probe=True, max_depth=20,
             follow_symlinks=False, prune=False, on_item=None, on_progress=None,
             cancel=None):
        """扫描 root 下的视频并判定。

        on_item(ScanItem)   每判定完一个文件回调一次
        on_progress(dirs_done, dirs_pending, videos_found)
        cancel()            返回 True 时中止
        """
        result = ScanResult()
        root = root.rstrip("/") or "/"
        queue = [(root, 0)]

        while queue:
            if cancel is not None and cancel():
                break
            directory, depth = queue.pop(0)
            try:
                data = self.client.ls(directory)
            except NasError as exc:
                result.errors.append((directory, str(exc)))
                continue

            result.dirs += 1
            entries = data.get("entries", []) or []
            files = [e for e in entries if not e.get("is_dir")]
            subdirs = [e for e in entries if e.get("is_dir")]
            sibling_names = [e["name"] for e in files]
            subdir_files = subtitle_subdir_files(self.client, self.rules, directory,
                                                 [e["name"] for e in subdirs])

            for entry in files:
                if cancel is not None and cancel():
                    break
                if not D.is_video(entry["name"], self.rules):
                    continue
                path, decision, duration, probe_error = self._decide(
                    directory, entry, sibling_names, subdir_files, do_probe)
                item = ScanItem(
                    path=path,
                    dir=directory,
                    name=entry["name"],
                    size=int(entry.get("size") or 0),
                    mtime=int(entry.get("mtime") or 0),
                    decision=decision,
                    duration=duration,
                    probe_error=probe_error,
                )
                if self.store:
                    self.store.touch_file(path, directory, entry["name"], item.size, item.mtime)
                    self.store.save_decision(path, decision, duration=duration,
                                             probe_error=probe_error)
                result.items.append(item)
                if on_item:
                    on_item(item)

            if recursive and depth < max_depth:
                for entry in subdirs:
                    name = entry["name"]
                    if name.lower() in self.rules.skip_dirs:
                        continue
                    if entry.get("is_symlink") and not follow_symlinks:
                        continue
                    queue.append((posixpath.join(directory, name), depth + 1))

            if on_progress:
                on_progress(result.dirs, len(queue), len(result.items))

        if prune and self.store and not (cancel is not None and cancel()):
            self.store.forget_missing({item.path for item in result.items})
        return result
