"""OpenAI 兼容接口（含 One-API/New-API、vLLM、LM Studio、Ollama）模型列表探测。"""
from __future__ import annotations

from urllib.parse import urlparse, urlunparse
from typing import Any

import httpx

from sim import llm as LLM


def normalize_base_url(base: str | None, port: str | int | None = None) -> str:
    """规范化用户填写的 API 地址与可选端口，去掉误粘贴的 /chat/completions 后缀。"""
    raw = (base or "").strip()
    if not raw:
        raw = LLM._base().strip()
    if not raw:
        return ""
    if "://" not in raw:
        scheme = "http://" if raw.startswith(("localhost", "127.", "0.0.0.0", "192.168.", "10.")) else "https://"
        raw = scheme + raw
    raw = raw.rstrip("/")
    for suffix in ("/chat/completions", "/completions", "/models"):
        if raw.lower().endswith(suffix):
            raw = raw[: -len(suffix)].rstrip("/")

    p_str = str(port).strip() if port is not None else ""
    if p_str:
        if not p_str.isdigit() or not (1 <= int(p_str) <= 65535):
            raise ValueError("端口号必须是 1–65535 之间的数字")
        parsed = urlparse(raw)
        if not parsed.hostname:
            raise ValueError("请先填写有效的 API 地址")
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        auth = ""
        if parsed.username:
            auth = parsed.username + (f":{parsed.password}" if parsed.password else "") + "@"
        netloc = f"{auth}{host}:{int(p_str)}"
        raw = urlunparse((parsed.scheme, netloc, parsed.path.rstrip("/"), "", "", "")).rstrip("/")
    return raw


def _extract_model_ids(payload: Any) -> list[str]:
    ids: list[str] = []
    if isinstance(payload, dict):
        items = payload.get("data")
        if not isinstance(items, list):
            items = payload.get("models")
    elif isinstance(payload, list):
        items = payload
    else:
        items = []

    if isinstance(items, list):
        for item in items:
            if isinstance(item, str) and item.strip():
                ids.append(item.strip())
            elif isinstance(item, dict):
                mid = item.get("id") or item.get("name") or item.get("model")
                if isinstance(mid, str) and mid.strip():
                    ids.append(mid.strip())

    # 去重并按名称排序
    return sorted(dict.fromkeys(ids), key=lambda s: s.lower())


def fetch_models(base: str | None = None, port: str | int | None = None, key: str | None = None) -> dict[str, Any]:
    """向给定 API 地址（及可选端口/Key）请求可用模型列表。"""
    try:
        norm_base = normalize_base_url(base, port)
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "models": []}
    if not norm_base:
        return {"ok": False, "error": "请先填写 API URL", "models": []}

    api_key = (key or "").strip()
    if not api_key:
        # 未重新输入 Key 时，若地址与当前已保存地址一致则复用本地已保存的 Key
        saved_base = LLM._base().rstrip("/")
        if norm_base.rstrip("/") in (saved_base, saved_base + "/v1") or saved_base == norm_base.rstrip("/") + "/v1":
            api_key = (LLM.OVERRIDE_KEY or LLM._key_default(saved_base)).strip()
        else:
            api_key = LLM._key_default(norm_base).strip()

    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    candidates = [f"{norm_base}/models"]
    parsed = urlparse(norm_base)
    if not parsed.path.rstrip("/").endswith("/v1"):
        candidates.append(f"{norm_base}/v1/models")
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
    if origin and f"{origin}/api/tags" not in candidates:
        candidates.append(f"{origin}/api/tags")

    last_err = ""
    with httpx.Client(timeout=12.0, follow_redirects=True) as client:
        for url in candidates:
            try:
                resp = client.get(url, headers=headers)
            except httpx.TimeoutException:
                last_err = "请求超时，请检查网络、API 地址或端口是否正确"
                continue
            except httpx.HTTPError as exc:
                last_err = f"无法连接到接口：{exc}"
                continue

            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError:
                    last_err = f"接口返回非 JSON 内容（{url}）"
                    continue
                models = _extract_model_ids(data)
                if models:
                    return {
                        "ok": True,
                        "models": models,
                        "count": len(models),
                        "endpoint": url,
                        "normalized_base": norm_base,
                    }
                last_err = "接口返回成功，但模型列表为空"
            elif resp.status_code in (401, 403):
                return {
                    "ok": False,
                    "error": f"鉴权失败（HTTP {resp.status_code}），请检查 API Key 是否正确或已过期",
                    "models": [],
                    "normalized_base": norm_base,
                }
            else:
                last_err = f"HTTP {resp.status_code}: {resp.text[:160]}"

    return {
        "ok": False,
        "error": last_err or "未能获取到模型列表，请检查 API 地址、端口与 Key",
        "models": [],
        "normalized_base": norm_base,
    }
