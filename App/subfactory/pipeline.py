"""流水线：判定 → 拉音频 → ASR → 时间轴整理 → LLM 校对翻译 → 写回 NAS。

重依赖（FunASR）通过 asr_runner 注入：默认实现是子进程调用 App/subtitle_batch.py，
这样 GUI 线程不会被 torch 占住，也方便单测用假 runner 跑通全流程。
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

from . import detector as D
from . import llm as L
from . import srt as S
from .nas_client import NasClient, NasError, SubtitleExists
from .rules import Rules
from .scanner import sibling_context
from .store import (JOB_DONE, JOB_FAILED, JOB_RUNNING, JOB_SKIPPED, Store)

STAGE_PROBE = "probe"
STAGE_AUDIO = "audio"
STAGE_ASR = "asr"
STAGE_POST = "post"
STAGE_LLM = "llm"
STAGE_WRITE = "write"

STATUS_DONE = "done"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"


class Cancelled(Exception):
    """任务被取消。"""

# 各阶段在总进度里的区间
_SPAN = {
    STAGE_PROBE: (0.00, 0.03),
    STAGE_AUDIO: (0.03, 0.25),
    STAGE_ASR: (0.25, 0.75),
    STAGE_POST: (0.75, 0.78),
    STAGE_LLM: (0.78, 0.97),
    STAGE_WRITE: (0.97, 1.00),
}


@dataclass
class JobOptions:
    asr_model: str = ""            # 空 = 用 config.json 里的 model_name
    device: str = ""
    language: str = "auto"
    use_itn: bool = True
    vad_max_segment: int = 30000
    audio_codec: str = "flac"
    bilingual: bool = True
    llm_enabled: bool = True
    llm_backend: dict = field(default_factory=dict)
    llm_model: str = ""
    llm_batch: int = 20
    llm_retries: int = 2
    llm_skip_cjk: bool = False      # True = 整批中文时不送 LLM（省时间，但不做校对）
    llm_polish: bool = True         # False = 只翻译，不改原文
    llm_translate: bool = True      # False = 只校对，不产出译文
    max_chars: int = 42
    dedupe: bool = True             # 去掉 VAD 重叠导致的重复片段
    merge_short: bool = True        # 过短碎片并入相邻段
    split_long: bool = True         # 超长句按标点切分
    resume: bool = True             # ASR 断点续跑（复用已有 jsonl）
    overwrite: bool = False
    keep_cache: bool = False
    extra_asr_args: list = field(default_factory=list)


@dataclass
class JobResult:
    status: str
    path: str
    message: str = ""
    error: str = ""
    srt: str = ""
    segments: int = 0
    decision: D.Decision = None
    llm_failed: int = 0


def app_dir():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def default_work_dir():
    return os.path.join(os.environ.get("TEMP", app_dir()), "subfactory_work")


def cache_key(path, size, mtime):
    raw = f"{path}|{size}|{mtime}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


class Pipeline:
    def __init__(self, client: NasClient, rules: Rules, store: Store = None,
                 work_dir=None, asr_runner=None, translator=None, logger=None):
        self.client = client
        self.rules = rules
        self.store = store
        self.work_dir = work_dir or default_work_dir()
        self.asr_runner = asr_runner or default_asr_runner
        self.translator = translator or L.polish_and_translate
        self.log = logger or (lambda message: None)
        os.makedirs(self.work_dir, exist_ok=True)

    # ---------- 单文件 ----------

    def process(self, path, options: JobOptions, progress=None, cancel=None):
        """处理一个视频，返回 JobResult。progress(stage, fraction, message)。"""

        def report(stage, local_fraction=0.0, message=""):
            if not progress:
                return
            low, high = _SPAN.get(stage, (0.0, 1.0))
            fraction = low + (high - low) * max(0.0, min(1.0, local_fraction))
            progress(stage, fraction, message)

        def cancelled():
            return cancel is not None and cancel()

        try:
            return self._process(path, options, report, cancelled, cancel)
        except Cancelled:
            return JobResult(STATUS_CANCELLED, path, message="已取消")
        except NasError as exc:
            return JobResult(STATUS_FAILED, path, error=f"NAS 接口失败: {exc}")
        except Exception as exc:  # noqa: BLE001 - 单个文件失败不应中断整批
            self.log(f"[{path}] 未处理异常: {exc!r}")
            return JobResult(STATUS_FAILED, path, error=f"{type(exc).__name__}: {exc}")

    def _process(self, path, options, report, cancelled, cancel=None):
        directory = posixpath.dirname(path) or "/"
        name = posixpath.basename(path)

        # 1. 探测
        report(STAGE_PROBE, 0.0, "探测媒体信息")
        probe = self.client.probe(path)
        duration = float(probe.get("duration") or 0.0)
        if cancelled():
            return JobResult(STATUS_CANCELLED, path, message="已取消")

        # 2. 判定
        sibling_names, subdir_files = sibling_context(self.client, self.rules, path)
        override = ""
        size = mtime = 0
        if self.store:
            record = self.store.get_file(path) or {}
            override = record.get("override") or ""
            size = int(record.get("size") or 0)
            mtime = int(record.get("mtime") or 0)
        if not size:
            size = int(probe.get("size") or 0)

        decision = D.decide(name, sibling_names, probe, self.rules, override=override,
                            subdir_files=subdir_files, size=size or None)
        if self.store:
            self.store.save_decision(decision=decision, path=path, duration=duration)
        if decision.state == D.STATE_HAS:
            return JobResult(STATUS_SKIPPED, path, message="已有字幕：" + "；".join(decision.reasons),
                             decision=decision)
        if decision.state == D.STATE_UNREADABLE:
            return JobResult(STATUS_FAILED, path, error="；".join(decision.reasons),
                             decision=decision)

        audio_streams = probe.get("audio") or []
        audio_index = None
        for stream in audio_streams:
            if stream.get("default"):
                audio_index = stream.get("index")
                break
        if audio_index is None and audio_streams:
            audio_index = audio_streams[0].get("index")

        key = cache_key(path, size, mtime)
        audio_path = os.path.join(self.work_dir, key + "." + options.audio_codec)
        jsonl_path = os.path.join(self.work_dir, key + ".jsonl")

        try:
            # 3. 拉音频（NAS 端 ffmpeg 抽 16k 单声道）
            report(STAGE_AUDIO, 0.0, "NAS 端抽取音频")
            try:
                self.client.download_audio(
                    path, audio_path, codec=options.audio_codec,
                    audio_index=audio_index,
                    progress=lambda done, total: report(
                        STAGE_AUDIO, (done / total) if total else 0.0,
                        f"下载音频 {done / 1048576:.1f}MB"),
                    cancel=cancel)
            except NasError:
                if cancelled():
                    raise Cancelled() from None
                raise
            if cancelled():
                return JobResult(STATUS_CANCELLED, path, message="已取消")

            # 4. ASR（子进程）
            report(STAGE_ASR, 0.0, "语音识别")
            raw_segments = self.asr_runner(audio_path, jsonl_path, options,
                                           lambda f, m: report(STAGE_ASR, f, m), cancel)
            if cancelled():
                return JobResult(STATUS_CANCELLED, path, message="已取消")
            if not raw_segments:
                return JobResult(STATUS_FAILED, path, error="识别结果为空（可能是纯音乐或无声）",
                                 decision=decision)

            # 5. 时间轴整理
            report(STAGE_POST, 0.0, "整理时间轴")
            segments = [S.Segment.from_dict(item) for item in raw_segments]
            if options.dedupe:
                segments = S.dedupe(segments)
            segments = S.sanitize(segments, total_duration=duration or None)
            if options.merge_short:
                segments = S.merge_short(segments, max_chars=options.max_chars)
            if options.split_long:
                segments = S.split_all(segments, max_chars=options.max_chars)
            segments = S.sanitize(segments, total_duration=duration or None)
            if not segments:
                return JobResult(STATUS_FAILED, path, error="整理后没有有效字幕", decision=decision)

            # 6. LLM 校对 + 翻译
            llm_failed = 0
            llm_note = ""
            use_llm = (options.llm_enabled and options.llm_backend
                       and (options.llm_polish or options.llm_translate))
            if use_llm:
                report(STAGE_LLM, 0.0, "LLM 校对与翻译")
                try:
                    client = L.build_client(options.llm_backend, options.llm_model)
                    result = self.translator(
                        client, [seg.text for seg in segments], target="zh",
                        batch_size=options.llm_batch, retries=options.llm_retries,
                        progress=lambda done, total: report(
                            STAGE_LLM, done / total if total else 1.0, f"LLM {done}/{total}"),
                        cancel=cancel, skip_cjk=options.llm_skip_cjk,
                        polish=options.llm_polish, translate=options.llm_translate)
                    for index, seg in enumerate(segments):
                        if index >= len(result.items):
                            break
                        fixed, trans = result.items[index]
                        seg.text = fixed or seg.text
                        seg.translation = trans
                    llm_failed = len(result.failed)
                    if llm_failed:
                        llm_note = f"LLM 有 {llm_failed} 条失败，保留原文"
                        self.log(f"[{path}] {llm_note}")
                    elif result.skipped_batches:
                        llm_note = f"LLM 跳过 {result.skipped_batches} 批中文（未校对）"
                        self.log(f"[{path}] {llm_note}")
                except L.LlmError as exc:
                    llm_note = f"LLM 不可用，未校对: {exc}"
                    self.log(f"[{path}] {llm_note}")
                    for seg in segments:
                        seg.translation = (seg.text if (options.llm_translate
                                                        and L.is_cjk_text(seg.text)) else "")
            else:
                llm_note = ("LLM 校对与翻译都已关闭"
                            if options.llm_enabled and options.llm_backend else "未配置 LLM，未校对")
                self.log(f"[{path}] {llm_note}")
                for seg in segments:
                    seg.translation = (seg.text if (options.llm_translate
                                                    and L.is_cjk_text(seg.text)) else "")

            if cancelled():
                return JobResult(STATUS_CANCELLED, path, message="已取消")

            # 7. 写回 NAS
            report(STAGE_WRITE, 0.0, "写入字幕")
            content = S.render_srt(segments, bilingual=options.bilingual)
            if not content.strip():
                return JobResult(STATUS_FAILED, path, error="渲染结果为空", decision=decision)
            srt_name = os.path.splitext(name)[0] + ".srt"
            try:
                self.client.write_subtitle(path, srt_name, content, overwrite=options.overwrite)
            except SubtitleExists:
                return JobResult(STATUS_SKIPPED, path, message=f"已存在 {srt_name}（未开启覆盖）",
                                 decision=decision)

            if self.store:
                self.store.save_decision(path, decision, duration=duration, srt=srt_name)
            report(STAGE_WRITE, 1.0, "完成")
            message = f"{len(segments)} 条字幕"
            if llm_note:
                message += f"（{llm_note}）"
            return JobResult(STATUS_DONE, path, srt=srt_name, segments=len(segments),
                             message=message, decision=decision, llm_failed=llm_failed)
        finally:
            if not options.keep_cache:
                for tmp in (audio_path, audio_path + ".part"):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                if not cancelled():
                    try:
                        os.unlink(jsonl_path)
                    except OSError:
                        pass

    # ---------- 队列 ----------

    def process_job(self, job_id, options: JobOptions, progress=None, cancel=None):
        """跑 store 里的一条任务并回写状态。"""
        job = self.store.get_job(job_id)
        if not job:
            return JobResult(STATUS_FAILED, "", error=f"任务 {job_id} 不存在")
        self.store.update_job(job_id, status=JOB_RUNNING, stage=STAGE_PROBE, progress=0.0,
                              message="", error="")

        def on_progress(stage, fraction, message):
            self.store.update_job(job_id, stage=stage, progress=round(fraction, 4),
                                  message=message)
            if progress:
                progress(stage, fraction, message)

        result = self.process(job["path"], options, progress=on_progress, cancel=cancel)
        status = {STATUS_DONE: JOB_DONE, STATUS_SKIPPED: JOB_SKIPPED,
                  STATUS_FAILED: JOB_FAILED}.get(result.status, JOB_FAILED)
        self.store.update_job(
            job_id, status=status, stage="",
            progress=1.0 if status == JOB_DONE else 0.0,
            message=result.message, error=result.error, srt=result.srt,
            segments=result.segments)
        return result


# ---------- 默认 ASR runner（子进程） ----------

def read_jsonl(path):
    """读 ASR 产出的 jsonl，跳过 meta 行与坏行。"""
    items = []
    if not os.path.exists(path):
        return items
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and "text" in data and "meta" not in data:
                items.append(data)
    return items


def default_asr_runner(audio_path, jsonl_path, options: JobOptions, progress=None, cancel=None):
    """调用 App/subtitle_batch.py，解析 @@PROGRESS 行。"""
    script = os.path.join(app_dir(), "subtitle_batch.py")
    cmd = [sys.executable, "-u", script,
           "--input", audio_path,
           "--output", jsonl_path,
           "--lang", options.language or "auto",
           "--vad-max", str(options.vad_max_segment)]
    if options.resume:
        cmd.append("--resume")
    else:
        cmd.append("--no-resume")
    if options.asr_model:
        cmd += ["--model", options.asr_model]
    if options.device:
        cmd += ["--device", options.device]
    if not options.use_itn:
        cmd.append("--no-itn")
    cmd += list(options.extra_asr_args or [])

    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", env=env)
    tail = []

    def pump():
        for line in proc.stdout:
            line = line.rstrip("\n")
            if line.startswith("@@PROGRESS"):
                try:
                    data = json.loads(line[len("@@PROGRESS"):].strip())
                except json.JSONDecodeError:
                    continue
                if progress:
                    total = data.get("total") or 0
                    done = data.get("done") or 0
                    progress(done / total if total else 0.0, data.get("text", ""))
            else:
                tail.append(line)
                if len(tail) > 40:
                    tail.pop(0)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    try:
        while proc.poll() is None:
            if cancel is not None and cancel():
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise Cancelled()
            time.sleep(0.2)
        reader.join(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    if proc.returncode != 0:
        detail = "\n".join(tail[-10:])
        raise RuntimeError(f"ASR 子进程退出码 {proc.returncode}: {detail}")
    return read_jsonl(jsonl_path)
