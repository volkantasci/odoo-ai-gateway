# Odoo AI Gateway

Odoo 20 Enterprise ile DeepSeek (veya OpenAI uyumlu başka bir sağlayıcı) arasında
çalışan, JSON-RPC tabanlı bir AI gateway.

Amaç: Odoo'nun yerleşik `ai` modülünün Odoo IAP AI servisine gönderdiği istekleri
kendi altyapımızda karşılamak; promptları Odoo'dan almak, model çağrısını bu
serviste yapmak ve sonucu Odoo'ya geri vermek.

## Neden ayrı bir gateway?

Odoo 20'de AI ayarlarında sağlayıcı/API anahtarı alanı yoktur. `ai` modülü
`iap` servisine bağlıdır ve istekleri şu adrese gönderir:

```text
https://ai.api.odoo.com/api/odoo_ai/...
```

Gateway, `ai.endpoint` sistem parametresi değiştirilerek devreye alınır. Odoo
artık Odoo AI kredisi kullanmaz; istekleri bu servise gönderir.

## Odoo AI protokolü

Odoo istemcisi `iap_tools.iap_jsonrpc` kullanır. İstek gövdesi JSON-RPC 2.0'dır:

```json
{
  "jsonrpc": "2.0",
  "method": "call",
  "params": {},
  "id": "uuid"
}
```

### Kullanılan endpointler

