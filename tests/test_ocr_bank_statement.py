from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.ocr import (
    BANK_STATEMENT_SCHEMA,
    BANK_STATEMENT_SYSTEM_PROMPT,
    OCR_DOC_SPECS,
    OCRService,
    _iso_date,
    _nullable_number,
)


class FakeDatalab:
    async def close(self) -> None:
        return None

    async def convert(self, file_bytes, *, filename, mimetype, mode=None):
        return {
            "text": "BANKA HESAP EKSTRESİ\nDönem Başı: 1.000,00 TL",
            "page_count": 1,
            "cost": 0.01,
        }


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


def test_bank_statement_schema_and_prompt_are_registered():
    prompt, schema = OCR_DOC_SPECS["bank_statement"]
    assert prompt == BANK_STATEMENT_SYSTEM_PROMPT
    assert schema == BANK_STATEMENT_SCHEMA

    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    properties = schema["properties"]
    for field in (
        "balance_start",
        "balance_end",
        "date",
        "currency",
        "bank_name",
        "account_number",
        "statement_lines",
        "extra_fields",
    ):
        assert field in properties
    assert properties["balance_start"]["type"] == ["number", "null"]
    assert properties["balance_end"]["type"] == ["number", "null"]
    assert properties["date"]["type"] == ["string", "null"]
    assert properties["currency"]["type"] == ["string", "null"]

    lines = properties["statement_lines"]
    assert lines["type"] == "array"
    line_fields = lines["items"]["properties"]
    for field in ("date", "amount", "description", "reference", "partner_name", "balance"):
        assert field in line_fields
    assert line_fields["date"]["type"] == ["string", "null"]
    assert line_fields["amount"]["type"] == ["number", "null"]
    assert line_fields["balance"]["type"] == ["number", "null"]

    for keyword in (
        "balance_start",
        "balance_end",
        "statement_lines",
        "partner_name",
        "USD",
        "null",
    ):
        assert keyword in prompt


def test_existing_ocr_doc_specs_are_preserved():
    assert set(OCR_DOC_SPECS) == {"invoice", "expense", "applicant", "bank_statement"}


def test_bank_statement_numeric_and_date_normalization():
    assert _nullable_number(1250) == 1250.0
    assert _nullable_number("1.234,56") == 1234.56
    assert _nullable_number("-250,00 TL") == -250.0
    assert _nullable_number("okunamadı") is None
    assert _nullable_number("") is None
    assert _nullable_number(None) is None
    assert _iso_date("2026-01-15") == "2026-01-15"
    assert _iso_date("15.01.2026") == "2026-01-15"
    assert _iso_date("15/01/2026") == "2026-01-15"
    assert _iso_date("2026-13-40") is None
    assert _iso_date("okunamadı") is None
    assert _iso_date(None) is None


def test_to_bank_statement_result_normalizes_and_filters_unreadable_lines():
    data = {
        "balance_start": "1.000,50",
        "balance_end": "1.750,00",
        "date": "31.01.2026",
        "currency": "try",
        "bank_name": "  Örnek Bank  ",
        "account_number": None,
        "statement_lines": [
            {
                "date": "15.01.2026",
                "amount": "+750,00",
                "description": " Havale ",
                "reference": "REF-1",
                "partner_name": "Tedarikçi A.Ş.",
                "balance": "1.750,00",
            },
            {"date": "okunamadı", "amount": None, "description": "", "reference": None},
            "not-a-dict",
        ],
    }

    result = OCRService._to_bank_statement_result(data, "ham ocr")

    assert result["balance_start"]["selected_value"]["content"] == 1000.5
    assert result["balance_end"]["selected_value"]["content"] == 1750.0
    assert result["date"]["selected_value"]["content"] == "2026-01-31"
    assert result["currency"]["selected_value"]["content"] == "TRY"
    assert result["bank_name"]["selected_value"]["content"] == "Örnek Bank"
    assert result["account_number"]["selected_value"]["content"] is None
    assert result["statement_lines"] == [
        {
            "date": "2026-01-15",
            "amount": 750.0,
            "description": "Havale",
            "reference": "REF-1",
            "partner_name": "Tedarikçi A.Ş.",
            "balance": 1750.0,
        }
    ]
    assert result["full_text_annotation"] == "ham ocr"
    assert result["extraction"] == data


