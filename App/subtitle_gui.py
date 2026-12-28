"""字幕工厂 GUI —— 独立入口，复用 FunASR-Transcriber 的 venv / models / 配置。

功能：连 NAS → 扫描判定「有没有字幕」→ 没字幕的排队 → 拉音频 → FunASR 转写
→ LLM 校对 + 翻译 → 写回 NAS 同名 .srt（双语）。全程走 HTTP，不挂 SMB。
"""

from __future__ import annotations

import json
import os
import posixpath
import subprocess
import sys
import threading
import time

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

try:
    from PyQt6.QtCore import QObject, Qt, QThread, QTimer, pyqtSignal
    from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox,
                                 QDialog, QDialogButtonBox, QFormLayout, QGroupBox,
                                 QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget,
                                 QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar,
                                 QPushButton, QScrollArea, QSpinBox, QTableWidget, QTableWidgetItem,
                                 QTabWidget, QVBoxLayout, QWidget)
except ImportError as exc:  # noqa: BLE001
    sys.stderr.write(f"缺少 PyQt6，请先运行 启动器.bat 装好依赖: {exc}\n")
    raise SystemExit(1)

from subfactory import detector as D
from subfactory import llm as L
from subfactory.asr_worker import AsrWorker
from subfactory.nas_client import NasClient, NasError
from subfactory.pipeline import JobOptions, Pipeline
from subfactory.rules import DEFAULT_RULES, Rules
from subfactory.scanner import Scanner
from subfactory.store import (JOB_DONE, JOB_FAILED, JOB_QUEUED, JOB_RUNNING, JOB_SKIPPED,
                              Store)

SETTINGS_DEFAULTS = {
    "nas": {"url": "http://192.168.1.10:8610", "token": ""},
    "asr": {"model": "", "device": "", "lang": "auto", "vad_max": 30000, "use_itn": True},
    "llm": {"enabled": True, "base_url": "", "model": "", "batch": 20, "extra": [],
            "skip_cjk": False, "polish": True, "translate": True},
    "output": {"bilingual": True, "overwrite": False, "max_chars": 42, "codec": "flac",
               "keep_cache": False},
    "features": {"dedupe": True, "merge_short": True, "split_long": True, "resume": True},
    "scan": {"root": "/", "recursive": True, "prune": False},
}

STATE_LABELS = {
    D.STATE_HAS: "已有字幕",
    D.STATE_NEEDS: "需转写",
    D.STATE_UNREADABLE: "无法处理",
    "unknown": "未判定",
}

JOB_LABELS = {
    JOB_QUEUED: "排队中", JOB_RUNNING: "处理中", JOB_DONE: "完成",
    JOB_FAILED: "失败", JOB_SKIPPED: "跳过",
}


def fmt_duration(seconds):
    seconds = int(seconds or 0)
    if seconds <= 0:
        return "—"
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def wrap_scroll(widget):
    """把内容页放进滚动区，避免窗口不够高时底部控件被截断。"""
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setWidget(widget)
    return area


def fmt_size(num):
    num = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.1f}{unit}" if unit != "B" else f"{int(num)}B"
        num /= 1024
    return f"{num:.1f}TB"


# ---------- 线程 ----------

class LogBus(QObject):
    message = pyqtSignal(str)


class Task(QThread):
    """一次性后台任务：callable 的结果用 result 信号送回。"""

    result = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, func, parent=None):
        super().__init__(parent)
        self.func = func

    def run(self):
        try:
            self.result.emit(self.func())
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class ScanWorker(QThread):
    item = pyqtSignal(object)
    progress = pyqtSignal(int, int, int)
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, scanner, root, recursive, prune, parent=None):
        super().__init__(parent)
        self.scanner = scanner
        self.root = root
        self.recursive = recursive
        self.prune = prune
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        try:
            result = self.scanner.scan(
                self.root, recursive=self.recursive, prune=self.prune,
                on_item=self.item.emit,
                on_progress=lambda dirs, pending, videos: self.progress.emit(
                    dirs, pending, videos),
                cancel=self._stop.is_set)
            self.done.emit(result)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class JobWorker(QThread):
    job_started = pyqtSignal(int)
    job_progress = pyqtSignal(int, str, float, str)
    job_finished = pyqtSignal(int, object)
    all_done = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, pipeline, store, options, parent=None):
        super().__init__(parent)
        self.pipeline = pipeline
        self.store = store
        self.options = options
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        try:
            while not self._stop.is_set():
                job = self.store.next_queued()
                if not job:
                    break
                self.job_started.emit(job["id"])
                result = self.pipeline.process_job(
                    job["id"], self.options,
                    progress=lambda stage, fraction, message: self.job_progress.emit(
                        job["id"], stage, fraction, message),
                    cancel=self._stop.is_set)
                self.job_finished.emit(job["id"], result)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))
        finally:
            self.all_done.emit()


# ---------- NAS 目录浏览 ----------

