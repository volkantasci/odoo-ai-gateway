# Odoo AI Gateway

Odoo 20 Enterprise ile OpenRouter, DeepSeek veya OpenAI uyumlu başka bir
sağlayıcı arasında çalışan, JSON-RPC tabanlı AI gateway.

Amaç: Odoo'nun yerleşik `ai` modülünün Odoo IAP AI servisine gönderdiği istekleri
kendi altyapımızda karşılamak; promptları Odoo'dan almak, model çağrısını bu
serviste yapmak ve sonucu Odoo'ya geri vermek. Metin ve embedding sağlayıcıları
birbirinden bağımsız yapılandırılabilir.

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
| `POST /api/odoo_ai/1/get_realtime_session_token` | Odoo → gateway | Realtime ses oturumu |
| `POST /api/odoo_ai/1/report_realtime_session_usage` | Odoo → gateway | Realtime kullanım bildirimi |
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

## Sağlayıcı ve model yapılandırması

Metin sağlayıcısı `AI_PROVIDER`, metin modeli `TEXT_MODEL` ile değiştirilir.
Varsayılan/önerilen metin profili DeepSeek doğrudan bağlantıdır:

```dotenv
AI_PROVIDER=deepseek
AI_API_KEY_FILE=/run/secrets/deepseek_api_key
AI_BASE_URL=https://api.deepseek.com/v1
TEXT_MODEL=deepseek-chat
TEXT_REASONING_MODEL=deepseek-reasoner
```

Metin anahtarı `/run/secrets/deepseek_api_key` dosyasından okunur. Anahtar
repoya, `.env.example` dosyasına veya imaja konmaz. Farklı bir OpenAI uyumlu
sağlayıcıya geçmek için yalnızca `AI_PROVIDER`, `AI_BASE_URL`, `TEXT_MODEL` ve
gerekirse `AI_API_KEY_FILE` değiştirilir.

## Embedding

Embedding sağlayıcısı ve modeli ayrıca yapılandırılır:

```dotenv
EMBEDDINGS_ENABLED=true
EMBEDDINGS_PROVIDER=openrouter
EMBEDDINGS_BASE_URL=https://openrouter.ai/api/v1
EMBEDDINGS_API_KEY_FILE=/run/secrets/openrouter_api_key
EMBEDDINGS_MODEL=qwen/qwen3-embedding-8b
EMBEDDINGS_DIMENSIONS=1536
EMBEDDINGS_ALLOW_TRUNCATE=false
```

Odoo'nun `ai.embedding` vektör alanı **1536** boyutludur. `qwen/qwen3-embedding-8b`
doğal olarak 4096 boyut üretir; OpenRouter'a `dimensions: 1536` gönderilerek
MRL/Matryoshka truncation uygulanır. Gateway ayrıca yanıt boyutunu doğrular ve
beklenmeyen bir boyut gelirse açık hata üretir.

Embedding için farklı bir sağlayıcı kullanılacaksa:

```dotenv
EMBEDDINGS_PROVIDER=openai
EMBEDDINGS_BASE_URL=https://api.openai.com/v1
EMBEDDINGS_API_KEY_FILE=/run/secrets/embeddings_api_key
EMBEDDINGS_MODEL=text-embedding-3-small
```

Metin ve embedding farklı sağlayıcılarda olduğunda anahtarları ayrı tutun.
`EMBEDDINGS_API_KEY_FILE` verilmezse ve iki taraf aynı sağlayıcıdaysa `AI_API_KEY`
kullanılır.

## Ses transkripsiyonu (STT)

Odoo'nun `/ai/transcription` endpointi OpenRouter STT hizmetine bağlanır:

```dotenv
TRANSCRIPTION_ENABLED=true
TRANSCRIPTION_PROVIDER=openrouter
TRANSCRIPTION_BASE_URL=https://openrouter.ai/api/v1
TRANSCRIPTION_API_KEY_FILE=/run/secrets/openrouter_api_key
TRANSCRIPTION_MODEL=microsoft/mai-transcribe-2
```

