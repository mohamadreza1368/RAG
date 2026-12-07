"""
کلاینت مستقل LLM برای ماژول ارزیابی — سازگار با vLLM (OpenAI-compatible) و Ollama

عمداً از web/app/config.py مستقل است: آن ماژول هنگام import اعتبارسنجی
JWT_SECRET_KEY انجام می‌دهد و برای یک CLI ارزیابی نامناسب است.
تنظیمات از همان متغیرهای محیطی پروژه خوانده می‌شوند:
  LLM_PROVIDER  (vllm | ollama، پیش‌فرض vllm)
  VLLM_BASE_URL (پیش‌فرض http://127.0.0.1:8005)
  VLLM_API_KEY
  OLLAMA_BASE_URL (پیش‌فرض http://127.0.0.1:11434)
  DEFAULT_MODEL
"""

import json
import logging
import os
from typing import Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = httpx.Timeout(connect=15.0, read=300.0, write=60.0, pool=30.0)


class LLMError(RuntimeError):
    """خطای قابل‌درک سرویس LLM (ارتباط، پاسخ نامعتبر، یا مدل ناموجود)"""


class EvalLLMClient:
    """کلاینت ساده‌ی همگام برای تولید سوال و داوری ارزیابی"""

    def __init__(
        self,
        provider: Optional[str] = None,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        timeout: httpx.Timeout = DEFAULT_TIMEOUT,
    ):
        self.provider = (provider or os.getenv("LLM_PROVIDER", "vllm")).lower().strip()
        if self.provider == "openai":
            self.provider = "vllm"  # vLLM و OpenAI-compatible یک پروتکل‌اند

        if base_url:
            self.base_url = base_url.rstrip("/")
        elif self.provider == "ollama":
            self.base_url = (os.getenv("OLLAMA_BASE_URL") or "http://127.0.0.1:11434").rstrip("/")
        else:
            raw = os.getenv("VLLM_BASE_URL") or os.getenv("LLM_BASE_URL") or "http://127.0.0.1:8005"
            self.base_url = raw if raw.startswith(("http://", "https://")) else f"http://{raw}"

        self.api_key = api_key or os.getenv("VLLM_API_KEY", "")
        self.model = model
        self.timeout = timeout
        self._resolved_model: Optional[str] = None

    # -------------------------------------------------------------
    # کشف مدل
    # -------------------------------------------------------------
    def list_models(self) -> List[str]:
        """فهرست مدل‌های موجود روی سرویس"""
        if self.provider == "ollama":
            resp = self._request("GET", "/api/tags")
            models = [m.get("name") for m in resp.json().get("models", []) if m.get("name")]
            return models
        resp = self._request("GET", "/v1/models")
        data = resp.json()
        return [m.get("id") for m in data.get("data", []) if m.get("id")]

    def resolve_model(self) -> str:
        """تعیین مدل فعال: صریح → DEFAULT_MODEL → اولین مدل سرویس"""
        if self._resolved_model:
            return self._resolved_model

        candidate = (self.model or os.getenv("DEFAULT_MODEL") or "").strip()
        if candidate and candidate.lower() != "default":
            self._resolved_model = candidate
            return candidate

        try:
            models = self.list_models()
            if models:
                self._resolved_model = models[0]
                logger.info("مدل پیش‌فرض LLM از سرویس کشف شد: %s", models[0])
                return self._resolved_model
        except LLMError as exc:
            logger.warning("کشف مدل ناموفق بود: %s", exc)

        raise LLMError(
            f"مدل LLM تعیین نشد. سرویس در {self.base_url} در دسترس نیست یا مدلی اعلام نشده. "
            "متغیر DEFAULT_MODEL را تنظیم کنید یا با --model مدل را مشخص کنید."
        )

    # -------------------------------------------------------------
    # فراخوانی
    # -------------------------------------------------------------
    def complete(
        self,
        messages: List[Dict[str, str]],
        temperature: float = 0.4,
        max_tokens: int = 2048,
        model: Optional[str] = None,
    ) -> str:
        """درخواست تک‌مرحله‌ای chat completion و بازگرداندن متن پاسخ"""
        active_model = model or self.resolve_model()

        if self.provider == "ollama":
            payload = {"model": active_model, "messages": messages, "stream": False, "options": {"temperature": temperature}}
            resp = self._request("POST", "/api/chat", payload)
            body = resp.json()
            content = (body.get("message") or {}).get("content", "")
            if not content:
                raise LLMError(f"پاسخ خالی از Ollama: {str(body)[:300]}")
            return content

        payload = {
            "model": active_model,
            "messages": messages,
            "stream": False,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        resp = self._request("POST", "/v1/chat/completions", payload)
        body = resp.json()
        choices = body.get("choices") or []
        if not choices:
            raise LLMError(f"پاسخ نامعتبر از vLLM: {str(body)[:300]}")
        content = (choices[0].get("message") or {}).get("content", "")
        if not content:
            raise LLMError("مدل محتوایی تولید نکرد (احتمالاً سقف توکن تمام شده).")
        return content

    def health_check(self) -> bool:
        """بررسی در دسترس بودن سرویس بدون مصرف توکن"""
        try:
            self.list_models()
            return True
        except LLMError:
            return False

    # -------------------------------------------------------------
    # پیاده‌سازی داخلی
    # -------------------------------------------------------------
    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _request(self, method: str, path: str, payload: Optional[dict] = None) -> httpx.Response:
        url = f"{self.base_url}{path}"
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.request(method, url, json=payload, headers=self._headers())
        except httpx.ConnectError as exc:
            raise LLMError(
                f"ارتباط با سرویس LLM در {self.base_url} برقرار نشد ({exc.__class__.__name__}). "
                "مطمئن شوید vLLM/Ollama در حال اجراست یا --llm-url را اصلاح کنید."
            ) from exc
        except httpx.TimeoutException as exc:
            raise LLMError(f"زمان انتظار پاسخ از {self.base_url} تمام شد.") from exc
        except Exception as exc:
            raise LLMError(f"خطای غیرمنتظره در ارتباط با LLM: {exc}") from exc

        if resp.status_code != 200:
            raise LLMError(f"سرویس LLM خطای {resp.status_code} برگرداند: {resp.text[:300]}")
        return resp