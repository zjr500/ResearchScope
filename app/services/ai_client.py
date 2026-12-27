import base64
import hashlib
import json
import math
import re
from http import HTTPStatus
from pathlib import Path
from typing import Any, Iterator

import dashscope
from openai import OpenAI

from app.config import settings


def strip_reasoning_tags(text: str) -> str:
    """移除部分推理模型可能输出的 <think>...</think> 标签内容。"""
    if not text:
        return ""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    return cleaned.strip()


def parse_json_from_text(text: str, default: Any = None) -> Any:
    """从大模型输出中稳健解析 JSON（兼容 ```json 代码块与前后说明文字）。"""
    cleaned = strip_reasoning_tags(text)
    if not cleaned:
        return default

    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, flags=re.IGNORECASE)
    candidates = [fence_match.group(1).strip()] if fence_match else []
    candidates.append(cleaned)

    brace_start = cleaned.find("{")
    brace_end = cleaned.rfind("}")
    if brace_start != -1 and brace_end != -1 and brace_end > brace_start:
        candidates.append(cleaned[brace_start : brace_end + 1])

    bracket_start = cleaned.find("[")
    bracket_end = cleaned.rfind("]")
    if bracket_start != -1 and bracket_end != -1 and bracket_end > bracket_start:
        candidates.append(cleaned[bracket_start : bracket_end + 1])

    for cand in candidates:
        try:
            return json.loads(cand)
        except Exception:
            continue
    return default


def encode_image_to_data_url(image_path: str | Path) -> str:
    path = Path(image_path)
    suffix = path.suffix.lower().lstrip(".") or "png"
    mime = "image/jpeg" if suffix in {"jpg", "jpeg"} else f"image/{suffix}"
    b64 = base64.b64encode(path.read_bytes()).decode("utf-8")
    return f"data:{mime};base64,{b64}"


def local_fallback_embedding(text: str, dim: int = 256) -> list[float]:
    """当未填写 DASHSCOPE_API_KEY 时使用的本地确定性字符/词元哈希向量，保证离线可检索调试。"""
    vec = [0.0] * dim
    normalized = (text or "").lower().strip()
    if not normalized:
        return vec

    # 提取英文词元 + 中文单字与双字 n-gram
    tokens = re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]", normalized)
    cjk_chars = re.findall(r"[\u4e00-\u9fff]", normalized)
    bigrams = [cjk_chars[i] + cjk_chars[i + 1] for i in range(len(cjk_chars) - 1)]
    all_features = tokens + bigrams

    if not all_features:
        all_features = [normalized[:32]]

    for feat in all_features:
        digest = hashlib.md5(feat.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:2], "little") % dim
        sign = 1.0 if (digest[2] % 2 == 0) else -1.0
        vec[idx] += sign

    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 1e-9:
        vec = [round(v / norm, 6) for v in vec]
    return vec


