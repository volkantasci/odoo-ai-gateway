from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import uuid
from datetime import datetime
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

EXPENSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "description": {"type": ["string", "null"]},
        "date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
        "currency": {"type": ["string", "null"], "description": "ISO 4217"},
        "subtotal": {"type": ["number", "null"]},
        "tax_amount": {"type": ["number", "null"]},
        "tax_rate": {"type": ["number", "null"]},
        "total": {"type": ["number", "null"]},
        "vendor_name": {"type": ["string", "null"]},
        "vendor_vat": {"type": ["string", "null"]},
        "category_hint": {
            "type": ["string", "null"],
            "description": "meals, travel, accommodation, fuel, office, communication, other",
        },
        "payment_method": {"type": ["string", "null"]},
        "receipt_number": {"type": ["string", "null"]},
        "extra_fields": {"type": "object", "additionalProperties": True},
    },
}

EXPENSE_SYSTEM_PROMPT = """
Sen bir masraf fişi / perakende satış fişi veri çıkarım motorusun. Verilen OCR
metninden harcama bilgilerini yapılandırılmış JSON'a çevir. Yalnızca geçerli JSON döndür.

Kurallar:
- OCR metninde olmayan bilgiyi uydurma; bilinmeyen alanları null bırak.
- Tarihleri YYYY-MM-DD, tutarları ondalık nokta ile sayı, para birimini ISO 4217
  kodu (TRY, USD, EUR) olarak ver.
- KDV oranını yüzde sayısı olarak ver (ör. 20, 10, 1).
- Harcama kategorisi ipucunu (meals, travel, accommodation, fuel, office,
  communication, other) `category_hint` alanına yaz.
- JSON dışında açıklama, markdown veya kod bloğu yazma.

JSON şeması:
""".strip()

APPLICANT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "full_name": {"type": ["string", "null"]},
        "email": {"type": ["string", "null"]},
        "phone": {"type": ["string", "null"]},
        "mobile": {"type": ["string", "null"]},
        "linkedin": {"type": ["string", "null"]},
        "location": {"type": ["string", "null"]},
        "summary": {"type": ["string", "null"]},
        "experience_years": {"type": ["number", "null"]},
        "skills": {"type": "array", "items": {"type": "string"}},
        "languages": {"type": "array", "items": {"type": "string"}},
        "education": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "school": {"type": ["string", "null"]},
                    "degree": {"type": ["string", "null"]},
                    "field": {"type": ["string", "null"]},
                    "year": {"type": ["string", "null"]},
                },
            },
        },
        "work_experience": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "company": {"type": ["string", "null"]},
                    "role": {"type": ["string", "null"]},
                    "period": {"type": ["string", "null"]},
                    "highlights": {"type": ["string", "null"]},
                },
            },
        },
        "extra_fields": {"type": "object", "additionalProperties": True},
    },
}

APPLICANT_SYSTEM_PROMPT = """
Sen bir özgeçmiş (CV) veri çıkarım motorusun. Verilen OCR metninden aday
bilgilerini yapılandırılmış JSON'a çevir. Yalnızca geçerli JSON döndür.

Kurallar:
- OCR metninde olmayan bilgiyi uydurma; bilinmeyen alanları null veya boş liste bırak.
- Ad soyad, e-posta, telefon, LinkedIn, konum, özet, yetkinlikler, diller, eğitim
  ve iş deneyimini ilgili alanlara çıkar.
- JSON dışında açıklama, markdown veya kod bloğu yazma.

JSON şeması:
""".strip()

BANK_STATEMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "balance_start": {
            "type": ["number", "null"],
            "description": "Dönem başı bakiye",
        },
        "balance_end": {
            "type": ["number", "null"],
            "description": "Dönem sonu bakiye",
        },
        "date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
        "currency": {"type": ["string", "null"], "description": "ISO 4217"},
        "bank_name": {"type": ["string", "null"]},
        "account_number": {
            "type": ["string", "null"],
            "description": "IBAN veya hesap numarası",
        },
        "statement_lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
                    "amount": {
                        "type": ["number", "null"],
                        "description": "İşaretli tutar: giriş pozitif, çıkış negatif",
                    },
                    "description": {"type": ["string", "null"]},
                    "reference": {"type": ["string", "null"]},
                    "partner_name": {"type": ["string", "null"]},
                    "balance": {
                        "type": ["number", "null"],
                        "description": "Satır sonrası yürüyen bakiye",
                    },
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