def test_to_bank_statement_result_keeps_missing_fields_null():
    result = OCRService._to_bank_statement_result({}, "ham")
    assert result["balance_start"]["selected_value"]["content"] is None
    assert result["balance_end"]["selected_value"]["content"] is None
    assert result["date"]["selected_value"]["content"] is None
    assert result["currency"]["selected_value"]["content"] is None
    assert result["bank_name"]["selected_value"]["content"] is None
    assert result["account_number"]["selected_value"]["content"] is None
    assert result["statement_lines"] == []


@pytest.mark.asyncio
async def test_bank_statement_extraction_uses_schema_prompt():
    fake = FakeChat("{}")
    service = OCRService(_settings(), FakeChat("{}"), extract_chat=fake)
    await service._extract_document("metin", doc_type="bank_statement")
    payload = fake.last_payload
    assert payload is not None
    system = payload["messages"][0]["content"]
    assert BANK_STATEMENT_SYSTEM_PROMPT in system
    assert '"statement_lines"' in system
    assert '"balance_start"' in system
    await service.close()


@pytest.mark.asyncio
async def test_bank_statement_ocr_end_to_end():
    app = create_app(_settings())
    with TestClient(app) as client:
        svc = app.state.service
        svc.ocr.datalab = FakeDatalab()
        svc.ocr.chat = FakeChat(
            json.dumps(
                {
                    "balance_start": 1000.0,
                    "balance_end": 1750.0,
                    "date": "2026-01-31",
                    "currency": "TRY",
                    "bank_name": "Örnek Bank",
                    "account_number": "TR12 0000 0000 0000 0000 0000 01",
                    "statement_lines": [
                        {
                            "date": "2026-01-15",
                            "amount": 750.0,
                            "description": "Havale tahsilatı",
                            "reference": "REF-1",
                            "partner_name": "Tedarikçi A.Ş.",
                            "balance": 1750.0,
                        }
                    ],
                }
            )
        )
        svc.ocr._extract_chat = svc.ocr.chat

        parse = _rpc(
            client, "/api/extract/bank_statement/2/parse", {"documents": ["JVBERi0xLjQ="]}
        )
        assert parse["result"]["status"] == "success"
        token = parse["result"]["document_token"]

        for _ in range(30):
            res = _rpc(
                client,
                "/api/extract/bank_statement/2/get_result",
                {"document_token": token},
            )
            if res["result"]["status"] != "processing":
                break
            await asyncio.sleep(0.01)

        assert res["result"]["status"] == "success"
        out = res["result"]["results"][0]
        assert out["balance_start"]["selected_value"]["content"] == 1000.0
        assert out["balance_end"]["selected_value"]["content"] == 1750.0
        assert out["date"]["selected_value"]["content"] == "2026-01-31"
        assert out["currency"]["selected_value"]["content"] == "TRY"
        assert out["bank_name"]["selected_value"]["content"] == "Örnek Bank"
        assert (
            out["account_number"]["selected_value"]["content"]
            == "TR12 0000 0000 0000 0000 0000 01"
        )
        assert out["statement_lines"][0]["amount"] == 750.0
        assert out["statement_lines"][0]["partner_name"] == "Tedarikçi A.Ş."
        assert out["full_text_annotation"].startswith("BANKA HESAP EKSTRESİ")
        assert out["extraction"]["balance_end"] == 1750.0

        val = _rpc(
            client, "/api/extract/bank_statement/2/validate", {"document_token": token}
        )
        assert val["result"]["status"] == "success"


def test_bank_statement_parse_rejects_missing_documents():
    app = create_app(_settings())
    with TestClient(app) as client:
        body = _rpc(client, "/api/extract/bank_statement/2/parse", {"documents": []})
    assert "error" in body
    assert body["error"]["data"]["name"] == "BadRequest"