class NasBrowser(QDialog):
    def __init__(self, client, start="/", parent=None):
        super().__init__(parent)
        self.client = client
        self.current = start or "/"
        self.setWindowTitle("选择 NAS 目录")
        self.resize(560, 420)

        layout = QVBoxLayout(self)
        self.path_edit = QLineEdit(self.current)
        layout.addWidget(self.path_edit)

        buttons = QHBoxLayout()
        self.up_button = QPushButton("上一级")
        self.go_button = QPushButton("跳转")
        self.refresh_button = QPushButton("刷新")
        buttons.addWidget(self.up_button)
        buttons.addWidget(self.go_button)
        buttons.addWidget(self.refresh_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self.list_widget = QListWidget()
        layout.addWidget(self.list_widget, 1)

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                               QDialogButtonBox.StandardButton.Cancel)
        box.button(QDialogButtonBox.StandardButton.Ok).setText("选择此目录")
        box.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        layout.addWidget(box)

        self.up_button.clicked.connect(self.go_up)
        self.go_button.clicked.connect(lambda: self.load(self.path_edit.text()))
        self.refresh_button.clicked.connect(lambda: self.load(self.current))
        self.list_widget.itemDoubleClicked.connect(self.enter)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)

        self.load(self.current)

    def go_up(self):
        self.load(posixpath.dirname(self.current.rstrip("/")) or "/")

    def enter(self, item):
        name = item.text().rstrip("/")
        self.load(posixpath.join(self.current, name))

    def load(self, path):
        path = (path or "/").rstrip("/") or "/"
        try:
            data = self.client.ls(path)
        except NasError as exc:
            QMessageBox.warning(self, "读取失败", str(exc))
            return
        self.current = data.get("path", path)
        self.path_edit.setText(self.current)
        self.list_widget.clear()
        for entry in data.get("entries", []):
            if entry.get("is_dir"):
                self.list_widget.addItem(entry["name"] + "/")

    def selected_path(self):
        return self.current


