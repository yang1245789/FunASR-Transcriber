"""LLM 校对 + 翻译客户端（OpenAI 兼容接口，本地后端免密钥）。

后端自动探测：依次请求各候选地址的 /v1/models，能返回模型列表的才算可用。
LM Studio 默认 1234 端口；其它后端（Strata / Ollama / llama.cpp）可在设置里加地址。
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field

DEFAULT_BACKENDS = [
    {"name": "LM Studio", "base_url": "http://127.0.0.1:1234/v1"},
    {"name": "Strata", "base_url": "http://127.0.0.1:8080/v1"},
    {"name": "Ollama", "base_url": "http://127.0.0.1:11434/v1"},
    {"name": "llama.cpp", "base_url": "http://127.0.0.1:8000/v1"},
]

def build_system_prompt(polish=True, translate=True):
    """按开关生成系统提示词：只校对 / 只翻译 / 都做。"""
    if polish:
        text_rule = "1. t 只修正明显的错别字、同音误识和断句问题，不改写含义，不增删信息；"
    else:
        text_rule = "1. t 原样输出输入的原文，不要做任何修改；"
    if translate:
        trans_rule = "2. z 是自然流畅的简体中文，若原文已是简体中文则 z 与 t 相同；"
    else:
        trans_rule = "2. z 一律填空字符串 \"\"；"
    return (
        "你是专业的字幕校对与翻译助手。输入是一个 JSON 数组，每项为 {\"i\": 序号, \"t\": 原文}。\n"
        "请逐条处理，输出一个 JSON 数组，每项为 {\"i\": 序号, \"t\": 校对后的原文, \"z\": 简体中文翻译}。\n"
        "要求：\n"
        f"{text_rule}\n"
        f"{trans_rule}\n"
        "3. 严格保持序号 i 与顺序，输出条数必须与输入完全一致；\n"
        "4. 只输出 JSON 数组本身，不要代码块标记，不要任何解释。"
    )


SYSTEM_PROMPT = build_system_prompt()


class LlmError(Exception):
    pass


def _request(url, payload=None, api_key="", timeout=60, method=None):
    data = None
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method=method or ("POST" if data else "GET"))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read()
        except OSError:
            pass
        detail = body.decode("utf-8", "replace")[:300]
        raise LlmError(f"HTTP {exc.code}: {detail}") from None
    except urllib.error.URLError as exc:
        raise LlmError(f"连接失败: {exc.reason}") from None
    except OSError as exc:
        raise LlmError(f"网络错误: {exc}") from None


def list_models(base_url, api_key="", timeout=5):
    raw = _request(base_url.rstrip("/") + "/models", api_key=api_key, timeout=timeout)
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        raise LlmError("模型列表不是合法 JSON") from None
    items = data.get("data") if isinstance(data, dict) else data
    models = []
    for item in items or []:
        if isinstance(item, dict):
            name = item.get("id") or item.get("name")
            if name:
                models.append(str(name))
        elif isinstance(item, str):
            models.append(item)
    return models


def discover_backends(extra=None, timeout=3):
    """返回可用后端列表：[{"name", "base_url", "models": [...]}]。"""
    candidates = list(DEFAULT_BACKENDS)
    for item in extra or []:
        if isinstance(item, str):
            candidates.append({"name": item, "base_url": item})
        elif isinstance(item, dict) and item.get("base_url"):
            candidates.append(item)

    found = []
    seen = set()
    for cand in candidates:
        base_url = str(cand["base_url"]).rstrip("/")
        if base_url in seen:
            continue
        seen.add(base_url)
        try:
            models = list_models(base_url, api_key=cand.get("api_key", ""), timeout=timeout)
        except LlmError:
            continue
        if models:
            found.append({"name": cand.get("name") or base_url, "base_url": base_url,
                          "models": models, "api_key": cand.get("api_key", "")})
    return found


def is_cjk_text(text):
    """判断是否已经是中文（中日韩字符占比过半）。"""
    letters = [ch for ch in text if ch.isalnum()]
    if not letters:
        return False
    cjk = sum(1 for ch in letters if ord(ch) >= 0x2E80)
    return cjk * 2 > len(letters)


def extract_json_array(text):
    """从模型输出里抠出 JSON 数组，容忍代码块包裹和前后废话。"""
    if not text:
        raise LlmError("模型输出为空")
    cleaned = re.sub(r"```(?:json)?", "", text).replace("```", "").strip()
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start == -1 or end == -1 or end < start:
        raise LlmError("输出里没有 JSON 数组")
    try:
        data = json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError as exc:
        raise LlmError(f"JSON 解析失败: {exc}") from None
    if not isinstance(data, list):
        raise LlmError("输出不是数组")
    return data


@dataclass
class TranslateResult:
    items: list = field(default_factory=list)   # [(校对后原文, 中文译文)]
    failed: list = field(default_factory=list)  # 放弃的索引
    batches: int = 0
    skipped_batches: int = 0
    error: str = ""


class LlmClient:
    def __init__(self, base_url, model, api_key="lm-studio", timeout=180, temperature=0.2,
                 max_tokens=0):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.temperature = temperature
        self.max_tokens = max_tokens

    def chat(self, messages):
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": False,
        }
        if self.max_tokens:
            payload["max_tokens"] = self.max_tokens
        raw = _request(self.base_url + "/chat/completions", payload,
                       api_key=self.api_key, timeout=self.timeout)
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            raise LlmError("响应不是合法 JSON") from None
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise LlmError(f"响应结构异常: {str(data)[:200]}") from None
        return content or ""


def _normalize_batch(batch, raw_items):
    """把模型输出对齐回输入顺序，返回 {i: (t, z)}。"""
    by_index = {}
    for pos, item in enumerate(raw_items):
        if isinstance(item, dict):
            index = item.get("i", item.get("index"))
            try:
                index = int(index)
            except (TypeError, ValueError):
                index = batch[pos][0] if pos < len(batch) else None
            if index is None:
                continue
            text = str(item.get("t", item.get("text", "")) or "").strip()
            trans = str(item.get("z", item.get("translation", "")) or "").strip()
            by_index[index] = (text, trans)
        elif isinstance(item, str) and pos < len(batch):
            by_index[batch[pos][0]] = (item.strip(), "")
    return by_index


def polish_and_translate(client: LlmClient, texts, target="zh", batch_size=20, retries=2,
                         progress=None, cancel=None, skip_cjk=False, polish=True,
                         translate=True):
    """分批校对 + 翻译。

    texts: 原始文本列表
    skip_cjk: 整批都是中文时跳过模型（省时间，但也就没有校对）
    polish:   False = 不改原文（只翻译）
    translate:False = 不产出译文（只校对）
    返回 TranslateResult，items 与 texts 等长；失败的条目保留原文、译文为空。
    """
    result = TranslateResult(items=[(t, "") for t in texts])
    total = len(texts)
    done = 0
    system_prompt = build_system_prompt(polish=polish, translate=translate)

    for start in range(0, total, batch_size):
        if cancel is not None and cancel():
            break
        chunk = list(enumerate(texts[start:start + batch_size], start=start))
        result.batches += 1

        # 只有显式要求时才跳过中文批次
        if skip_cjk and all(is_cjk_text(t) for _, t in chunk if t.strip()):
            for index, text in chunk:
                result.items[index] = (text, text if translate else "")
            result.skipped_batches += 1
            done += len(chunk)
            if progress:
                progress(done, total)
            continue

        payload = [{"i": i, "t": t} for i, t in chunk]
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ]

        by_index = {}
        last_error = ""
        for attempt in range(retries + 1):
            if cancel is not None and cancel():
                break
            try:
                raw = client.chat(messages)
            except LlmError as exc:
                last_error = str(exc)          # 网络/接口错误：原样重试
                continue
            try:
                by_index = _normalize_batch(chunk, extract_json_array(raw))
            except LlmError as exc:
                last_error = str(exc)
                messages = messages[:2] + [
                    {"role": "assistant", "content": raw[:2000]},
                    {"role": "user", "content": "上一条输出不是合法的 JSON 数组。"
                                                "请重新输出，只包含 JSON 数组本身，不要任何解释。"},
                ]
                continue
            missing = [i for i, _ in chunk if i not in by_index or not by_index[i][0]]
            if not missing:
                last_error = ""
                break
            last_error = f"缺少或为空: {missing[:10]}"
            messages = messages[:2] + [
                {"role": "assistant", "content": raw[:2000]},
                {"role": "user", "content": f"上一条输出有问题（{last_error}）。"
                                            f"请重新输出完整 JSON 数组，必须包含全部 {len(chunk)} 条，"
                                            f"序号从 {chunk[0][0]} 到 {chunk[-1][0]}。"},
            ]

        for index, text in chunk:
            if index in by_index and by_index[index][0]:
                fixed, trans = by_index[index]
                if not polish:
                    fixed = text                    # 不校对：原文照抄
                if not translate:
                    trans = ""                      # 不翻译：不要译文
                elif not trans:
                    trans = fixed if is_cjk_text(fixed) else ""
                result.items[index] = (fixed, trans)
            else:
                result.items[index] = (text, text if (translate and is_cjk_text(text)) else "")
                result.failed.append(index)

        if last_error:
            result.error = last_error
        done += len(chunk)
        if progress:
            progress(done, total)

    return result


def build_client(backend, model=None, timeout=180, temperature=0.2, max_tokens=0):
    """backend: discover_backends 的元素，或 {"base_url": ...}。"""
    base_url = backend["base_url"] if isinstance(backend, dict) else str(backend)
    api_key = backend.get("api_key", "") if isinstance(backend, dict) else ""
    if not model:
        models = backend.get("models") if isinstance(backend, dict) else None
        model = models[0] if models else ""
    if not model:
        raise LlmError("没有可用模型")
    return LlmClient(base_url, model, api_key=api_key or "lm-studio",
                     timeout=timeout, temperature=temperature, max_tokens=max_tokens)
