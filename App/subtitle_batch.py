"""带时间戳的 FunASR 批处理入口（重依赖隔离在这里）。

与 main.py 的区别：
- main.transcribe_file() 只返回纯文本、硬切 30s、丢时间戳；
- 这里用 VAD 分段 + 逐段识别，段时间取 VAD 边界，模型自带时间戳时再细化，
  输出 jsonl（每行 {idx, start, end, text}），可断点续跑。

用法：
    python subtitle_batch.py --input a.flac --output a.jsonl
    python subtitle_batch.py --serve            # 常驻模式，stdin/stdout 走 JSON 行
    python subtitle_batch.py --selfcheck        # 只报告环境与模型情况

复用 FunASR-Transcriber 的 App/models 与 config.json，不重复下载模型。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

VAD_MODEL_ALIAS = "fsmn-vad"
VAD_MODEL_ID = "iic/speech_fsmn_vad_zh-cn-16k-common-pytorch"
TIMESTAMP_MODEL_ID = "iic/speech_timestamp_xlsr-pytorch"

_TAG_RE = re.compile(r"<\|[^>]*\|>")


def _ensure_ffmpeg():
    app_ffmpeg = os.path.join(APP_DIR, "ffmpeg.exe")
    if os.path.exists(app_ffmpeg):
        parts = os.environ.get("PATH", "").split(os.pathsep)
        if APP_DIR not in parts:
            os.environ["PATH"] = APP_DIR + os.pathsep + os.environ.get("PATH", "")


def clean_text(text):
    """去掉 SenseVoice 之类的 <|zh|><|NEUTRAL|> 标签。"""
    return _TAG_RE.sub("", text or "").strip()


def emit(line):
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def progress(done, total, text=""):
    emit("@@PROGRESS " + json.dumps({"done": done, "total": total, "text": text},
                                    ensure_ascii=False))


def log(message):
    sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {message}\n")
    sys.stderr.flush()


# ---------- 音频 ----------

def load_audio_16k(path):
    """返回 16k 单声道 float32 的 numpy 数组。"""
    import numpy as np
    import soundfile as sf

    try:
        audio, sr = sf.read(path, dtype="float32", always_2d=True)
        audio = audio.mean(axis=1)
        if sr == 16000:
            return audio
        log(f"采样率 {sr} != 16000，用 ffmpeg 重采样")
    except Exception as exc:  # noqa: BLE001 - 交给 ffmpeg 兜底
        log(f"soundfile 读取失败（{exc}），改用 ffmpeg")

    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False).name
    try:
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", path,
                        "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", tmp],
                       check=True, capture_output=True, timeout=1800)
        audio, _sr = sf.read(tmp, dtype="float32", always_2d=True)
        return audio.mean(axis=1)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# ---------- 模型 ----------

class AsrContext:
    def __init__(self, model_name="", device="", language="auto", use_itn=True,
                 vad_max=30000, batch_size=1, use_punc=True, timestamp_model=""):
        self.model_name = model_name
        self.device = device
        self.language = language
        self.use_itn = use_itn
        self.vad_max = vad_max
        self.batch_size = batch_size
        self.use_punc = use_punc
        self.timestamp_model = timestamp_model
        self.asr = None
        self.vad = None
        self.ts_model = None
        self.vad_ok = False

    # --- 环境 ---

    def _prepare_env(self):
        from utils import (get_default_model_dir, get_temp_cache_dir, load_config,
                           model_safe_name, model_subdirs)

        config = load_config(force_reload=True)
        model_dir = config.get("model_dir") or get_default_model_dir()
        self.config = config
        self.model_name = self.model_name or config.get("model_name", "iic/SenseVoiceSmall")
        self.device = self.device or config.get("device", "cuda:0")
        self.language = self.language or config.get("language", "auto")

        safe_name = model_safe_name(self.model_name)
        local_path = None
        for sub in model_subdirs(model_dir):
            candidate = os.path.join(sub, safe_name)
            if os.path.isdir(candidate):
                local_path = candidate
                break

        # 与 main.py 一致：模型目录含中文时复制到临时目录，避免部分库踩坑
        if any(ord(c) > 127 for c in model_dir) and local_path:
            temp_cache = get_temp_cache_dir()
            temp_model_dir = os.path.join(temp_cache, safe_name)
            has_weights = os.path.isdir(temp_model_dir) and any(
                f.endswith((".pt", ".bin", ".safetensors", ".onnx"))
                for f in os.listdir(temp_model_dir)
                if os.path.isfile(os.path.join(temp_model_dir, f)))
            if not has_weights:
                log("模型目录含中文，复制到临时目录")
                if os.path.exists(temp_model_dir):
                    shutil.rmtree(temp_model_dir)
                os.makedirs(os.path.dirname(temp_model_dir), exist_ok=True)
                shutil.copytree(local_path, temp_model_dir)
            os.environ["MODELSCOPE_CACHE"] = temp_cache
        else:
            os.environ["MODELSCOPE_CACHE"] = model_dir
        return model_dir

    def _resolve_device(self):
        import torch

        device = self.device
        if device.startswith("cuda") and not torch.cuda.is_available():
            log("CUDA 不可用，回退 CPU")
            device = "cpu"
        return device

    def load(self):
        from funasr import AutoModel

        self._prepare_env()
        device = self._resolve_device()
        self.device = device
        is_audio_llm = "Fun-ASR" in self.model_name or "FunAudioLLM" in self.model_name

        kwargs = {"model": self.model_name, "device": device, "trust_remote_code": False,
                  "disable_update": True}
        if not is_audio_llm and self.use_punc:
            # 不挂 vad_model：分段由我们自己控制；punc 负责补标点，方便后续按标点切句
            kwargs["punc_model"] = "ct-punc-c"
        log(f"加载 ASR 模型 {self.model_name} @ {device}")
        self.asr = AutoModel(**kwargs)

        try:
            log("加载 VAD 模型")
            self.vad = AutoModel(model=VAD_MODEL_ALIAS, device=device, disable_update=True)
            self.vad_ok = True
        except Exception as exc:  # noqa: BLE001 - VAD 挂了就退化成定长切分
            log(f"VAD 加载失败，改用 30s 定长切分: {exc}")
            self.vad = None
            self.vad_ok = False

        if self.timestamp_model:
            try:
                log(f"加载时间戳模型 {self.timestamp_model}")
                self.ts_model = AutoModel(model=self.timestamp_model, device=device,
                                          disable_update=True)
            except Exception as exc:  # noqa: BLE001
                log(f"时间戳模型加载失败，忽略: {exc}")
                self.ts_model = None
        return self

    # --- 分段 ---

    def _vad_segments(self, audio_path, total_seconds):
        try:
            res = self.vad.generate(input=audio_path, max_single_segment_time=self.vad_max)
            value = res[0].get("value") if res else None
        except Exception as exc:  # noqa: BLE001
            log(f"VAD 推理失败，改用定长切分: {exc}")
            value = None
        if not value:
            return None
        segments = []
        for item in value:
            try:
                start, end = float(item[0]) / 1000.0, float(item[1]) / 1000.0
            except (TypeError, ValueError, IndexError):
                continue
            if end - start < 0.2:
                continue
            segments.append((max(0.0, start), min(total_seconds, end)))
        return segments or None

    @staticmethod
    def _fixed_segments(total_seconds, window=30.0, overlap=1.0):
        segments = []
        start = 0.0
        step = window - overlap
        while start < total_seconds:
            end = min(start + window, total_seconds)
            if end - start >= 0.5:
                segments.append((start, end))
            if end >= total_seconds:
                break
            start += step
        return segments

    # --- 识别 ---

    def _recognize(self, chunk_path):
        res = self.asr.generate(input=chunk_path, language=self.language,
                                use_itn=self.use_itn, batch_size=self.batch_size)
        if not res:
            return "", None
        item = res[0] if isinstance(res, list) else res
        if not isinstance(item, dict):
            return "", None
        return clean_text(item.get("text", "")), item.get("timestamp")

    def _xlsr_timestamps(self, chunk_path, text):
        if not self.ts_model or not text:
            return None
        for data_type in (("sound", "text"), None):
            try:
                kwargs = {"input": (chunk_path, text)}
                if data_type:
                    kwargs["data_type"] = data_type
                res = self.ts_model.generate(**kwargs)
                stamps = res[0].get("timestamp") if res else None
                if stamps:
                    return stamps
            except Exception:  # noqa: BLE001 - 换一种调用方式再试
                continue
        return None

    def transcribe(self, audio_path, out_path, resume=True, on_progress=None):
        """识别一个音频，写 jsonl，返回条数。"""
        import soundfile as sf

        audio = load_audio_16k(audio_path)
        total_seconds = len(audio) / 16000.0
        if total_seconds < 0.2:
            raise RuntimeError("音频太短")

        norm_tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False).name
        chunk_tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False).name
        try:
            # VAD 与分段识别都吃这个归一化后的 16k 单声道文件
            sf.write(norm_tmp, audio, 16000, subtype="PCM_16")
            segments = self._vad_segments(norm_tmp, total_seconds)
            if segments is None:
                segments = self._fixed_segments(total_seconds)

            meta = {"total": len(segments), "vad": bool(self.vad_ok),
                    "duration": round(total_seconds, 3), "model": self.model_name}

            done_idx = set()
            if resume and os.path.exists(out_path):
                try:
                    with open(out_path, "r", encoding="utf-8") as f:
                        first = f.readline()
                        old_meta = json.loads(first) if first.strip() else {}
                        if old_meta.get("meta") == meta:
                            for line in f:
                                line = line.strip()
                                if line:
                                    done_idx.add(json.loads(line).get("idx"))
                        else:
                            resume = False
                except (json.JSONDecodeError, OSError):
                    resume = False
            if not resume or not os.path.exists(out_path):
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"meta": meta}, ensure_ascii=False) + "\n")

            total = len(segments)
            written = len(done_idx)
            with open(out_path, "a", encoding="utf-8") as out:
                for idx, (start, end) in enumerate(segments):
                    if idx in done_idx:
                        continue
                    if on_progress:
                        on_progress(written, total, "")
                    chunk = audio[int(start * 16000):int(end * 16000)]
                    text = ""
                    stamps = None
                    try:
                        sf.write(chunk_tmp, chunk, 16000, subtype="PCM_16")
                        text, stamps = self._recognize(chunk_tmp)
                        if not stamps and self.ts_model:
                            stamps = self._xlsr_timestamps(chunk_tmp, text)
                    except Exception as exc:  # noqa: BLE001 - 单段失败不影响整条
                        log(f"第 {idx} 段识别失败: {exc}")

                    seg_start, seg_end = start, end
                    if stamps:
                        try:
                            first_ts, last_ts = stamps[0], stamps[-1]
                            seg_start = start + float(first_ts[0]) / 1000.0
                            seg_end = start + float(last_ts[-1]) / 1000.0
                            if seg_end - seg_start < 0.2:
                                seg_start, seg_end = start, end
                        except (TypeError, ValueError, IndexError):
                            seg_start, seg_end = start, end

                    if text:
                        out.write(json.dumps({"idx": idx, "start": round(seg_start, 3),
                                              "end": round(seg_end, 3), "text": text},
                                             ensure_ascii=False) + "\n")
                        out.flush()
                        written += 1
                    if on_progress:
                        on_progress(idx + 1, total, text[:40])
        finally:
            for tmp in (norm_tmp, chunk_tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

        if on_progress:
            on_progress(total, total, "完成")
        return written


# ---------- 模式 ----------

def read_jsonl(path):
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
            if "meta" in data:
                continue
            items.append(data)
    return items


def serve(ctx, idle_timeout=1800):
    """常驻模式：stdin 收 JSON 任务，stdout 回 JSON 结果（库输出改走 stderr）。

    空闲超过 idle_timeout 秒会释放模型，把显存让给 LLM。
    """
    import queue
    import threading

    proto = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr

    def send(payload):
        proto.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proto.flush()

    inbox = queue.Queue()

    def reader():
        for line in sys.stdin:
            inbox.put(line)
        inbox.put(None)

    threading.Thread(target=reader, daemon=True).start()

    send({"type": "ready", "model": ctx.model_name, "device": ctx.device})
    log("进入常驻模式，等待任务")
    last_active = time.time()
    while True:
        try:
            line = inbox.get(timeout=30)
        except queue.Empty:
            if ctx.asr is not None and time.time() - last_active > idle_timeout:
                log("空闲超时，释放模型")
                ctx.asr = None
                ctx.vad = None
                ctx.ts_model = None
                ctx.vad_ok = False
            continue
        if line is None:
            break
        line = line.strip()
        if not line:
            continue
        try:
            job = json.loads(line)
        except json.JSONDecodeError:
            send({"type": "done", "ok": False, "error": "任务不是合法 JSON"})
            continue
        if job.get("cmd") == "quit":
            break
        job_id = job.get("id")
        started = time.time()
        try:
            if ctx.asr is None:
                ctx.load()
            count = ctx.transcribe(
                job["input"], job["output"], resume=job.get("resume", True),
                on_progress=lambda done, total, text: send(
                    {"type": "progress", "id": job_id, "done": done, "total": total,
                     "text": text}))
            send({"type": "done", "id": job_id, "ok": True, "segments": count,
                  "seconds": round(time.time() - started, 1)})
        except Exception as exc:  # noqa: BLE001
            log(f"任务 {job_id} 失败: {exc!r}")
            send({"type": "done", "id": job_id, "ok": False, "error": str(exc)})
        last_active = time.time()
    log("常驻模式退出")


def selfcheck():
    report = {"python": sys.version.split()[0], "app_dir": APP_DIR}
    try:
        import torch

        report["torch"] = torch.__version__
        report["cuda"] = bool(torch.cuda.is_available())
        report["gpu"] = torch.cuda.get_device_name(0) if torch.cuda.is_available() else ""
    except Exception as exc:  # noqa: BLE001
        report["torch"] = f"不可用: {exc}"
    try:
        import funasr

        report["funasr"] = getattr(funasr, "__version__", "已安装")
    except Exception as exc:  # noqa: BLE001
        report["funasr"] = f"不可用: {exc}"
    try:
        from model_manager import ModelManager

        manager = ModelManager()
        report["model_dir"] = manager.get_model_dir()
        report["models"] = [m["id"] for m in manager.get_downloaded_models()]
    except Exception as exc:  # noqa: BLE001
        report["models"] = f"无法读取: {exc}"
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def main(argv=None):
    _ensure_ffmpeg()
    parser = argparse.ArgumentParser(description="带时间戳的 FunASR 批处理")
    parser.add_argument("--input", help="音频/视频路径")
    parser.add_argument("--output", help="输出 jsonl 路径")
    parser.add_argument("--model", default="", help="ASR 模型 id，默认取 config.json")
    parser.add_argument("--device", default="", help="cuda:0 / cpu，默认取 config.json")
    parser.add_argument("--lang", default="", help="auto / zh / en / ja ...")
    parser.add_argument("--vad-max", type=int, default=30000, help="VAD 单段最长毫秒")
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--no-itn", action="store_true", help="关闭逆文本规范化")
    parser.add_argument("--no-punc", action="store_true", help="不挂标点模型")
    parser.add_argument("--timestamp-model", default="", help=f"可选，如 {TIMESTAMP_MODEL_ID}")
    parser.add_argument("--no-resume", action="store_true", help="忽略已有 jsonl，从头跑")
    parser.add_argument("--idle-timeout", type=int, default=1800,
                        help="常驻模式空闲多少秒后释放模型（默认 1800）")
    parser.add_argument("--serve", action="store_true", help="常驻模式（stdin/stdout JSON 行）")
    parser.add_argument("--selfcheck", action="store_true", help="只报告环境与模型")
    args = parser.parse_args(argv)

    if args.selfcheck:
        return selfcheck()

    ctx = AsrContext(model_name=args.model, device=args.device, language=args.lang,
                     use_itn=not args.no_itn, vad_max=args.vad_max,
                     batch_size=args.batch_size, use_punc=not args.no_punc,
                     timestamp_model=args.timestamp_model)

    if args.serve:
        serve(ctx, idle_timeout=args.idle_timeout)
        return 0

    if not args.input or not args.output:
        parser.error("需要 --input 与 --output（或用 --serve / --selfcheck）")

    ctx.load()
    count = ctx.transcribe(args.input, args.output, resume=not args.no_resume,
                           on_progress=lambda done, total, text: progress(done, total, text))
    log(f"完成，写入 {count} 段 -> {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