# ---------- 主窗口 ----------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("字幕工厂 · 自动判定 + 转写 + 双语字幕")
        self.resize(1180, 760)

        self.store = Store()
        self.store.reset_running()
        self.rules = Rules.load()
        self.settings = self._load_settings()
        self.items = {}
        self.scan_worker = None
        self.job_worker = None
        self.asr_worker = None
        self.tasks = []

        self.log_bus = LogBus()
        self.log_bus.message.connect(self._append_log)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)

        tabs = QTabWidget()
        tabs.addTab(self._build_connect_tab(), "连接")
        tabs.addTab(self._build_scan_tab(), "扫描")
        tabs.addTab(self._build_jobs_tab(), "任务")
        tabs.addTab(self._build_settings_tab(), "设置")
        tabs.addTab(self._build_log_tab(), "日志")
        self.setCentralWidget(tabs)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_jobs)
        self.timer.start(2000)

        self._restore_llm_selection()
        self.log("启动完成。数据目录: " + APP_DIR)
        self.refresh_jobs()

    # ---------- 基础 ----------

    def log(self, message):
        self.log_bus.message.emit(f"[{time.strftime('%H:%M:%S')}] {message}")

    def _append_log(self, message):
        self.log_view.appendPlainText(message)
        if self.log_view.document().blockCount() > 5000:
            self.log_view.clear()

    def _load_settings(self):
        out = {}
        for key, default in SETTINGS_DEFAULTS.items():
            stored = self.store.get_setting(key, {}) or {}
            merged = dict(default)
            merged.update({k: v for k, v in stored.items() if k in default})
            out[key] = merged
        return out

    def save_settings(self):
        for key, value in self.settings.items():
            self.store.set_setting(key, value)

    def client(self):
        nas = self.settings["nas"]
        return NasClient(nas["url"], nas["token"], timeout=60)

    def run_task(self, func, on_result, on_failed=None):
        task = Task(func, self)
        task.result.connect(on_result)
        task.failed.connect(on_failed or (lambda msg: self.log("任务失败: " + msg)))
        task.finished.connect(lambda: self.tasks.remove(task) if task in self.tasks else None)
        self.tasks.append(task)
        task.start()
        return task

    # ---------- 连接页 ----------

    def _build_connect_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)

        nas_box = QGroupBox("NAS（audiosrv）")
        nas_form = QFormLayout(nas_box)
        self.nas_url = QLineEdit(self.settings["nas"]["url"])
        self.nas_token = QLineEdit(self.settings["nas"]["token"])
        self.nas_token.setEchoMode(QLineEdit.EchoMode.Password)
        nas_form.addRow("地址", self.nas_url)
        nas_form.addRow("Token", self.nas_token)
        nas_buttons = QHBoxLayout()
        self.nas_test_button = QPushButton("测试连接")
        self.nas_test_button.clicked.connect(self.test_nas)
        nas_buttons.addWidget(self.nas_test_button)
        nas_buttons.addStretch(1)
        nas_form.addRow(nas_buttons)
        self.nas_status = QLabel("未连接")
        self.nas_status.setWordWrap(True)
        nas_form.addRow("状态", self.nas_status)
        layout.addWidget(nas_box)

        llm_box = QGroupBox("LLM 校对 + 翻译（LM Studio / Strata 等 OpenAI 兼容后端）")
        llm_form = QFormLayout(llm_box)
        self.llm_enabled = QCheckBox("启用")
        self.llm_enabled.setChecked(self.settings["llm"]["enabled"])
        llm_form.addRow(self.llm_enabled)
        self.llm_backend = QComboBox()
        self.llm_backend.currentIndexChanged.connect(self._on_backend_changed)
        llm_form.addRow("后端", self.llm_backend)
        self.llm_model = QComboBox()
        self.llm_model.setEditable(True)
        llm_form.addRow("模型", self.llm_model)
        self.llm_extra = QLineEdit(", ".join(self.settings["llm"]["extra"]))
        self.llm_extra.setPlaceholderText("额外探测地址，逗号分隔，例如 http://127.0.0.1:9000/v1")
        llm_form.addRow("额外地址", self.llm_extra)
        self.llm_batch = QSpinBox()
        self.llm_batch.setRange(1, 100)
        self.llm_batch.setValue(self.settings["llm"]["batch"])
        llm_form.addRow("每批条数", self.llm_batch)
        self.llm_skip_cjk = QCheckBox("整批都是中文时跳过 LLM（省时间，但不做校对）")
        self.llm_skip_cjk.setChecked(self.settings["llm"].get("skip_cjk", False))
        llm_form.addRow(self.llm_skip_cjk)
        self.llm_polish = QCheckBox("LLM 校对原文（修正错别字、同音误识、断句）")
        self.llm_polish.setChecked(self.settings["llm"].get("polish", True))
        llm_form.addRow(self.llm_polish)
        self.llm_translate = QCheckBox("LLM 翻译成中文（关掉则只输出原文）")
        self.llm_translate.setChecked(self.settings["llm"].get("translate", True))
        llm_form.addRow(self.llm_translate)
        llm_buttons = QHBoxLayout()
        probe_button = QPushButton("自动探测后端")
        probe_button.clicked.connect(self.probe_llm)
        llm_buttons.addWidget(probe_button)
        llm_buttons.addStretch(1)
        llm_form.addRow(llm_buttons)
        self.llm_status = QLabel("未探测")
        self.llm_status.setWordWrap(True)
        llm_form.addRow("状态", self.llm_status)
        layout.addWidget(llm_box)

        asr_box = QGroupBox("ASR（复用本机 FunASR 模型）")
        asr_form = QFormLayout(asr_box)
        self.asr_model = QComboBox()
        self.asr_model.setEditable(True)
        self._fill_asr_models()
        asr_form.addRow("模型", self.asr_model)
        self.asr_device = QComboBox()
        self.asr_device.setEditable(True)
        self.asr_device.addItems(["", "cuda:0", "cpu"])
        self.asr_device.setCurrentText(self.settings["asr"]["device"])
        asr_form.addRow("设备", self.asr_device)
        self.asr_lang = QComboBox()
        self.asr_lang.setEditable(True)
        self.asr_lang.addItems(["auto", "zh", "en", "ja", "ko"])
        self.asr_lang.setCurrentText(self.settings["asr"]["lang"])
        asr_form.addRow("语言", self.asr_lang)
        self.asr_vad = QSpinBox()
        self.asr_vad.setRange(5000, 120000)
        self.asr_vad.setSingleStep(5000)
        self.asr_vad.setValue(self.settings["asr"]["vad_max"])
        asr_form.addRow("VAD 单段上限(ms)", self.asr_vad)
        self.asr_itn = QCheckBox("启用逆文本规范化（数字/标点）")
        self.asr_itn.setChecked(self.settings["asr"]["use_itn"])
        asr_form.addRow(self.asr_itn)
        asr_buttons = QHBoxLayout()
        check_button = QPushButton("环境自检")
        check_button.clicked.connect(self.check_asr)
        asr_buttons.addWidget(check_button)
        asr_buttons.addStretch(1)
        asr_form.addRow(asr_buttons)
        self.asr_status = QPlainTextEdit("未自检")
        self.asr_status.setReadOnly(True)
        self.asr_status.setMinimumHeight(96)
        self.asr_status.setMaximumHeight(140)
        asr_form.addRow("状态", self.asr_status)
        layout.addWidget(asr_box)

        save_button = QPushButton("保存连接设置")
        save_button.clicked.connect(self.save_connection_tab)
        layout.addWidget(save_button)
        layout.addStretch(1)
        return wrap_scroll(page)

    def _fill_asr_models(self):
        self.asr_model.clear()
        self.asr_model.addItem("（用 config.json 的模型）", "")
        try:
            from model_manager import ModelManager

            manager = ModelManager()
            for model in manager.get_downloaded_models():
                self.asr_model.addItem(model.get("name", model["id"]), model["id"])
        except Exception as exc:  # noqa: BLE001
            self.log(f"读取本地模型列表失败: {exc}")
        current = self.settings["asr"]["model"]
        index = self.asr_model.findData(current)
        if index >= 0:
            self.asr_model.setCurrentIndex(index)
        elif current:
            self.asr_model.setCurrentText(current)

    def _on_backend_changed(self):
        data = self.llm_backend.currentData()
        self.llm_model.clear()
        if data:
            self.llm_model.addItems(data.get("models", []))
            saved = self.settings["llm"]["model"]
            if saved:
                self.llm_model.setCurrentText(saved)

    def save_connection_tab(self):
        self.settings["nas"] = {"url": self.nas_url.text().strip(),
                                "token": self.nas_token.text().strip()}
        model_data = self.asr_model.currentData()
        self.settings["asr"] = {
            "model": model_data if model_data is not None else self.asr_model.currentText().strip(),
            "device": self.asr_device.currentText().strip(),
            "lang": self.asr_lang.currentText().strip() or "auto",
            "vad_max": self.asr_vad.value(),
            "use_itn": self.asr_itn.isChecked(),
        }
        backend = self.llm_backend.currentData() or {}
        saved_llm = self.settings["llm"]
        self.settings["llm"] = {
            "enabled": self.llm_enabled.isChecked(),
            # 还没探测后端时保留上次保存的地址与模型，别把配置冲掉
            "base_url": backend.get("base_url") or saved_llm.get("base_url", ""),
            "model": self.llm_model.currentText().strip() or saved_llm.get("model", ""),
            "batch": self.llm_batch.value(),
            "skip_cjk": self.llm_skip_cjk.isChecked(),
            "polish": self.llm_polish.isChecked(),
            "translate": self.llm_translate.isChecked(),
            "extra": [x.strip() for x in self.llm_extra.text().split(",") if x.strip()],
        }
        self.save_settings()
        self.log("连接设置已保存")
        if self.asr_worker:
            self.asr_worker.stop()
            self.asr_worker = None

    def _restore_llm_selection(self):
        """启动时把上次保存的后端/模型显示出来（探测结果要重新点按钮才有）。"""
        saved = self.settings["llm"]
        if not saved.get("base_url"):
            return
        entry = {"name": "已保存", "base_url": saved["base_url"],
                 "models": [saved["model"]] if saved.get("model") else []}
        self.llm_backend.blockSignals(True)
        self.llm_backend.addItem(f"已保存（{saved['base_url']}）", entry)
        self.llm_backend.setCurrentIndex(0)
        self.llm_backend.blockSignals(False)
        self._on_backend_changed()
        if saved.get("model"):
            self.llm_model.setCurrentText(saved["model"])
        self.llm_status.setText(
            f"已保存后端 {saved['base_url']}，模型 {saved.get('model') or '未选'}。"
            "点「自动探测后端」可刷新。")

    def test_nas(self):
        self.nas_status.setText("连接中…")
        client = NasClient(self.nas_url.text().strip(), self.nas_token.text().strip(), timeout=10)

        def work():
            return client.health()

        def done(health):
            lines = [f"版本 {health.get('version')}，ffmpeg: {health.get('ffmpeg') or '无'}"]
            if health.get("open_roots"):
                lines.append("警告：NAS 端未限制目录白名单")
            else:
                lines.append("可访问目录：" + "、".join(health.get("roots", [])))
            if not health.get("auth"):
                lines.append("警告：NAS 端未启用 token")
            if health.get("busy"):
                lines.append("NAS 端正忙（正在抽音频）")
            self.nas_status.setText("\n".join(lines))
            self.log("NAS 连接正常: " + json.dumps(health, ensure_ascii=False))

        def failed(message):
            self.nas_status.setText("连接失败：" + message)
            self.log("NAS 连接失败: " + message)

        self.run_task(work, done, failed)

    def probe_llm(self):
        self.llm_status.setText("探测中…")
        extra = [x.strip() for x in self.llm_extra.text().split(",") if x.strip()]

        def work():
            return L.discover_backends(extra=extra, timeout=3)

        def done(backends):
            self.llm_backend.clear()
            if not backends:
                self.llm_status.setText("没有探测到可用后端（确认 LM Studio 已启动并开启服务）")
                return
            for backend in backends:
                label = (f"{backend['name']} ({backend['base_url']})"
                         if backend["name"] != backend["base_url"] else backend["base_url"])
                self.llm_backend.addItem(label, backend)
            saved = self.settings["llm"]["base_url"]
            for i, backend in enumerate(backends):
                if backend["base_url"] == saved:
                    self.llm_backend.setCurrentIndex(i)
                    break
            self.llm_status.setText("探测到 " + "、".join(
                f"{b['name']}({len(b['models'])} 模型)" for b in backends))
            self.log("LLM 后端: " + json.dumps(backends, ensure_ascii=False))

        self.run_task(work, done, lambda m: self.llm_status.setText("探测失败: " + m))

    def check_asr(self):
        self.asr_status.setPlainText("自检中…")
        script = os.path.join(APP_DIR, "subtitle_batch.py")

        def work():
            proc = subprocess.run([sys.executable, script, "--selfcheck"],
                                  capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=180)
            return proc.stdout or proc.stderr

        def done(text):
            try:
                data = json.loads(text)
                cuda = data.get("cuda")
                cuda_text = "可用" if cuda else ("不可用" if cuda is not None else "未检测（torch 未安装）")
                summary = [f"torch: {data.get('torch')}", f"CUDA: {cuda_text}"]
                if data.get("gpu"):
                    summary.append(f"GPU: {data['gpu']}")
                summary.append("模型目录: " + str(data.get("model_dir")))
                models = data.get("models")
                if isinstance(models, list):
                    summary.append("已下载模型: " + ("、".join(models) if models else "无"))
                else:
                    summary.append("已下载模型: " + str(models))
                self.asr_status.setPlainText("\n".join(summary))
            except json.JSONDecodeError:
                self.asr_status.setPlainText(text.strip()[:500])
            self.log("ASR 自检:\n" + text.strip())

        self.run_task(work, done, lambda m: self.asr_status.setPlainText("自检失败: " + m))

    # ---------- 扫描页 ----------

    def _build_scan_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)

        top = QHBoxLayout()
        top.addWidget(QLabel("根目录"))
        self.scan_root = QLineEdit(self.settings["scan"]["root"])
        top.addWidget(self.scan_root, 1)
        browse = QPushButton("浏览 NAS…")
        browse.clicked.connect(self.browse_nas)
        top.addWidget(browse)
        self.scan_recursive = QCheckBox("递归")
        self.scan_recursive.setChecked(self.settings["scan"]["recursive"])
        top.addWidget(self.scan_recursive)
        self.scan_prune = QCheckBox("清理已消失文件")
        self.scan_prune.setChecked(self.settings["scan"]["prune"])
        top.addWidget(self.scan_prune)
        self.scan_button = QPushButton("开始扫描")
        self.scan_button.clicked.connect(self.start_scan)
        top.addWidget(self.scan_button)
        self.scan_stop_button = QPushButton("停止")
        self.scan_stop_button.setEnabled(False)
        self.scan_stop_button.clicked.connect(self.stop_scan)
        top.addWidget(self.scan_stop_button)
        layout.addLayout(top)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("过滤"))
        self.scan_filter = QComboBox()
        self.scan_filter.addItem("全部", "")
        for state, label in STATE_LABELS.items():
            self.scan_filter.addItem(label, state)
        self.scan_filter.currentIndexChanged.connect(self.apply_filter)
        filter_row.addWidget(self.scan_filter)
        self.scan_status = QLabel("未扫描")
        filter_row.addWidget(self.scan_status, 1)
        layout.addLayout(filter_row)

        self.scan_table = QTableWidget(0, 5)
        self.scan_table.setHorizontalHeaderLabels(["路径", "状态", "时长", "大小", "判定原因"])
        self.scan_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.scan_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.scan_table.verticalHeader().setVisible(False)
        header = self.scan_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.scan_table, 1)

        buttons = QHBoxLayout()
        for text, slot in (("选中项加入队列", self.queue_selected),
                           ("全部「需转写」加入队列", self.queue_all_needed),
                           ("强制转写", lambda: self.set_override(D.OVERRIDE_FORCE_TRANSCRIBE)),
                           ("强制跳过（不转写）", lambda: self.set_override(D.OVERRIDE_FORCE_SKIP)),
                           ("清除人工覆盖", lambda: self.set_override(""))):
            button = QPushButton(text)
            button.clicked.connect(slot)
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        return page

    def browse_nas(self):
        try:
            client = self.client()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "错误", str(exc))
            return
        dialog = NasBrowser(client, self.scan_root.text().strip() or "/", self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.scan_root.setText(dialog.selected_path())

    def start_scan(self):
        if self.scan_worker:
            return
        root = self.scan_root.text().strip() or "/"
        self.settings["scan"] = {"root": root, "recursive": self.scan_recursive.isChecked(),
                                 "prune": self.scan_prune.isChecked()}
        self.save_settings()

        self.items.clear()
        self.scan_table.setRowCount(0)
        self.scan_button.setEnabled(False)
        self.scan_stop_button.setEnabled(True)
        self.scan_status.setText("扫描中…")

        scanner = Scanner(self.client(), self.rules, self.store)
        self.scan_worker = ScanWorker(scanner, root, self.scan_recursive.isChecked(),
                                      self.scan_prune.isChecked(), self)
        self.scan_worker.item.connect(self._on_scan_item)
        self.scan_worker.progress.connect(
            lambda dirs, pending, videos: self.scan_status.setText(
                f"已扫描 {dirs} 个目录，待处理 {pending}，发现 {videos} 个视频"))
        self.scan_worker.done.connect(self._on_scan_done)
        self.scan_worker.failed.connect(self._on_scan_failed)
        self.scan_worker.finished.connect(self._reset_scan_worker)
        self.scan_worker.start()

    def stop_scan(self):
        if self.scan_worker:
            self.scan_worker.stop()
            self.scan_status.setText("正在停止…")

    def _reset_scan_worker(self):
        self.scan_worker = None
        self.scan_button.setEnabled(True)
        self.scan_stop_button.setEnabled(False)

    def _on_scan_item(self, item):
        self.items[item.path] = item
        if self._passes_filter(item):
            self._append_scan_row(item)

    def _passes_filter(self, item):
        wanted = self.scan_filter.currentData()
        return not wanted or item.state == wanted

    def _append_scan_row(self, item):
        row = self.scan_table.rowCount()
        self.scan_table.insertRow(row)
        path_item = QTableWidgetItem(item.path)
        path_item.setData(Qt.ItemDataRole.UserRole, item.path)
        self.scan_table.setItem(row, 0, path_item)
        self.scan_table.setItem(row, 1, QTableWidgetItem(STATE_LABELS.get(item.state, item.state)))
        self.scan_table.setItem(row, 2, QTableWidgetItem(fmt_duration(item.duration)))
        self.scan_table.setItem(row, 3, QTableWidgetItem(fmt_size(item.size)))
        self.scan_table.setItem(row, 4, QTableWidgetItem("；".join(item.decision.reasons)))

    def apply_filter(self):
        self.scan_table.setRowCount(0)
        for item in self.items.values():
            if self._passes_filter(item):
                self._append_scan_row(item)

    def _on_scan_done(self, result):
        counts = result.counts()
        summary = "、".join(f"{STATE_LABELS.get(k, k)} {v}" for k, v in sorted(counts.items()))
        self.scan_status.setText(f"扫描完成：{len(result.items)} 个视频（{summary}）")
        if result.errors:
            self.log(f"扫描中有 {len(result.errors)} 个目录读取失败")
            for path, message in result.errors[:20]:
                self.log(f"  {path}: {message}")

    def _on_scan_failed(self, message):
        self.scan_status.setText("扫描失败: " + message)
        self.log("扫描失败: " + message)

    def _selected_paths(self):
        paths = []
        for index in self.scan_table.selectionModel().selectedRows():
            item = self.scan_table.item(index.row(), 0)
            if item:
                paths.append(item.data(Qt.ItemDataRole.UserRole))
        return paths

    def _queue(self, paths):
        added = 0
        for path in paths:
            record = self.store.get_file(path) or {}
            self.store.add_job(path, record.get("size", 0), record.get("mtime", 0))
            added += 1
        self.log(f"加入队列 {added} 个文件")
        self.refresh_jobs()

    def queue_selected(self):
        paths = self._selected_paths()
        if not paths:
            QMessageBox.information(self, "提示", "先在表格里选中要处理的行")
            return
        self._queue(paths)

    def queue_all_needed(self):
        paths = [p for p, item in self.items.items() if item.state == D.STATE_NEEDS]
        if not paths:
            QMessageBox.information(self, "提示", "没有「需转写」的文件")
            return
        self._queue(paths)

    def set_override(self, override):
        paths = self._selected_paths()
        if not paths:
            QMessageBox.information(self, "提示", "先选中要覆盖的行")
            return
        for path in paths:
            self.store.set_override(path, override)
        self.log(f"已对 {len(paths)} 个文件设置覆盖: {override or '清除'}，重新扫描后生效")
        for path in paths:
            item = self.items.get(path)
            if item:
                item.decision = D.Decision(
                    "unknown", [f"人工覆盖：{override or '清除'}（重新扫描后生效）"])
        self.apply_filter()

    # ---------- 任务页 ----------

    def _build_jobs_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)

        self.jobs_table = QTableWidget(0, 6)
        self.jobs_table.setHorizontalHeaderLabels(["ID", "路径", "状态", "阶段", "进度", "信息"])
        self.jobs_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.jobs_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.jobs_table.verticalHeader().setVisible(False)
        header = self.jobs_table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.jobs_table, 1)

        row = QHBoxLayout()
        self.job_progress = QProgressBar()
        self.job_progress.setRange(0, 100)
        row.addWidget(self.job_progress, 1)
        self.job_stage = QLabel("空闲")
        row.addWidget(self.job_stage, 1)
        layout.addLayout(row)

        buttons = QHBoxLayout()
        self.start_button = QPushButton("开始处理队列")
        self.start_button.clicked.connect(self.start_jobs)
        buttons.addWidget(self.start_button)
        self.stop_button = QPushButton("停止（跑完当前文件后）")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop_jobs)
        buttons.addWidget(self.stop_button)
        clear_button = QPushButton("清理已结束")
        clear_button.clicked.connect(self.clear_finished)
        buttons.addWidget(clear_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        return page

    def refresh_jobs(self):
        jobs = self.store.list_jobs(limit=300)
        self.jobs_table.setRowCount(len(jobs))
        for row, job in enumerate(jobs):
            values = [
                str(job["id"]),
                job["path"],
                JOB_LABELS.get(job["status"], job["status"]),
                job["stage"],
                "—" if job["status"] == JOB_SKIPPED else f"{job['progress'] * 100:.0f}%",
                job["error"] or job["message"],
            ]
            for col, value in enumerate(values):
                self.jobs_table.setItem(row, col, QTableWidgetItem(value))

    def clear_finished(self):
        removed = self.store.clear_finished()
        self.log(f"清理了 {removed} 条已结束的任务")
        self.refresh_jobs()

    def build_options(self):
        output = self.settings["output"]
        llm = self.settings["llm"]
        asr = self.settings["asr"]
        features = self.settings["features"]
        backend = {}
        if llm.get("enabled") and llm.get("base_url") and llm.get("model"):
            backend = {"base_url": llm["base_url"], "models": [llm["model"]]}
        return JobOptions(
            asr_model=asr.get("model", ""),
            device=asr.get("device", ""),
            language=asr.get("lang", "auto"),
            use_itn=asr.get("use_itn", True),
            vad_max_segment=asr.get("vad_max", 30000),
            audio_codec=output.get("codec", "flac"),
            bilingual=output.get("bilingual", True),
            llm_enabled=bool(backend),
            llm_backend=backend,
            llm_model=llm.get("model", ""),
            llm_batch=llm.get("batch", 20),
            llm_skip_cjk=llm.get("skip_cjk", False),
            llm_polish=llm.get("polish", True),
            llm_translate=llm.get("translate", True),
            max_chars=output.get("max_chars", 42),
            dedupe=features.get("dedupe", True),
            merge_short=features.get("merge_short", True),
            split_long=features.get("split_long", True),
            resume=features.get("resume", True),
            overwrite=output.get("overwrite", False),
            keep_cache=output.get("keep_cache", False),
        )

    def start_jobs(self):
        if self.job_worker:
            return
        if not self.store.next_queued():
            QMessageBox.information(self, "提示", "队列是空的，先去「扫描」页加入任务")
            return
        # 先把当前界面上的设置落盘，避免「探测了后端但没点保存」导致 LLM 不生效
        self.save_connection_tab()
        options = self.build_options()
        if options.llm_enabled:
            modes = []
            if options.llm_polish:
                modes.append("校对")
            if options.llm_translate:
                modes.append("翻译")
            self.log(f"LLM {'+'.join(modes) or '（已全部关闭）'}："
                     f"{options.llm_backend.get('base_url')} / {options.llm_model}，"
                     f"每批 {options.llm_batch} 条"
                     + ("，中文批次跳过" if options.llm_skip_cjk else ""))
        else:
            self.log("警告：没有可用的 LLM（未启用 / 未填后端 / 未选模型），"
                     "本次只转写，不做校对与翻译")
        asr = self.settings["asr"]
        if self.asr_worker is None:
            self.asr_worker = AsrWorker(model=asr.get("model", ""), device=asr.get("device", ""),
                                        lang=asr.get("lang", "auto"),
                                        use_itn=asr.get("use_itn", True),
                                        vad_max=asr.get("vad_max", 30000),
                                        logger=self.log,
                                        script=os.environ.get("SUBFACTORY_ASR_SCRIPT") or None)
        pipeline = Pipeline(self.client(), self.rules, self.store,
                            asr_runner=self.asr_worker.run, logger=self.log)
        self.job_worker = JobWorker(pipeline, self.store, options, self)
        self.job_worker.job_started.connect(
            lambda job_id: self.log(f"开始任务 #{job_id}"))
        self.job_worker.job_progress.connect(self._on_job_progress)
        self.job_worker.job_finished.connect(self._on_job_finished)
        self.job_worker.all_done.connect(self._on_jobs_done)
        self.job_worker.failed.connect(lambda m: self.log("队列异常: " + m))
        self.job_worker.finished.connect(self._reset_job_worker)
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.job_worker.start()

    def stop_jobs(self):
        if self.job_worker:
            self.job_worker.stop()
            self.job_stage.setText("正在停止…")

    def _reset_job_worker(self):
        self.job_worker = None
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.job_stage.setText("空闲")
        self.job_progress.setValue(0)

    def _on_job_progress(self, job_id, stage, fraction, message):
        self.job_progress.setValue(int(fraction * 100))
        self.job_stage.setText(f"#{job_id} {stage} {message}")

    def _on_job_finished(self, job_id, result):
        self.log(f"任务 #{job_id} {result.status}: {result.message or result.error}")
        self.refresh_jobs()

    def _on_jobs_done(self):
        self.log("队列处理完毕")

    # ---------- 设置页 ----------

    def _build_settings_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)

        out_box = QGroupBox("输出")
        out_form = QFormLayout(out_box)
        self.out_bilingual = QCheckBox("双语字幕（原文 + 中文）")
        self.out_bilingual.setChecked(self.settings["output"]["bilingual"])
        out_form.addRow(self.out_bilingual)
        self.out_overwrite = QCheckBox("覆盖 NAS 上已有的同名字幕")
        self.out_overwrite.setChecked(self.settings["output"]["overwrite"])
        out_form.addRow(self.out_overwrite)
        self.out_chars = QSpinBox()
        self.out_chars.setRange(10, 120)
        self.out_chars.setValue(self.settings["output"]["max_chars"])
        out_form.addRow("每行最大字符数", self.out_chars)
        self.out_codec = QComboBox()
        self.out_codec.addItems(["flac", "opus"])
        self.out_codec.setCurrentText(self.settings["output"]["codec"])
        out_form.addRow("音频编码", self.out_codec)
        self.out_keep = QCheckBox("保留本地音频与 jsonl 缓存（占磁盘）")
        self.out_keep.setChecked(self.settings["output"]["keep_cache"])
        out_form.addRow(self.out_keep)
        layout.addWidget(out_box)

        rules_box = QGroupBox("判定规则（哪些证据算「已有字幕」）")
        rules_form = QFormLayout(rules_box)
        self.rule_min_size = QSpinBox()
        self.rule_min_size.setRange(0, 100000)
        self.rule_min_size.setValue(int(self.rules.get("min_size_mb") or 0))
        rules_form.addRow("小于该体积跳过(MB)", self.rule_min_size)
        self.rule_toggles = {}
        for key, label in (("use_name_marks", "文件名标记（如 -C）算已有字幕"),
                           ("use_sidecars", "同目录同名外挂字幕算已有字幕"),
                           ("use_subdir_sidecars", "字幕子目录（Subs/字幕）里的同名字幕算已有字幕"),
                           ("use_embedded_text", "内嵌文本字幕流算已有字幕"),
                           ("bitmap_counts_as_subtitle", "内嵌图形字幕（PGS/VobSub）算已有字幕")):
            box = QCheckBox(label)
            box.setChecked(bool(self.rules.get(key, True)))
            self.rule_toggles[key] = box
            rules_form.addRow(box)
        rules_form.addRow(QLabel("文件名标记正则（每行一条，命中即视为已有字幕）"))
        self.rule_marks = QPlainTextEdit()
        self.rule_marks.setPlainText("\n".join(self.rules.get("name_mark_patterns", [])))
        self.rule_marks.setMaximumHeight(120)
        rules_form.addRow(self.rule_marks)
        rules_buttons = QHBoxLayout()
        save_rules = QPushButton("保存规则")
        save_rules.clicked.connect(self.save_rules)
        rules_buttons.addWidget(save_rules)
        reset_rules = QPushButton("恢复默认")
        reset_rules.clicked.connect(self.reset_rules)
        rules_buttons.addWidget(reset_rules)
        rules_buttons.addStretch(1)
        rules_form.addRow(rules_buttons)
        layout.addWidget(rules_box)

        feat_box = QGroupBox("处理流程开关")
        feat_form = QFormLayout(feat_box)
        features = self.settings["features"]
        self.feat_toggles = {}
        for key, label in (("dedupe", "去掉 VAD 重叠造成的重复片段"),
                           ("merge_short", "把过短的碎片并入相邻字幕"),
                           ("split_long", "超长句按标点切分（按字数分配时间）"),
                           ("resume", "ASR 断点续跑（中断后复用已有 jsonl）")):
            box = QCheckBox(label)
            box.setChecked(bool(features.get(key, True)))
            self.feat_toggles[key] = box
            feat_form.addRow(box)
        layout.addWidget(feat_box)

        save_button = QPushButton("保存设置")
        save_button.clicked.connect(self.save_output_tab)
        layout.addWidget(save_button)
        layout.addStretch(1)
        return wrap_scroll(page)

    def save_output_tab(self):
        self._save_output_and_rules()
        self.log("全部设置已保存（含输出、流程开关与判定规则；重新扫描后生效）")

    def save_rules(self):
        self._save_output_and_rules()
        self.log("规则与全部设置已保存（重新扫描后生效）")

    def _save_output_and_rules(self):
        self.settings["output"] = {
            "bilingual": self.out_bilingual.isChecked(),
            "overwrite": self.out_overwrite.isChecked(),
            "max_chars": self.out_chars.value(),
            "codec": self.out_codec.currentText(),
            "keep_cache": self.out_keep.isChecked(),
        }
        self.settings["features"] = {
            key: box.isChecked() for key, box in self.feat_toggles.items()
        }
        self.save_settings()
        self.rules.data["min_size_mb"] = self.rule_min_size.value()
        for key, box in self.rule_toggles.items():
            self.rules.data[key] = box.isChecked()
        marks = [line.strip() for line in self.rule_marks.toPlainText().splitlines() if line.strip()]
        self.rules.data["name_mark_patterns"] = marks
        self.rules._mark_cache = None
        self.rules.save()

    def reset_rules(self):
        self.rules = Rules(json.loads(json.dumps(DEFAULT_RULES)))
        self.rules.save()
        self.rule_min_size.setValue(int(self.rules.get("min_size_mb") or 0))
        for key, box in self.rule_toggles.items():
            box.setChecked(bool(self.rules.get(key, True)))
        self.rule_marks.setPlainText("\n".join(self.rules.get("name_mark_patterns", [])))
        self.log("规则已恢复默认")

    # ---------- 日志页 ----------

    def _build_log_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(self.log_view, 1)
        clear = QPushButton("清空日志")
        clear.clicked.connect(self.log_view.clear)
        layout.addWidget(clear)
        return page

    # ---------- 关闭 ----------

    def closeEvent(self, event):
        if self.scan_worker:
            self.scan_worker.stop()
            self.scan_worker.wait(3000)
        if self.job_worker:
            self.job_worker.stop()
            self.job_worker.wait(5000)
        if self.asr_worker:
            self.asr_worker.stop()
        self.store.close()
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