BANK_STATEMENT_SYSTEM_PROMPT = """
Sen bir banka hesap ekstresi (banka ekstresi) veri çıkarım motorusun. Sana
verilen OCR metnini kullanarak ekstreyi yapılandırılmış JSON'a çevir. Yalnızca
geçerli JSON döndür.

Kurallar:
- OCR metninde olmayan bilgiyi uydurma; okunamayan veya boş alanları null bırak.
- Ekstre başlığından dönem başı bakiyeyi `balance_start`, dönem sonu bakiyeyi
  `balance_end`, ekstre tarihini `date`, para birimini `currency` alanlarına yaz.
  Banka adı `bank_name`, IBAN veya hesap numarası `account_number` olsun.
- Tarihleri YYYY-MM-DD, para tutarlarını ondalık nokta ile sayı, para birimini
  ISO 4217 kodu (TRY, USD, EUR) olarak ver.
- Tüm hareket satırlarını belgedeki sırayla `statement_lines` altında çıkar.
  Her satırda tarih (`date`), işaretli tutar (`amount`), açıklama (`description`),
  referans numarası (`reference`), varsa karşı taraf adı (`partner_name`) ve
  varsa satır sonrası bakiye (`balance`) olsun.
- `amount` işaretli olsun: hesaba giren para pozitif, hesaptan çıkan para negatif.
- OCR'da bulunan fakat şemada açıkça yer almayan alanları `extra_fields`
  nesnesine koy.
- JSON dışında açıklama, markdown veya kod bloğu yazma.

JSON şeması:
""".strip()

