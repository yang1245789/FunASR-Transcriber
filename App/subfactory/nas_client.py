"""NAS 端 audiosrv 的 HTTP 客户端（只用标准库，PC 端零 SMB）。

NAS 端接口契约：
    Authorization: Bearer <token>
    GET  /api/v1/health
    GET  /api/v1/ls?path=
    GET  /api/v1/probe?path=
    GET  /api/v1/audio?path=&codec=flac|opus      （16k 单声道，流式，支持 Range）
    POST /api/v1/subtitle  {path, filename, content, overwrite}
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request


class NasError(Exception):
    """NAS 端调用失败。"""

    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}


class NasAuthError(NasError):
    """token 不对或被拒绝。"""


class NasNotFound(NasError):
    """路径不存在。"""


class SubtitleExists(NasError):
    """目标字幕已存在（HTTP 409）。"""


class NasBusy(NasError):
    """NAS 端正忙（另一个音频任务在抽）。"""


def _join_posix(directory, name):
    if directory.endswith("/"):
        return directory + name
    return directory + "/" + name


class NasClient:
    def __init__(self, base_url, token="", timeout=30, user_agent="SubtitleFactory/0.1"):
        self.base_url = (base_url or "").rstrip("/")
        self.token = token or ""
        self.timeout = timeout
        self.user_agent = user_agent

    # ---------- 基础 ----------

    def _url(self, path, params=None):
        url = self.base_url + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        return url

    def _headers(self):
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        return headers

    def _open(self, path, params=None, method="GET", body=None, timeout=None):
        url = self._url(path, params)
        data = None
        headers = self._headers()
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            return urllib.request.urlopen(request, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as exc:
            raise self._from_http_error(exc) from None
        except urllib.error.URLError as exc:
            raise NasError(f"无法连接 NAS: {exc.reason}") from None
        except OSError as exc:
            raise NasError(f"网络错误: {exc}") from None

    @staticmethod
    def _from_http_error(exc):
        raw = b""
        try:
            raw = exc.read()
        except OSError:
            pass
        payload = {}
        message = f"HTTP {exc.code}"
        if raw:
            try:
                payload = json.loads(raw.decode("utf-8", "replace"))
                message = payload.get("error") or message
            except json.JSONDecodeError:
                message = raw.decode("utf-8", "replace")[:200] or message
        if exc.code in (401, 403):
            return NasAuthError(message, exc.code, payload)
        if exc.code == 404:
            return NasNotFound(message, exc.code, payload)
        if exc.code == 409:
            return SubtitleExists(message, exc.code, payload)
        if exc.code in (429, 503):
            return NasBusy(message, exc.code, payload)
        return NasError(message, exc.code, payload)

    def _get_json(self, path, params=None, timeout=None):
        with self._open(path, params, timeout=timeout) as resp:
            raw = resp.read()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise NasError(f"NAS 返回的不是 JSON: {exc}") from None

    # ---------- 接口 ----------

    def health(self, timeout=10):
        return self._get_json("/api/v1/health", timeout=timeout)

    def ls(self, path):
        """返回 {"path": ..., "entries": [{name,is_dir,size,mtime}]}。"""
        return self._get_json("/api/v1/ls", {"path": path})

    def probe(self, path):
        """返回 {"duration", "has_video", "audio": [...], "subtitles": [...]}。"""
        return self._get_json("/api/v1/probe", {"path": path}, timeout=max(self.timeout, 60))

    def write_subtitle(self, path, filename, content, overwrite=False):
        body = {
            "path": path,
            "filename": filename,
            "content": content,
            "overwrite": bool(overwrite),
        }
        with self._open("/api/v1/subtitle", method="POST", body=body,
                        timeout=max(self.timeout, 60)) as resp:
            raw = resp.read()
        return json.loads(raw.decode("utf-8", "replace")) if raw else {}

    def download_audio(self, path, dest_path, codec="flac", progress=None, cancel=None,
                       audio_index=None):
        """把 NAS 端抽好的 16k 单声道音频流式写到 dest_path。

        progress(downloaded_bytes, total_bytes)  total 未知时为 0
        cancel() 返回 True 时中断，并删除半成品。
        """
        params = {"path": path, "codec": codec, "audio_index": audio_index}
        resp = self._open("/api/v1/audio", params, timeout=max(self.timeout, 120))
        total = 0
        try:
            length = resp.headers.get("Content-Length")
            if length and length.isdigit():
                total = int(length)
        except (AttributeError, ValueError):
            total = 0

        os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
        downloaded = 0
        tmp_path = dest_path + ".part"
        try:
            with open(tmp_path, "wb") as f:
                while True:
                    if cancel is not None and cancel():
                        raise NasError("已取消")
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if progress:
                        progress(downloaded, total)
            os.replace(tmp_path, dest_path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        finally:
            try:
                resp.close()
            except OSError:
                pass
        return dest_path

    # ---------- 便捷 ----------

    def ls_dirs(self, path):
        """只取子目录名。"""
        data = self.ls(path)
        return [e["name"] for e in data.get("entries", []) if e.get("is_dir")]

    @staticmethod
    def join(directory, name):
        return _join_posix(directory, name)
