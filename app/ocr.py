from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .datalab import DatalabClient
from .protocol import BadRequest, ProviderError
from .provider import ChatClient
from .resolve import as_runtime_config
from .runtime_config import RuntimeConfig
from .scrub import scrub

_logger = logging.getLogger(__name__)

INVOICE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "invoice_number": {"type": ["string", "null"]},
        "invoice_date": {
            "type": ["string", "null"],
            "description": "YYYY-MM-DD",
        },
        "due_date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
        "currency": {"type": ["string", "null"], "description": "ISO 4217"},
        "supplier": {
            "type": "object",
            "properties": {
                "name": {"type": ["string", "null"]},
                "vat": {"type": ["string", "null"]},
                "address": {"type": ["string", "null"]},
                "email": {"type": ["string", "null"]},
                "phone": {"type": ["string", "null"]},
                "website": {"type": ["string", "null"]},
            },
        },
        "client": {
            "type": "object",
            "properties": {
                "name": {"type": ["string", "null"]},
                "vat": {"type": ["string", "null"]},
                "address": {"type": ["string", "null"]},
                "email": {"type": ["string", "null"]},
                "phone": {"type": ["string", "null"]},
            },
        },
        "subtotal": {"type": ["number", "null"]},
        "tax_total": {"type": ["number", "null"]},
        "total": {"type": ["number", "null"]},
        "payment_reference": {"type": ["string", "null"]},
        "iban": {"type": ["string", "null"]},
        "swift": {"type": ["string", "null"]},
        "purchase_order": {"type": ["string", "null"]},
        "notes": {"type": ["string", "null"]},
        "invoice_lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "description": {"type": ["string", "null"]},
                    "product_code": {"type": ["string", "null"]},
                    "quantity": {"type": ["number", "null"]},
                    "unit": {"type": ["string", "null"]},
                    "unit_price": {"type": ["number", "null"]},
                    "discount": {"type": ["number", "null"]},
                    "tax_rate": {"type": ["number", "null"]},
                    "subtotal": {"type": ["number", "null"]},
                    "total": {"type": ["number", "null"]},
                },
            },
        },
        "extra_fields": {
            "type": "object",
            "description": "OCR'da bulunan diğer belge alanları; anahtar-değer.",
            "additionalProperties": True,
        },
    },
}

INVOICE_SYSTEM_PROMPT = """
Sen bir fatura veri çıkarım motorusun. Sana verilen OCR metnini kullanarak
faturayı yapılandırılmış JSON'a çevir. Yalnızca geçerli JSON döndür.

Kurallar:
- OCR metninde olmayan bilgiyi uydurma; bilinmeyen alanları null bırak.
- Belgeyi düzenleyen/kesen taraf `supplier`, belgeyi alan taraf `client` olur.
  (Satın alma faturasında supplier satıcıdır; satış faturasında client alıcıdır.)
- Tarihleri YYYY-MM-DD, para tutarlarını ondalık nokta ile sayı, para birimini
  ISO 4217 kodu (TRY, USD, EUR) olarak ver.
- Tüm fatura satırlarını `invoice_lines` altında çıkar. Her satırda açıklama,
  miktar, birim fiyat, varsa iskonto, KDV oranı, ara toplam ve toplam olsun.
- KDV oranını yüzde sayısı olarak ver (ör. 20, 10, 1). Farklı satır vergileri
  varsa satır bazında belirt.
- Fatura numarası, tarih, vade, ödeme referansı, IBAN, SWIFT, satıcı/alıcı
  bilgileri ve toplamları bul.
- OCR'da bulunan fakat şemada açıkça yer almayan alanları `extra_fields`
  nesnesine koy.
- JSON dışında açıklama, markdown veya kod bloğu yazma.

JSON şeması:
""".strip()


def _strip_json_fences(text: str) -> str:
    value = text.strip()
    if value.startswith("```"):
        value = re.sub(r"^```(?:json)?\s*", "", value, flags=re.IGNORECASE)
        value = re.sub(r"\s*```$", "", value)
    return value.strip()


