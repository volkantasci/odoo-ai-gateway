from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


class FakeDatalab:
    def __init__(self, text: str) -> None:
        self.text = text

    async def close(self) -> None:
        return None

    async def convert(self, file_bytes, *, filename, mimetype, mode=None):
        return {"text": self.text, "page_count": 1, "cost": 0.01}


class FakeChat:
    def __init__(self, content: str) -> None:
        self.content = content
        self.last_payload = None

    async def close(self) -> None:
        return None

    async def chat_completion(self, payload, *, timeout):
        self.last_payload = payload
        return {
            "choices": [
                {
                    "message": {"role": "assistant", "content": self.content},
                    "finish_reason": "stop",
                }
            ]
        }


def _rpc(client: TestClient, path: str, params: dict) -> dict:
    resp = client.post(
        path,
        json={"jsonrpc": "2.0", "method": "call", "params": params, "id": "1"},
    )
    assert resp.status_code == 200
    return resp.json()


def _settings() -> Settings:
    return Settings(
        api_key="test-key",
        api_key_file=None,
        datalab_api_key="datalab-test",
        datalab_api_key_file=None,
        ocr_enabled=True,
    )


def test_capabilities_lists_ocr_doc_types_and_olg():
    app = create_app(_settings())
    with TestClient(app) as client:
        body = client.get("/capabilities").json()
    assert body["service"] == "odoo-ai-gateway"
    assert body["olg_enabled"] is True
    assert body["ocr_enabled"] is True
    assert body["ocr_doc_types"] == ["invoice", "expense", "applicant", "bank_statement"]


@pytest.mark.asyncio
async def test_expense_ocr_end_to_end():
    app = create_app(_settings())
    with TestClient(app) as client:
        svc = app.state.service
        svc.ocr.datalab = FakeDatalab("YEMEK FİŞİ\nTarih: 2026-11-20\nToplam: 450,00 TL")
        svc.ocr.chat = FakeChat(
            json.dumps(
                {
                    "description": "Öğle Yemeği",
                    "date": "2026-11-20",
                    "currency": "TRY",
                    "subtotal": 409.09,
                    "tax_amount": 40.91,
                    "tax_rate": 10,
                    "total": 450.0,
                    "vendor_name": "Anadolu Lokantası",
                    "vendor_vat": "1234567890",
                    "category_hint": "meals",
                    "payment_method": "Kredi Kartı",
                    "receipt_number": "FIS-42",
                }
            )
        )
        svc.ocr._extract_chat = svc.ocr.chat

        parse = _rpc(client, "/api/extract/expense/2/parse", {"documents": ["JVBERi0xLjQ="]})
        assert parse["result"]["status"] == "success"
        token = parse["result"]["document_token"]

        for _ in range(30):
            res = _rpc(client, "/api/extract/expense/2/get_result", {"document_token": token})
            if res["result"]["status"] != "processing":
                break
            await asyncio.sleep(0.01)

        assert res["result"]["status"] == "success"
        out = res["result"]["results"][0]
        assert out["description"]["selected_value"]["content"] == "Öğle Yemeği"
        assert out["total"]["selected_value"]["content"] == 450.0
        assert out["tax_rate"]["selected_value"]["content"] == 10.0
        assert out["supplier"]["selected_value"]["content"] == "Anadolu Lokantası"
        assert out["category"]["selected_value"]["content"] == "meals"

        val = _rpc(client, "/api/extract/expense/2/validate", {"document_token": token})
        assert val["result"]["status"] == "success"


@pytest.mark.asyncio
async def test_applicant_ocr_end_to_end():
    app = create_app(_settings())
    with TestClient(app) as client:
        svc = app.state.service
        svc.ocr.datalab = FakeDatalab("ÖZGEÇMİŞ\nAyşe Kaya\nayse@example.com\nPython, Odoo")
        svc.ocr.chat = FakeChat(
            json.dumps(
                {
                    "full_name": "Ayşe Kaya",
                    "email": "ayse@example.com",
                    "phone": "+90 532 111 22 33",
                    "mobile": "+90 532 111 22 33",
                    "linkedin": "https://linkedin.com/in/aysekaya",
                    "location": "İstanbul",
                    "summary": "Kıdemli Python ve Odoo geliştiricisi.",
                    "experience_years": 7,
                    "skills": ["Python", "Odoo", "PostgreSQL"],
                    "languages": ["Türkçe", "İngilizce"],
                    "education": [{"school": "İTÜ", "degree": "Lisans", "field": "Bilgisayar"}],
                    "work_experience": [{"company": "Tekno A.Ş.", "role": "Lead Dev"}],
                }
            )
        )
        svc.ocr._extract_chat = svc.ocr.chat

        parse = _rpc(client, "/api/extract/applicant/2/parse", {"documents": ["JVBERi0xLjQ="]})
        token = parse["result"]["document_token"]

        for _ in range(30):
            res = _rpc(client, "/api/extract/applicant/2/get_result", {"document_token": token})
            if res["result"]["status"] != "processing":
                break
            await asyncio.sleep(0.01)

        assert res["result"]["status"] == "success"
        out = res["result"]["results"][0]
        assert out["name"]["selected_value"]["content"] == "Ayşe Kaya"
        assert out["email"]["selected_value"]["content"] == "ayse@example.com"
        assert out["skills"] == ["Python", "Odoo", "PostgreSQL"]
        assert out["experience_years"]["selected_value"]["content"] == 7.0


def test_unsupported_ocr_doc_type_returns_bad_request():
    app = create_app(_settings())
    with TestClient(app) as client:
        body = _rpc(client, "/api/extract/unknown/2/parse", {"documents": ["JVBERi0xLjQ="]})
    assert "error" in body
    assert body["error"]["data"]["name"] == "BadRequest"


def test_olg_chat_endpoint_returns_text_and_handles_missing_prompt():
    app = create_app(_settings())
    with TestClient(app) as client:
        fake = FakeChat("Sayın Müşterimiz, faturanız ektedir.")
        app.state.service.chat = fake
        body = _rpc(
            client,
            "/api/olg/1/chat",
            {
                "prompt": "Kısa bir fatura e-postası yaz.",
                "system_prompt": "Resmi Türkçe kullan.",
            },
        )
        assert body["result"]["status"] == "success"
        assert body["result"]["content"] == "Sayın Müşterimiz, faturanız ektedir."
        assert fake.last_payload["messages"][0]["role"] == "system"

        bad = _rpc(client, "/api/olg/1/chat", {})
        assert "error" in bad
        assert bad["error"]["data"]["name"] == "BadRequest"