`microsoft/mai-transcribe-2` OpenRouter'un ölçülen en düşük gecikmeli STT
modellerinden biridir (P50 ~0.28 sn) ve Türkçe dahil 60 dili destekler. Daha
yaygın/ucuz bir alternatif için `TRANSCRIPTION_MODEL=openai/whisper-large-v3-turbo`
kullanılabilir.

Odoo sesi MP3/base64 olarak gönderir; gateway bunu OpenRouter'ın
`/audio/transcriptions` endpointine multipart dosya olarak iletir ve `{text}`
yanıtını Odoo'ya döndürür.

> OpenRouter, ses istekleri için hesapta en az **$0.50** bakiye istiyor. Bakiye
> yetersizse 402 döner; bu bir model/endpoint hatası değildir.

## OCR ve fatura çıkarımı

Odoo'nun `iap_extract` OCR istemcisi gateway'e yönlendirilebilir. Gateway:

1. Belgeyi Datalab **Chandra 2 OCR** ile Markdown/layout metnine çevirir.
2. OCR metnini DeepSeek'e verir.
3. Fatura başlığı, satıcı/alıcı, vergi, para birimi, toplamlar ve tüm satırları
   JSON olarak çıkarır.
4. Sonucu Odoo'nun `iap_extract` sözleşmesine dönüştürür.

```dotenv
OCR_ENABLED=true
DATALAB_API_KEY_FILE=/run/secrets/datalab_api_key
DATALAB_BASE_URL=https://www.datalab.to
DATALAB_OCR_MODE=balanced
DATALAB_TIMEOUT_SECONDS=180
INVOICE_EXTRACTION_MAX_TOKENS=12000
OCR_WEBHOOK_ENABLED=true
OCR_WEBHOOK_TIMEOUT_SECONDS=10
ALLOW_INLINE_IMAGES=true
```

Odoo tarafında:

```text
iap_extract_endpoint = http://myodoo-ai-gateway:8000
```

Gateway'in OCR endpointleri:

```text
POST /api/extract/invoice/2/parse
POST /api/extract/invoice/2/get_result
POST /api/extract/invoice/2/validate
```

`parse` belgeyi kuyruğa alır; `get_result` Odoo tarafından poll edilir. Odoo
`parse` isteğinde `webhook_url` gönderir; iş bitince gateway
`.../request_done/<document_token>` adresini çağırır ve Odoo sonucu beklemeden
aynı anda çeker. Odoo'nun `ir.cron` görevleri yalnızca yedek/uzlaştırma için
çalışır.

Çıkarım sonucu Odoo'nun beklediği `supplier`, `client`, `invoice_id`, `date`,
`due_date`, `total`, `subtotal`, `total_tax_amount`, `currency`, `VAT_Number`,
`payment_ref`, `iban`, `invoice_lines` ve `full_text_annotation` alanlarını
içerir. Tüm ham DeepSeek JSON'u ayrıca `extraction` anahtarında saklanır.

> OCR işlerinin çalışma durumu gateway sürecinin belleğinde tutulur; kalıcı
> kayıt Odoo tarafındadır (`extract_state`, `extract_document_uuid`). Gateway
> iş sırasında yeniden başlarsa Odoo bir sonraki kontrolünde hataya düşer.
> İşlerin yeniden başlatma sonrası sürmesi gerekiyorsa Redis/SQLite tabanlı
> kalıcı kuyruk eklenmelidir.

## Görsel input (vision)

`ALLOW_INLINE_IMAGES=true` olduğunda Odoo'nun `inline_data` parçaları OpenAI
uyumlu `image_url` içeriğine dönüştürülür. DeepSeek'in görsel destekli modeli
görsel ekleri doğrudan analiz edebilir. PDF'ler için OCR/Chandra hattı, görsel
dosyalar için vision hattı kullanılabilir.

## Desteklenen özellikler

