"""ASR 常驻子进程的客户端。

subtitle_batch.py --serve 启动后只加载一次模型，批量处理时省掉每个文件重新加载的开销；
空闲超时后它会自己释放显存，把显存让给 LLM。
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading

from .pipeline import Cancelled, read_jsonl


class AsrWorker:
    def __init__(self, model="", device="", lang="auto", use_itn=True, vad_max=30000,
                 python=None, logger=None, idle_timeout=1800, script=None):
        self.model = model
        self.device = device
        self.lang = lang
        self.use_itn = use_itn
        self.vad_max = vad_max
        self.python = python or sys.executable
        self.log = logger or (lambda message: None)
        self.idle_timeout = idle_timeout
        self.script = script
        self._proc = None
        self._inbox = queue.Queue()
        self._reader = None
        self._stderr_reader = None
        self._job_id = 0
        self._lock = threading.Lock()

    @property
    def alive(self):
        return self._proc is not None and self._proc.poll() is None

    def _script(self):
        if self.script:
            return self.script
        app = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return os.path.join(app, "subtitle_batch.py")

    def start(self, timeout=600):
        with self._lock:
            if self.alive:
                return
            cmd = [self.python, "-u", self._script(), "--serve",
                   "--lang", self.lang or "auto",
                   "--vad-max", str(self.vad_max),
                   "--idle-timeout", str(self.idle_timeout)]
            if self.model:
                cmd += ["--model", self.model]
            if self.device:
                cmd += ["--device", self.device]
            if not self.use_itn:
                cmd.append("--no-itn")

            env = dict(os.environ)
            env.setdefault("PYTHONIOENCODING", "utf-8")
            self._proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", env=env)
            self._inbox = queue.Queue()
            self._reader = threading.Thread(target=self._pump_stdout, daemon=True)
            self._reader.start()
            self._stderr_reader = threading.Thread(target=self._pump_stderr, daemon=True)
            self._stderr_reader.start()

            message = self._inbox.get(timeout=timeout)
            if message is None or message.get("type") != "ready":
                self.stop()
                raise RuntimeError(f"ASR 子进程启动失败: {message}")

    def _pump_stdout(self):
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                self._inbox.put(json.loads(line))
            except json.JSONDecodeError:
                self.log(f"[ASR] {line}")
        self._inbox.put(None)

    def _pump_stderr(self):
        for line in self._proc.stderr:
            line = line.rstrip()
            if line:
                self.log(f"[ASR] {line}")

    def stop(self, force=False):
        with self._lock:
            proc = self._proc
            self._proc = None
        if not proc:
            return
        try:
            if proc.poll() is None:
                if force:
                    proc.kill()
                    proc.wait(timeout=10)
                    return
                proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                proc.stdin.flush()
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except (OSError, ValueError):
            try:
                proc.kill()
            except OSError:
                pass

    def run(self, audio_path, jsonl_path, options=None, progress=None, cancel=None):
        """与 pipeline 的 asr_runner 签名一致，返回 jsonl 里的片段列表。"""
        self.start()
        self._job_id += 1
        job = {"id": self._job_id, "input": audio_path, "output": jsonl_path,
               "resume": bool(getattr(options, "resume", True))}
        try:
            self._proc.stdin.write(json.dumps(job, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self.stop()
            raise RuntimeError(f"ASR 子进程不可用: {exc}") from None

        while True:
            try:
                message = self._inbox.get(timeout=1.0)
            except queue.Empty:
                if cancel is not None and cancel():
                    self.stop(force=True)
                    raise Cancelled()
                if not self.alive:
                    raise RuntimeError("ASR 子进程意外退出")
                continue
            if message is None:
                self.stop()
                raise RuntimeError("ASR 子进程已退出")
            if message.get("type") == "progress":
                if progress:
                    total = message.get("total") or 0
                    done = message.get("done") or 0
                    progress(done / total if total else 0.0, message.get("text", ""))
            elif message.get("type") == "done":
                if not message.get("ok"):
                    raise RuntimeError(f"ASR 失败: {message.get('error')}")
                break
        return read_jsonl(jsonl_path)