def _number(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(" ", "")
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", ".")
    text = re.sub(r"[^0-9.\-]", "", text)
    try:
        return float(text)
    except ValueError:
        return default


def _selected(value: Any) -> dict[str, Any]:
    return {"selected_value": {"content": value}, "candidates": []}


def _detect_file(data: bytes) -> tuple[str, str]:
    if data.startswith(b"%PDF"):
        return "application/pdf", ".pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff", ".tiff"
    return "application/pdf", ".pdf"


class InMemoryJobStore(dict[str, dict[str, Any]]):
    """OCR job state; shared by every runtime bundle so a swap loses no job."""


class OCRService:
    """Invoice OCR + DeepSeek structured extraction.

    The public surface follows Odoo's ``iap_extract`` protocol so Odoo can use
    ``iap_extract_endpoint = http://myodoo-ai-gateway:8000``.
    """

    def __init__(
        self,
        config: RuntimeConfig | Settings,
        chat: ChatClient,
        *,
        extract_chat: ChatClient | None = None,
        jobs: InMemoryJobStore | None = None,
    ) -> None:
        self.config = as_runtime_config(config)
        self.chat = chat
        self._extract_chat = extract_chat
        engine = self.config.connection("ocr.engine")
        params = self.config.ocr_engine_params()
        key = engine.api_key
        self.datalab = DatalabClient(
            base_url=engine.base_url or "",
            api_key=key.get_secret_value() if key else None,
            mode=params.mode,
            timeout=params.timeout_seconds,
            poll_interval=params.poll_interval_seconds,
            connect_timeout=self.config.globals.connect_timeout_seconds,
        )
        self.jobs: InMemoryJobStore = jobs if jobs is not None else InMemoryJobStore()
        self.tasks: set[asyncio.Task[Any]] = set()
        self._webhook_client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.config.globals.ocr_webhook_timeout_seconds),
            follow_redirects=False,
        )

    @property
    def extract_chat(self) -> ChatClient:
        return self._extract_chat if self._extract_chat is not None else self.chat

    async def close(self) -> None:
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.datalab.close()
        await self._webhook_client.aclose()

    async def parse(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.config.routes["ocr.engine"].enabled:
            raise ProviderError("OCR bu gateway'de etkin değil.")
        documents = params.get("documents") or []
        if not isinstance(documents, list) or not documents:
            raise BadRequest("OCR parse isteğinde documents listesi zorunludur.")
        if len(documents) > 5:
            raise BadRequest("Tek OCR isteğinde en fazla 5 belge işlenebilir.")

        token = uuid.uuid4().hex
        webhook_url = params.get("webhook_url")
        self.jobs[token] = {
            "status": "processing",
            "created": time.time(),
            "result": None,
            "error": None,
            "webhook_url": webhook_url if isinstance(webhook_url, str) else None,
        }
        task = asyncio.create_task(self._process(token, documents))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        _logger.info(
            "OCR parse alındı: token=%s documents=%d mode=%s",
            token,
            len(documents),
            self.config.ocr_engine_params().mode,
        )
        return {"status": "success", "document_token": token}

    async def get_result(self, params: dict[str, Any]) -> dict[str, Any]:
        token = params.get("document_token")
        job = self.jobs.get(str(token)) if token else None
        if not job:
            return {"status": "error_document_not_found"}
        if job["status"] == "processing":
            return {"status": "processing"}
        if job["status"] == "error":
            return {
                "status": "error_internal",
                "error": job.get("error") or "OCR işlemi başarısız.",
            }
        return {"status": "success", "results": [job["result"]]}

    async def validate(self, params: dict[str, Any]) -> dict[str, Any]:
        # Odoo only uses this as a feedback signal to the remote extraction
        # provider.  The local gateway has no remote training feedback loop.
        return {"status": "success"}

    async def _process(self, token: str, documents: list[Any]) -> None:
        job = self.jobs[token]
        try:
            text_chunks: list[str] = []
            for raw_document in documents:
                if not isinstance(raw_document, str) or not raw_document:
                    continue
                try:
                    raw = base64.b64decode(raw_document, validate=False)
                except (ValueError, TypeError) as exc:
                    raise BadRequest("OCR belgesi geçerli base64 değil.") from exc
                mimetype, extension = _detect_file(raw)
                ocr = await self.datalab.convert(
                    raw,
                    filename=f"document{extension}",
                    mimetype=mimetype,
                )
                text_chunks.append(str(ocr["text"]))
                _logger.info(
                    "Datalab OCR tamamlandı: token=%s page_count=%s cost=%s",
                    token,
                    ocr.get("page_count"),
                    ocr.get("cost"),
                )
            if not text_chunks:
                raise BadRequest("OCR için işlenebilir belge bulunamadı.")
            ocr_text = "\n\n--- BELGE SINIRI ---\n\n".join(text_chunks)
            extracted = await self._extract_invoice(ocr_text)
            job["result"] = self._to_odoo_result(extracted, ocr_text)
            job["status"] = "success"
            _logger.info("OCR + DeepSeek çıkarımı tamamlandı: token=%s", token)
        except Exception as exc:  # noqa: BLE001 - job must retain the error
            job["status"] = "error"
            job["error"] = scrub(str(exc))[:1000]
            _logger.exception("OCR işlemi başarısız: token=%s", token)
        await self._notify_odoo(token)

    def _webhook_target(self, token: str) -> str | None:
        """Build Odoo's completion webhook URL for this job.

        Odoo sends ``webhook_url`` (for example
        ``https://myodoo.voslo.co/account_invoice_extract/request_done``) in
        the parse request.  Its controller expects the document token as the
        last path segment.  Only Odoo's own request_done routes are accepted,
        so the gateway cannot be used as a generic SSRF proxy.
        """
        if not self.config.globals.ocr_webhook_enabled:
            return None
        job = self.jobs.get(token) or {}
        raw = job.get("webhook_url")
        if not isinstance(raw, str) or not raw.strip():
            return None
        parts = urlsplit(raw.strip())
        path = parts.path.rstrip("/")
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            _logger.warning("OCR webhook URL geçersiz: token=%s", token)
            return None
        if not path.endswith("/request_done"):
            _logger.warning("OCR webhook yolu desteklenmiyor: %s", path)
            return None
        # Odoo derives this URL from web.base.url, which is the public HTTPS
        # address.  The gateway has no public egress; when an internal base is
        # configured, keep Odoo's path but call the internal Odoo service.
        internal_base = self.config.globals.odoo_webhook_base_url
        if internal_base:
            internal = urlsplit(internal_base.strip())
            if internal.scheme not in {"http", "https"} or not internal.netloc:
                _logger.warning("ODOO_WEBHOOK_BASE_URL geçersiz.")
            else:
                prefix = internal.path.rstrip("/")
                return f"{internal.scheme}://{internal.netloc}{prefix}{path}/{token}"
        return f"{raw.strip().rstrip('/')}/{token}"

    async def _notify_odoo(self, token: str) -> None:
        target = self._webhook_target(token)
        if not target:
            return
        try:
            response = await self._webhook_client.post(target)
        except httpx.HTTPError as exc:
            _logger.warning(
                "OCR tamamlandı ancak Odoo webhook çağrısı başarısız: "
                "token=%s hata=%s",
                token,
                type(exc).__name__,
            )
            return
        if response.status_code >= 400:
            _logger.warning(
                "OCR tamamlandı ancak Odoo webhook %s döndürdü: token=%s",
                response.status_code,
                token,
            )
            return
        _logger.info("Odoo OCR webhook bildirimi gönderildi: token=%s", token)

    async def _extract_invoice(self, ocr_text: str) -> dict[str, Any]:
        system = (
            INVOICE_SYSTEM_PROMPT
            + "\n"
            + json.dumps(INVOICE_SCHEMA, ensure_ascii=False)
        )
        payload = {
            "model": self.config.routes["ocr.extract.invoice"].model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": "OCR METNİ:\n\n" + ocr_text},
            ],
            "temperature": 0,
            "max_tokens": max(1024, self.config.invoice_params().max_tokens),
            "response_format": {"type": "json_object"},
        }
        response = await self.extract_chat.chat_completion(
            payload,
            timeout=self.config.globals.request_timeout_seconds,
        )
        choices = response.get("choices") or []
        if not choices:
            raise ProviderError("DeepSeek fatura çıkarımı boş yanıt döndürdü.")
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, list):
            content = "\n".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict)
            )
        if not content:
            raise ProviderError("DeepSeek fatura çıkarımı metin döndürmedi.")
        try:
            data = json.loads(_strip_json_fences(str(content)))
        except json.JSONDecodeError as exc:
            raise ProviderError(
                "DeepSeek fatura çıkarımı geçerli JSON döndürmedi."
            ) from exc
        if not isinstance(data, dict):
            raise ProviderError("DeepSeek fatura çıkarımı JSON nesnesi değil.")
        return data

    @staticmethod
    def _to_odoo_result(data: dict[str, Any], ocr_text: str) -> dict[str, Any]:
        supplier = data.get("supplier") if isinstance(data.get("supplier"), dict) else {}
        client = data.get("client") if isinstance(data.get("client"), dict) else {}
        raw_lines = data.get("invoice_lines") or []
        lines: list[dict[str, Any]] = []
        if isinstance(raw_lines, list):
            for line in raw_lines:
                if not isinstance(line, dict):
                    continue
                tax_rate = line.get("tax_rate")
                taxes: list[float] = []
                if isinstance(tax_rate, list):
                    taxes = [_number(value) for value in tax_rate if value is not None]
                elif tax_rate is not None:
                    taxes = [_number(tax_rate)]
                lines.append(
                    {
                        "description": str(line.get("description") or ""),
                        "product_code": line.get("product_code") or "",
                        "quantity": _number(line.get("quantity"), 1.0),
                        "unit": line.get("unit") or "",
                        "unit_price": _number(line.get("unit_price")),
                        "discount": _number(line.get("discount")),
                        "taxes": taxes,
                        "subtotal": _number(line.get("subtotal")),
                        "total": _number(line.get("total")),
                    }
                )

        result = {
            "supplier": _selected(supplier.get("name") or ""),
            "client": _selected(client.get("name") or ""),
            "invoice_id": _selected(data.get("invoice_number") or ""),
            "date": _selected(data.get("invoice_date") or ""),
            "due_date": _selected(data.get("due_date") or ""),
            "total": _selected(_number(data.get("total"))),
            "subtotal": _selected(_number(data.get("subtotal"))),
            "total_tax_amount": _selected(_number(data.get("tax_total"))),
            "currency": _selected(data.get("currency") or ""),
            "VAT_Number": _selected(supplier.get("vat") or client.get("vat") or ""),
            "payment_ref": _selected(data.get("payment_reference") or ""),
            "iban": _selected(data.get("iban") or ""),
            "SWIFT_code": _selected(
                json.dumps(
                    {"bic": data.get("swift")} if data.get("swift") else {},
                    ensure_ascii=False,
                )
            ),
            "invoice_lines": lines,
            "full_text_annotation": ocr_text,
            # Kept as an extra key for auditing; Odoo ignores unknown OCR keys.
            "extraction": data,
        }
        return result