| Endpoint | Yön | Açıklama |
|---|---|---|
| `POST /api/odoo_ai/1/get_completions_sync` | Odoo → gateway | Senkron chat completion |
| `POST /api/odoo_ai/1/get_completions` | Odoo → gateway | Asenkron istek; hemen `{}` döner |
| `POST /api/odoo_ai/1/get_default_embedding_model` | Odoo → gateway | Varsayılan embedding modeli |
| `POST /api/odoo_ai/1/get_supported_embedding_models` | Odoo → gateway | Desteklenen embedding modelleri |
| `POST /api/odoo_ai/1/get_embeddings` | Odoo → gateway | Vektör üretimi |
| `POST /api/odoo_ai/1/get_transcription` | Odoo → gateway | Ses transkripsiyonu |
| `POST /api/odoo_ai/1/get_realtime_session_token` | Odoo → gateway | Realtime ses oturumu (DeepSeek'te yok) |
| `POST /ai/completion_result_ready` | gateway → Odoo | İmzalı asenkron sonuç callback'i |

### Completion isteği

Odoo'dan gelen başlıca alanlar:

```json
{
  "messages": [
    {
      "role": "user",
      "content": [{"type": "text", "text": "..."}]
    }
  ],
  "instructions": "...",
  "tools": [
    {
      "name": "ai_tool_search",
      "instructions": "...",
      "schema": {"type": "object", "properties": {}}
    }
  ],
  "schema": {},
  "usage": "agent:...",
  "boost_reasoning": false,
  "web_grounding": false,
  "image_generation": false,
  "request_uuid": "...",
  "webhook_url": "http://myodoo-web:8069/ai/completion_result_ready",
  "webhook_secret": "...",
  "webhook_dbname": "myodoo"
}
```

Asenkron modda Odoo, isteği gönderdikten sonra `{}` yanıtı bekler. Gateway model
çağrısını arka planda yapar ve sonucu HMAC ile imzalayarak callback'e gönderir.

### Completion yanıtı

Gateway'in Odoo'ya döndürdüğü model mesajı:

```json
{
  "result": {
    "role": "assistant",
    "content": [
      {"type": "text", "text": "..."},
      {
        "type": "tool_call",
        "name": "ai_tool_search",
        "args": {"query": "..."},
        "call_id": "call-..."
      }
    ],
    "provider_metadata": {}
  }
}
```

### Webhook imzası

Odoo'nun `odoo.tools.hmac` formatı birebir uygulanır:

```python
message = repr(("odoo_ai-webhook", (request_uuid, llm_result, llm_error)))
signature = hmac.new(webhook_secret.encode(), message.encode(), sha256).hexdigest()
```

Callback gövdesi:

```json
{
  "request_uuid": "...",
  "llm_result": {"result": {"role": "assistant", "content": []}},
  "llm_error": false,
  "signature": "..."
}
```

## Desteklenen özellikler

- DeepSeek `deepseek-chat` ile metin completions
- OpenAI uyumlu tool/function calling
- `schema` verildiğinde JSON modu (sağlayıcı desteklemezse bir kez normal moda düşer)
- Senkron ve webhook tabanlı asenkron akış
- Opsiyonel OpenAI uyumlu embedding sağlayıcısı
- Opsiyonel OpenAI uyumlu Whisper transkripsiyon sağlayıcısı
- Opsiyonel OpenAI uyumlu görsel üretimi

DeepSeek'in kendisi embedding, görsel üretimi veya gerçek zamanlı ses API'si
sunmadığı için bu özellikler varsayılan olarak kapalıdır. Odoo'nun doküman/RAG,
görsel üretimi ve canlı transkripsiyon özellikleri için ayrıca OpenAI uyumlu bir
sağlayıcı yapılandırılmalıdır.

## Kurulum

### 1. Yerel geliştirme

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
# .env içine DEEPSEEK_API_KEY yazın
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 2. Docker

```bash
docker build -t odoo-ai-gateway:local .
docker run --rm -p 127.0.0.1:8000:8000 \
  -e DEEPSEEK_API_KEY=... \
  odoo-ai-gateway:local
```

Üretimde API anahtarını imaja veya repoya koymayın; dosya/secret mount kullanın.

### 3. Odoo ayarları

Odoo veritabanında:

```text
ai.endpoint = http://myodoo-ai-gateway:8000
ai.webhook_url = http://myodoo-web:8069
ai.use_webhook = True
```

`ai.webhook_url` gateway'in Odoo'ya erişebildiği iç adres olmalıdır. Gateway
container'ı `myodoo-internal` ağındadır ve dışarıya port açmaz.

## Podman quadlet

Örnek unit:

```ini
[Unit]
Description=Odoo AI Gateway
After=myodoo-internal-network.service
Requires=myodoo-internal-network.service

[Container]
ContainerName=myodoo-ai-gateway
Image=localhost/myodoo-ai-gateway:local
Network=myodoo-internal
NetworkAlias=odoo-ai-gateway
Environment=DEEPSEEK_API_KEY_FILE=/run/secrets/deepseek_api_key
Environment=DEEPSEEK_BASE_URL=https://api.deepseek.com/v1
Environment=DEEPSEEK_MODEL=deepseek-chat
Environment=ODOO_WEBHOOK_BASE_URL=http://myodoo-web:8069
Volume=%h/services/myodoo/secrets/deepseek_api_key:/run/secrets/deepseek_api_key:ro,Z
UserNS=keep-id

[Service]
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

`myodoo-web` ile aynı `myodoo-internal` ağında olmalıdır. Dışarıya publish port
verilmemelidir.

## Test

```bash
pytest
```

Smoke test:

```bash
curl -s http://127.0.0.1:8000/healthz | python3 -m json.tool

curl -s http://127.0.0.1:8000/api/odoo_ai/1/get_completions_sync \
  -H 'Content-Type: application/json' \
  -d '{
    "jsonrpc":"2.0",
    "method":"call",
    "id":"test-1",
    "params":{
      "messages":[{"role":"user","content":[{"type":"text","text":"Sadece OK yaz."}]}],
      "instructions":"Kısa cevap ver.",
      "usage":"smoke"
    }
  }' | python3 -m json.tool
```

## Güvenlik notları

- API anahtarı yalnızca `/run/secrets/deepseek_api_key` üzerinden okunur.
- Rootless Podman'de secret dosyası `odoo:odoo 640` olabilir; container
  `UserNS=keep-id` ile host `odoo` grubuna eşlenir.
- Container dışarıya port açmaz; yalnızca `myodoo-internal` ağından erişilir.
- Odoo'nun gönderdiği `account_token` ve `dbuuid` gateway tarafından kullanılmaz.
- Promptlarda müşteri/şirket verisi bulunabilir. DeepSeek'e veri göndermeden önce
  veri işleme ve KVKK/GDPR gereksinimlerini değerlendirin.
- `LOG_PROMPTS=true` üretimde kullanılmamalıdır.

## Bilinen sınırlar

- DeepSeek tool calling desteği model sürümüne göre değişebilir; gateway OpenAI
  uyumlu tool şemasını kullanır.
- DeepSeek görsel, embedding ve realtime ses sunmaz.
- Odoo AI'nın web grounding ve bazı agentic özellikleri sağlayıcıya bağlıdır.
- Gateway tek instance'tır; çoklu replica için paylaşımlı kuyruk/idempotency gerekir.
