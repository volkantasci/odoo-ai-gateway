import asyncio
import json

import pytest

from app.config import Settings
from app.ocr import OCRService


class FakeDatalab:
    async def close(self):
        return None

    async def convert(self, file_bytes, *, filename, mimetype, mode=None):
        return {
            "text": "FATURA\nFatura No: INV-1\nGenel Toplam: 100.00 TL",
            "page_count": 1,
            "cost": 0.01,
        }


class FakeChat:
    async def chat_completion(self, payload, *, timeout):
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "invoice_number": "INV-1",
                                "invoice_date": "2026-11-04",
                                "due_date": None,
                                "currency": "TRY",
                                "supplier": {"name": "Tedarikci A.S.", "vat": "123"},
                                "client": {"name": "Voslo", "vat": "456"},
                                "subtotal": 100.0,
                                "tax_total": 20.0,
                                "total": 120.0,
                                "payment_reference": "INV-1",
                                "iban": None,
                                "invoice_lines": [
                                    {
                                        "description": "Hizmet",
                                        "quantity": 1,
                                        "unit_price": 100,
                                        "tax_rate": 20,
                                        "subtotal": 100,
                                        "total": 120,
                                    }
                                ],
                            }
                        )
                    }
                }
            ]
        }


@pytest.mark.asyncio
async def test_ocr_parse_and_get_result():
    settings = Settings(
        api_key="test",
        api_key_file=None,
        datalab_api_key="datalab-test",
        datalab_api_key_file=None,
        ocr_enabled=True,
    )
    service = OCRService(settings, FakeChat())
    service.datalab = FakeDatalab()

    parse = await service.parse({"documents": ["JVBERi0xLjQ="]})
    assert parse["status"] == "success"

    token = parse["document_token"]
    for _ in range(20):
        result = await service.get_result({"document_token": token})
        if result["status"] != "processing":
            break
        await asyncio.sleep(0.01)

    assert result["status"] == "success"
    ocr = result["results"][0]
    assert ocr["invoice_id"]["selected_value"]["content"] == "INV-1"
    assert ocr["supplier"]["selected_value"]["content"] == "Tedarikci A.S."
    assert ocr["total"]["selected_value"]["content"] == 120.0
    assert ocr["invoice_lines"][0]["taxes"] == [20.0]
    await service.close()


class FakeWebhookClient:
    def __init__(self):
        self.calls = []

    async def post(self, url):
        self.calls.append(url)
        return type("Response", (), {"status_code": 200})()

    async def aclose(self):
        return None


@pytest.mark.asyncio
async def test_ocr_notifies_odoo_webhook_when_finished():
    settings = Settings(
        api_key="test",
        api_key_file=None,
        datalab_api_key="datalab-test",
        datalab_api_key_file=None,
        ocr_enabled=True,
    )
    service = OCRService(settings, FakeChat())
    service.datalab = FakeDatalab()
    webhook = FakeWebhookClient()
    service._webhook_client = webhook

    parse = await service.parse(
        {
            "documents": ["JVBERi0xLjQ="],
            "webhook_url": "https://myodoo.voslo.co/account_invoice_extract/request_done",
        }
    )
    token = parse["document_token"]
    for _ in range(20):
        if service.jobs[token]["status"] != "processing":
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.01)

    assert webhook.calls == [
        "https://myodoo.voslo.co/account_invoice_extract/request_done/" + token
    ]
    await service.close()


def test_ocr_webhook_uses_internal_odoo_base():
    settings = Settings(
        api_key="test",
        api_key_file=None,
        datalab_api_key="datalab-test",
        datalab_api_key_file=None,
        ocr_enabled=True,
        odoo_webhook_base_url="http://myodoo-web:8069",
    )
    service = OCRService(settings, FakeChat())
    service.jobs["token"] = {
        "webhook_url": "https://myodoo.voslo.co/account_invoice_extract/request_done",
    }
    assert service._webhook_target("token") == (
        "http://myodoo-web:8069/account_invoice_extract/request_done/token"
    )


def test_ocr_webhook_rejects_non_request_done_path():
    settings = Settings(
        api_key="test",
        api_key_file=None,
        datalab_api_key="datalab-test",
        datalab_api_key_file=None,
        ocr_enabled=True,
    )
    service = OCRService(settings, FakeChat())
    service.jobs["token"] = {
        "webhook_url": "http://169.254.169.254/latest/meta-data",
    }
    assert service._webhook_target("token") is None


def test_ocr_result_maps_all_header_fields():
    data = {
        "invoice_number": "INV-2",
        "invoice_date": "2026-01-02",
        "supplier": {"name": "S", "vat": "111"},
        "client": {"name": "C"},
        "subtotal": 10,
        "tax_total": 2,
        "total": 12,
        "currency": "TRY",
        "invoice_lines": [],
    }
    result = OCRService._to_odoo_result(data, "ocr")
    assert result["VAT_Number"]["selected_value"]["content"] == "111"
    assert result["total_tax_amount"]["selected_value"]["content"] == 2.0
    assert result["extraction"] == data