- OpenRouter, DeepSeek veya OpenAI uyumlu metin completions
- OpenAI uyumlu tool/function calling
- `schema` verildiğinde JSON modu (sağlayıcı desteklemezse bir kez normal moda düşer)
- Senkron ve webhook tabanlı asenkron akış
- OpenRouter `qwen/qwen3-embedding-8b` dahil OpenAI uyumlu embedding
- OpenRouter üzerinden `microsoft/mai-transcribe-2` veya başka bir STT modeli
- Datalab Chandra 2 OCR + DeepSeek fatura çıkarımı
- Odoo `iap_extract` uyumlu parse/get_result/validate endpointleri
- DeepSeek vision destekli görsel input
- Opsiyonel OpenAI uyumlu görsel üretimi

## Kurulum

### 1. Yerel geliştirme

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
# .env içine AI_API_KEY_FILE ve EMBEDDINGS_API_KEY_FILE yollarını yazın
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 2. Docker

```bash
docker build -t odoo-ai-gateway:local .
docker run --rm -p 127.0.0.1:8000:8000 \
  -e AI_PROVIDER=deepseek \
  -e AI_API_KEY=... \
  -e TEXT_MODEL=deepseek-chat \
  -e EMBEDDINGS_ENABLED=true \
  -e EMBEDDINGS_PROVIDER=openrouter \
  -e EMBEDDINGS_API_KEY=... \
  -e EMBEDDINGS_MODEL=qwen/qwen3-embedding-8b \
  -e EMBEDDINGS_DIMENSIONS=1536 \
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
EnvironmentFile=%h/services/odoo-ai-gateway-runtime/gateway.env
Volume=%h/services/myodoo/secrets/deepseek_api_key:/run/secrets/deepseek_api_key:ro,Z
Volume=%h/services/myodoo/secrets/openrouter_api_key:/run/secrets/openrouter_api_key:ro,Z
Volume=%h/services/myodoo/secrets/datalab_api_key:/run/secrets/datalab_api_key:ro,Z
User=1005:1005
UserNS=keep-id

[Service]
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

`gateway.env` içeriği `deploy/gateway.env.example` dosyasından kopyalanır.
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

Embedding smoke test:

```bash
curl -s http://127.0.0.1:8000/api/odoo_ai/1/get_embeddings \
  -H 'Content-Type: application/json' \
  -d '{
    "jsonrpc":"2.0",
    "method":"call",
    "id":"emb-1",
    "params":{
      "input":[{"title":"Test","content":"Merhaba dünya"}],
      "model":"qwen/qwen3-embedding-8b",
      "mode":"document"
    }
  }' | python3 -m json.tool
```

## Güvenlik notları

- Metin anahtarı `/run/secrets/deepseek_api_key`, embedding/STT anahtarı
  `/run/secrets/openrouter_api_key`, OCR anahtarı `/run/secrets/datalab_api_key`
  üzerinden okunur.
- Rootless Podman'de secret dosyaları `odoo:odoo 640` olabilir; container
  `User=1005:1005` + `UserNS=keep-id` ile host `odoo` kullanıcısına eşlenir.
- Container dışarıya port açmaz; yalnızca `myodoo-internal` ağından erişilir.
- Odoo'nun gönderdiği `account_token` ve `dbuuid` gateway tarafından kullanılmaz.
- Promptlarda müşteri/şirket verisi bulunabilir. OpenRouter/DeepSeek'e veri
  göndermeden önce veri işleme ve KVKK/GDPR gereksinimlerini değerlendirin.
- `LOG_PROMPTS=true` üretimde kullanılmamalıdır.

## Bilinen sınırlar

- Tool calling desteği seçilen modele göre değişebilir; gateway OpenAI uyumlu
  tool şemasını kullanır.
- OpenRouter üzerinden seçilen modelin bağlam sınırı ve fiyatlandırması modele bağlıdır.
- DeepSeek'in kendisi embedding, görsel üretimi veya realtime ses sunmaz; bu
  özellikler için ayrı sağlayıcı gerekir.
- Odoo AI'nın web grounding ve bazı agentic özellikleri sağlayıcıya bağlıdır.
- Gateway tek instance'tır; çoklu replica için paylaşımlı kuyruk/idempotency gerekir.