class ResearchAIClient:
    """统一封装多模态版面分析(VLM)、文本推理抽取/问答(LLM)与文本向量化(Embedding)接口，支持每用户独立 API Key 上下文。"""

    def _get_openai_client(self) -> OpenAI:
        api_key = settings.get_effective_api_key()
        if not api_key:
            raise RuntimeError("尚未填写个人 API Key，请在右上角「个人 API 密钥」中输入你自己的 Key。")
        return OpenAI(
            api_key=api_key,
            base_url=settings.get_effective_openai_base_url(),
        )

    @property
    def is_configured(self) -> bool:
        return settings.has_api_key

    def call_vlm_with_image(
        self,
        prompt: str,
        image_path_or_url: str | Path,
        system_prompt: str | None = None,
        temperature: float = 0.1,
    ) -> str:
        """
        调用多模态模型（默认 deepseek-v4.1-flash-1017）进行论文页面版面分析与主图/图表解读。
        严格采用 OpenAI 兼容 image_url + text 消息格式。
        """
        client = self._get_openai_client()
        str_target = str(image_path_or_url)
        if str_target.startswith(("http://", "https://", "data:image/")):
            image_url = str_target
        else:
            image_url = encode_image_to_data_url(str_target)

        messages: list[dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})

        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": image_url}},
                    {"type": "text", "text": prompt},
                ],
            }
        )

        completion = client.chat.completions.create(
            model=settings.get_effective_vlm_model(),
            messages=messages,
            temperature=temperature,
        )
        return strip_reasoning_tags(completion.choices[0].message.content or "")

    def call_llm_chat(
        self,
        user_prompt: str,
        system_prompt: str = "你是一位严谨的科研文献分析助手，所有结论必须忠实于提供的论文原文证据。",
        temperature: float = 0.2,
    ) -> str:
        """
        调用语言模型（默认 deepseek-v4.1-flash-1017）执行统一语义字段抽取、单篇问答与跨论文对比分析。
        """
        client = self._get_openai_client()
        completion = client.chat.completions.create(
            model=settings.get_effective_llm_model(),
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=temperature,
        )
        return strip_reasoning_tags(completion.choices[0].message.content or "")

    def call_llm_chat_stream(
        self,
        user_prompt: str,
        system_prompt: str = "你是一位严谨的科研文献分析助手，所有结论必须忠实于提供的论文原文证据。",
        temperature: float = 0.2,
    ) -> Iterator[str]:
        """流式调用语言模型，逐块 yield 干净的正文增量（自动过滤 <think>...</think> 推理标签）。"""
        client = self._get_openai_client()
        stream = client.chat.completions.create(
            model=settings.get_effective_llm_model(),
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=temperature,
            stream=True,
        )
        in_think = False
        pending = ""
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            piece = getattr(delta, "content", None) or ""
            if not piece:
                continue
            pending += piece
            while pending:
                if in_think:
                    end_idx = pending.find("</think>")
                    if end_idx == -1:
                        pending = pending[-10:]
                        break
                    pending = pending[end_idx + len("</think>") :]
                    in_think = False
                    continue
                start_idx = pending.find("<think>")
                if start_idx != -1:
                    if start_idx > 0:
                        yield pending[:start_idx]
                    pending = pending[start_idx + len("<think>") :]
                    in_think = True
                    continue
                safe_len = len(pending)
                for k in range(1, min(len("<think>"), len(pending)) + 1):
                    if "<think>".startswith(pending[-k:]):
                        safe_len = len(pending) - k
                        break
                if safe_len > 0:
                    yield pending[:safe_len]
                    pending = pending[safe_len:]
                break
        if pending and not in_think:
            yield pending

    def embed_texts(self, texts: list[str], batch_size: int = 10) -> tuple[list[list[float]], str]:
        """
        调用 dashscope.TextEmbedding.call (默认 qwen3.7-text-embedding) 生成语义向量。
        优先使用当前用户请求上下文中自带的个人 API Key；未填写时自动降级为本地 n-gram 向量。
        """
        model_name = settings.get_effective_embedding_model()
        if not texts:
            return [], model_name

        sanitized = [(t.strip()[:2000] if t and t.strip() else " ") for t in texts]
        api_key = settings.get_effective_api_key()
        if not api_key:
            return [local_fallback_embedding(t) for t in sanitized], "local-ngram-fallback"

        dashscope.base_http_api_url = settings.get_effective_dashscope_url()
        all_vectors: list[list[float]] = []

        for start in range(0, len(sanitized), batch_size):
            batch = sanitized[start : start + batch_size]
            input_payload: str | list[str] = batch[0] if len(batch) == 1 else batch
            resp = dashscope.TextEmbedding.call(
                model=model_name,
                input=input_payload,
                api_key=api_key,
            )
            if resp.status_code != HTTPStatus.OK:
                raise RuntimeError(
                    f"DashScope Embedding 调用失败 (status={resp.status_code}, code={getattr(resp, 'code', '')}): "
                    f"{getattr(resp, 'message', '')}"
                )
            embeddings_raw = (resp.output or {}).get("embeddings", [])
            embeddings_sorted = sorted(embeddings_raw, key=lambda item: item.get("text_index", 0))
            for item in embeddings_sorted:
                all_vectors.append(item.get("embedding", []))

        return all_vectors, model_name


ai_client = ResearchAIClient()