OCR_DOC_SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    "invoice": (INVOICE_SYSTEM_PROMPT, INVOICE_SCHEMA),
    "expense": (EXPENSE_SYSTEM_PROMPT, EXPENSE_SCHEMA),
    "applicant": (APPLICANT_SYSTEM_PROMPT, APPLICANT_SCHEMA),
    "bank_statement": (BANK_STATEMENT_SYSTEM_PROMPT, BANK_STATEMENT_SCHEMA),
}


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


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _nullable_number(value: Any) -> float | None:
    """Parse a numeric value for bank statements; unreadable input stays null."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(" ", "")
    if not text:
        return None
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", ".")
    cleaned = re.sub(r"[^0-9.\-]", "", text)
    if not re.search(r"\d", cleaned):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _iso_date(value: Any) -> str | None:
    """Normalize a statement date to ISO YYYY-MM-DD; unreadable input stays null."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    candidate = text[:10] if len(text) >= 10 and _ISO_DATE_RE.match(text[:10]) else text
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(candidate, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _text_or_none(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).strip()
    return text or None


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

    async def parse(
        self, params: dict[str, Any], *, doc_type: str = "invoice"
    ) -> dict[str, Any]:
        if not self.config.routes["ocr.engine"].enabled:
            raise ProviderError("OCR bu gateway'de etkin değil.")
        if doc_type not in OCR_DOC_SPECS:
            raise BadRequest(f"Desteklenmeyen OCR belge türü: {doc_type}")
        documents = params.get("documents") or []
        if not isinstance(documents, list) or not documents:
            raise BadRequest("OCR parse isteğinde documents listesi zorunludur.")
        if len(documents) > 5:
            raise BadRequest("Tek OCR isteğinde en fazla 5 belge işlenebilir.")

        token = uuid.uuid4().hex
        webhook_url = params.get("webhook_url")
        self.jobs[token] = {
            "status": "processing",
            "doc_type": doc_type,
            "created": time.time(),
            "result": None,
            "error": None,
            "webhook_url": webhook_url if isinstance(webhook_url, str) else None,
        }
        task = asyncio.create_task(self._process(token, documents, doc_type=doc_type))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        _logger.info(
            "OCR parse alındı: token=%s doc_type=%s documents=%d mode=%s",
            token,
            doc_type,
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

    async def _process(
        self, token: str, documents: list[Any], *, doc_type: str = "invoice"
    ) -> None:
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
                    "Datalab OCR tamamlandı: token=%s doc_type=%s page_count=%s cost=%s",
                    token,
                    doc_type,
                    ocr.get("page_count"),
                    ocr.get("cost"),
                )
            if not text_chunks:
                raise BadRequest("OCR için işlenebilir belge bulunamadı.")
            ocr_text = "\n\n--- BELGE SINIRI ---\n\n".join(text_chunks)
            extracted = await self._extract_document(ocr_text, doc_type=doc_type)
            if doc_type == "expense":
                job["result"] = self._to_expense_result(extracted, ocr_text)
            elif doc_type == "applicant":
                job["result"] = self._to_applicant_result(extracted, ocr_text)
            elif doc_type == "bank_statement":
                job["result"] = self._to_bank_statement_result(extracted, ocr_text)
            else:
                job["result"] = self._to_odoo_result(extracted, ocr_text)
            job["status"] = "success"
            _logger.info("OCR + LLM çıkarımı tamamlandı: token=%s doc_type=%s", token, doc_type)
        except Exception as exc:  # noqa: BLE001 - job must retain the error
            job["status"] = "error"
            job["error"] = scrub(str(exc))[:1000]
            _logger.exception("OCR işlemi başarısız: token=%s doc_type=%s", token, doc_type)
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
        return await self._extract_document(ocr_text, doc_type="invoice")

    async def _extract_document(
        self, ocr_text: str, *, doc_type: str = "invoice"
    ) -> dict[str, Any]:
        prompt, schema = OCR_DOC_SPECS[doc_type]
        system = prompt + "\n" + json.dumps(schema, ensure_ascii=False)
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
            raise ProviderError(f"LLM {doc_type} çıkarımı boş yanıt döndürdü.")
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, list):
            content = "\n".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict)
            )
        if not content:
            raise ProviderError(f"LLM {doc_type} çıkarımı metin döndürmedi.")
        try:
            data = json.loads(_strip_json_fences(str(content)))
        except json.JSONDecodeError as exc:
            raise ProviderError(
                f"LLM {doc_type} çıkarımı geçerli JSON döndürmedi."
            ) from exc
        if not isinstance(data, dict):
            raise ProviderError(f"LLM {doc_type} çıkarımı JSON nesnesi değil.")
        return data

    @staticmethod
    def _to_expense_result(data: dict[str, Any], ocr_text: str) -> dict[str, Any]:
        return {
            "description": _selected(data.get("description") or ""),
            "date": _selected(data.get("date") or ""),
            "total": _selected(_number(data.get("total"))),
            "subtotal": _selected(_number(data.get("subtotal"))),
            "tax_amount": _selected(_number(data.get("tax_amount"))),
            "tax_rate": _selected(
                _number(data.get("tax_rate")) if data.get("tax_rate") is not None else None
            ),
            "currency": _selected(data.get("currency") or ""),
            "supplier": _selected(data.get("vendor_name") or ""),
            "VAT_Number": _selected(data.get("vendor_vat") or ""),
            "category": _selected(data.get("category_hint") or ""),
            "payment_method": _selected(data.get("payment_method") or ""),
            "receipt_number": _selected(data.get("receipt_number") or ""),
            "full_text_annotation": ocr_text,
            "extraction": data,
        }

    @staticmethod
    def _to_applicant_result(data: dict[str, Any], ocr_text: str) -> dict[str, Any]:
        skills = [str(s) for s in (data.get("skills") or []) if s]
        languages = [str(lang) for lang in (data.get("languages") or []) if lang]
        education = data.get("education") if isinstance(data.get("education"), list) else []
        work = data.get("work_experience") if isinstance(data.get("work_experience"), list) else []
        return {
            "name": _selected(data.get("full_name") or ""),
            "email": _selected(data.get("email") or ""),
            "phone": _selected(data.get("phone") or ""),
            "mobile": _selected(data.get("mobile") or ""),
            "linkedin": _selected(data.get("linkedin") or ""),
            "location": _selected(data.get("location") or ""),
            "summary": _selected(data.get("summary") or ""),
            "experience_years": _selected(
                _number(data.get("experience_years"))
                if data.get("experience_years") is not None
                else None
            ),
            "skills": skills,
            "languages": languages,
            "education": education,
            "work_experience": work,
            "full_text_annotation": ocr_text,
            "extraction": data,
        }

    @staticmethod
    def _to_bank_statement_result(data: dict[str, Any], ocr_text: str) -> dict[str, Any]:
        currency = _text_or_none(data.get("currency"))
        raw_lines = data.get("statement_lines")
        lines: list[dict[str, Any]] = []
        if isinstance(raw_lines, list):
            for line in raw_lines:
                if not isinstance(line, dict):
                    continue
                normalized = {
                    "date": _iso_date(line.get("date")),
                    "amount": _nullable_number(line.get("amount")),
                    "description": _text_or_none(line.get("description")),
                    "reference": _text_or_none(line.get("reference")),
                    "partner_name": _text_or_none(line.get("partner_name")),
                    "balance": _nullable_number(line.get("balance")),
                }
                if any(value is not None for value in normalized.values()):
                    lines.append(normalized)
        return {
            "balance_start": _selected(_nullable_number(data.get("balance_start"))),
            "balance_end": _selected(_nullable_number(data.get("balance_end"))),
            "date": _selected(_iso_date(data.get("date"))),
            "currency": _selected(currency.upper() if currency else None),
            "bank_name": _selected(_text_or_none(data.get("bank_name"))),
            "account_number": _selected(_text_or_none(data.get("account_number"))),
            "statement_lines": lines,
            "full_text_annotation": ocr_text,
            "extraction": data,
        }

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
