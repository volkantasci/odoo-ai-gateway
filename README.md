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
Varsayılan/önerilen metin profili OpenRouter üzerinden DeepSeek V4.1 Flash 1214'tür:

```dotenv
AI_PROVIDER=openrouter
AI_API_KEY_FILE=/run/secrets/openrouter_api_key
AI_BASE_URL=https://openrouter.ai/api/v1
TEXT_MODEL=deepseek/deepseek-v4.1-flash-1214
TEXT_REASONING_MODEL=deepseek/deepseek-v4.1-flash-1214
```

Metin anahtarı `/run/secrets/openrouter_api_key` dosyasından veya
`OPENROUTER_API_KEY` / `AI_API_KEY` ortam değişkeninden okunur. Anahtar repoya,
`.env.example` dosyasına veya imaja konmaz. Yerel geliştirmede anahtar
`~/openrouter_env.env` gibi bir dosyadan `set -a; source ~/openrouter_env.env; set +a`
ile yüklenebilir; üretimde secret dosyası kullanın. Farklı bir OpenAI uyumlu
sağlayıcıya (ör. DeepSeek doğrudan bağlantı) geçmek için `AI_PROVIDER`,
`AI_BASE_URL`, `TEXT_MODEL`, `TEXT_REASONING_MODEL` ve gerekirse
`AI_API_KEY_FILE` değiştirilir. Doğrudan DeepSeek profili: `AI_PROVIDER=deepseek`,
`AI_BASE_URL=https://api.deepseek.com/v1`, `TEXT_MODEL=deepseek-chat`,
`TEXT_REASONING_MODEL=deepseek-reasoner`, `AI_API_KEY_FILE=/run/secrets/deepseek_api_key`.
OpenRouter API dokümantasyonu: <https://openrouter.ai/docs>.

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

`invoice` yanı sıra `expense`, `applicant` ve `bank_statement` belge türleri aynı
`/api/extract/<doc_type>/2/{parse,get_result,validate}` deseniyle desteklenir;
`GET /capabilities` güncel listeyi `ocr_doc_types` alanında döner.

`parse` belgeyi kuyruğa alır; `get_result` Odoo tarafından poll edilir. Odoo
`parse` isteğinde `webhook_url` gönderir; iş bitince gateway
`.../request_done/<document_token>` adresini çağırır ve Odoo sonucu beklemeden
aynı anda çeker. Odoo'nun `ir.cron` görevleri yalnızca yedek/uzlaştırma için
çalışır.

Çıkarım sonucu Odoo'nun beklediği `supplier`, `client`, `invoice_id`, `date`,
`due_date`, `total`, `subtotal`, `total_tax_amount`, `currency`, `VAT_Number`,
`payment_ref`, `iban`, `invoice_lines` ve `full_text_annotation` alanlarını
içerir. Tüm ham DeepSeek JSON'u ayrıca `extraction` anahtarında saklanır.

### Banka hesap ekstresi (`bank_statement`)

`POST /api/extract/bank_statement/2/parse` bir banka hesap ekstresini (PDF veya
görsel) OCR'dan geçirir ve yapılandırılmış ekstre çıkarır. Yanıt, diğer türler
gibi `selected_value` sarmalayıcılı alanlar ve `statement_lines` listesi içerir:

- Başlık: `balance_start`, `balance_end`, `date` (YYYY-MM-DD), `currency`
  (ISO 4217), `bank_name`, `account_number` (IBAN veya hesap no).
- `statement_lines`: her satırda `date`, `amount` (işaretli sayı; giriş pozitif,
  çıkış negatif), `description`, `reference`, `partner_name` ve `balance`
  (varsa satır sonrası bakiye).
- Okunamayan veya belgede bulunmayan alanlar `null` döner; sayısal alanlar
  sayıya, tarihler ISO biçime normalize edilir. Ham DeepSeek JSON'u `extraction`,
  tam OCR metni `full_text_annotation` alanındadır.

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
- Datalab Chandra 2 OCR + DeepSeek fatura, masraf, özgeçmiş ve banka ekstresi çıkarımı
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

`uvicorn app.main:app` yapılandırma deposunu ve yönetim panelini başlatmaz;
`GATEWAY_DB_PATH` bu giriş noktasında yok sayılır (bir uyarı günlüğe yazılır).
Depoyu ve paneli kullanmak için `python -m app.serve` ile başlatın.

### 2. Docker

```bash
docker build -t odoo-ai-gateway:local .
docker run --rm -p 127.0.0.1:8000:8000 \
  -e AI_PROVIDER=openrouter \
  -e AI_API_KEY=... \
  -e TEXT_MODEL=deepseek/deepseek-v4.1-flash-1214 \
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
container'ı `myodoo-internal` ağındadır. Odoo'ya bakan 8000 portu dışarıya açılmaz; yalnızca yönetim paneli
portu (8001) host loopback'ine yayımlanır (bkz. "Yönetim paneli").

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
PublishPort=127.0.0.1:8001:8001
EnvironmentFile=%h/services/odoo-ai-gateway-runtime/gateway.env
Volume=%h/services/myodoo/secrets/openrouter_api_key:/run/secrets/openrouter_api_key:ro,Z
Volume=%h/services/myodoo/secrets/datalab_api_key:/run/secrets/datalab_api_key:ro,Z
Volume=%h/services/myodoo/secrets/gateway_master_key:/run/secrets/gateway_master_key:ro,Z
Volume=%h/services/myodoo/secrets/gateway_admin_password_hash:/run/secrets/gateway_admin_password_hash:ro,Z
Volume=%h/services/odoo-ai-gateway-runtime/data:/data:Z
User=1005:1005
UserNS=keep-id

[Service]
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

`gateway.env` içeriği `deploy/gateway.env.example` dosyasından kopyalanır.
`myodoo-web` ile aynı `myodoo-internal` ağında olmalıdır. Tek publish port,
host loopback'ine bağlı yönetim paneli portudur (`127.0.0.1:8001`); 8000 asla
publish edilmez. Birim dosyasının güncel hali `deploy/myodoo-ai-gateway.container`
dosyasındadır.

## Yönetim paneli

Panel, sağlayıcı bağlantılarını, özellik yönlendirmelerini (model, açık/kapalı,
parametreler), OCR ve genel ayarları yeniden başlatma gerektirmeden değiştirmeyi
sağlar. Arayüz Türkçedir. Odoo tarafında hiçbir değişiklik gerekmez; Odoo 8000
portunu kullanmaya devam eder.

### Öncelik ve rozetler

Her alan için geçerli değer şu sırayla belirlenir (üstteki kazanır):

1. **panel**: panelde kaydedilmiş değer (yalnızca o alanı geçersiz kılar);
2. **ortam**: ortam değişkeni, `.env` veya `gateway.env`;
3. **dosya**: yalnızca anahtarlar için `*_FILE` ile gösterilen secret dosyası;
4. **varsayılan**: koddaki varsayılan.

Paneldeki bir alanı boş bırakıp kaydetmek geçersiz kılmayı kaldırır; sıradaki kaynak
geçerli olur. Her değerin yanında kaynağını gösteren rozet bulunur: `panel`, `ortam`,
`dosya`, `varsayılan`. Başka yerden devralınan değerin yanında "← `<yer>`" yazar
(örneğin embedding anahtarının metin bağlantısından devralınması). Ortam
bağlantıları düzenlenemez; "Panele aktar" ile panele kopyalanır, anahtar yalnızca
siz işaretlerseniz ve şifrelenerek kopyalanır.

Sayfalar: Genel bakış, Bağlantılar, Özellikler, OCR, Ayarlar, Geçmiş.

### Erişim: SSH tüneli

Panel yalnızca `ADMIN_ENABLED=true` ise başlar (varsayılan `false`; değer
`deploy/gateway.env.example` dosyasından gelir). Panel, container içinde `0.0.0.0:8001` üzerinde dinler; quadlet bunu host'ta yalnızca
`127.0.0.1:8001` olarak yayımlar. Kendi makinenizden:

```bash
ssh -L 8001:127.0.0.1:8001 <host>
```

Ardından tarayıcıda `http://127.0.0.1:8001` açın; giriş yalnızca parola ile yapılır (kullanıcı adı yoktur). Yerel
tarafta farklı bir port kullanırsanız (örneğin `-L 9001:127.0.0.1:8001`),
`gateway.env` içindeki `ADMIN_ALLOWED_HOSTS` değerine o host:port çiftini de ekleyin
(varsayılan `127.0.0.1:8001,localhost:8001`) ve container'ı yeniden başlatın.
Listede olmayan `Host` başlığı 403 alır. HTTPS ile çalışan bir kapının arkasına
alırsanız `ADMIN_COOKIE_SECURE=true` yapın.

Kural: 8001 portu yalnızca loopback ve SSH tüneli ile kullanılır. Ortak bir reverse
proxy'nin arkasına konmamalı, loopback dışına publish edilmemelidir.

### Kaynak adresi ölçümü ve giriş sınırlaması

`myodoo-internal` ağındaki diğer container'lar (örneğin Odoo) 8001 portuna
container adresiyle erişebilir; bu yüzden her istekte parola, `Host` ve `Origin`
denetimi uygulanır. Kaynak IP'ye göre izin listesi eklenip eklenmeyeceğini belirlemek
için rootless Podman'in yayımlanmış porttan gelen trafikte container'a hangi kaynak
adresi gösterdiği ölçüldü:

- yayımlanmış porttan gelen istemci adresi container yeniden başlatılmadan önce
  `10.89.3.2`, sonra `10.89.3.3` idi (kararlı değil);
- aynı ağdaki başka bir container `10.89.3.4` olarak görüldü.

Adres kararlı olmadığı için kaynak IP izin listesi **yoktur**; bunun için bir ayar
bulunmaz. Koruma parola, `Host` listesi, `Origin`
denetimi ve loopback yayımıdır.

Sonuç olarak giriş denemesi sınırlaması kaynak adrese göre tutulur ve yayımlanmış port
arkasında tüm istemciler aynı adresi paylaşır. Art arda 5 hatalı girişten sonra
meşru yönetici de en fazla 15 dakikaya kadar engellenebilir (engel 1 dakikayla başlar,
her hatada ikiye katlanır). Bu durumda bekleyin; başarılı giriş sayacı sıfırlar.
Sınırlama bellekte tutulur, container yeniden başlayınca sıfırlanır.

### Ana anahtar ve parola özetini oluşturma

API anahtarları SQLite'ta ana anahtarla şifrelenir. Ana anahtar ve yönetici parola
özeti, imajla ve quadlet'in kullanıcısı olarak oluşturulur (kabukta `%h` yerine `~`).
Komutlar var olan bir dosyanın üzerine yazmaz ve anahtarı ekrana yazdırmaz:

```bash
podman run --rm -it --userns=keep-id --user 1005:1005 \
  -v ~/services/myodoo/secrets:/out:Z \
  localhost/myodoo-ai-gateway:local \
  python -m app.admin gen-master-key --output /out/gateway_master_key

podman run --rm -it --userns=keep-id --user 1005:1005 \
  -v ~/services/myodoo/secrets:/out:Z \
  localhost/myodoo-ai-gateway:local \
  python -m app.admin hash-password --output /out/gateway_admin_password_hash
```

`hash-password` parolayı iki kez, ekrana yansıtmadan sorar; en az 12 karakter
gerekir. Komut var olan dosyanın üzerine yazmaz ve `mv` bind mount'u bozar (aşağıya
bakın); bu yüzden parolayı değiştirmek için:

```bash
podman run --rm -it --userns=keep-id --user 1005:1005 \
  -v ~/services/myodoo/secrets:/out:Z \
  localhost/myodoo-ai-gateway:local \
  python -m app.admin hash-password --output /out/gateway_admin_password_hash.new
cd ~/services/myodoo/secrets
cat gateway_admin_password_hash.new > gateway_admin_password_hash
rm gateway_admin_password_hash.new
```

Parola özeti dosyası her girişte yeniden okunur; yerinde yeniden yazma sonrası
yeniden başlatma gerekmez.

### Veri dizini

SQLite veritabanı container içinde `/data/gateway.db` olarak durur. Host dizini ilk
başlatmadan önce hazırlanmalıdır; quadlet'teki `User=1005:1005` ve `UserNS=keep-id`
nedeniyle dizin uid 1005'e ait olmalı ve kipi `0700` olmalıdır:

```bash
mkdir -p ~/services/odoo-ai-gateway-runtime/data
chmod 0700 ~/services/odoo-ai-gateway-runtime/data
# komutları çalıştıran kullanıcı uid 1005 değilse:
#   sudo chown 1005:1005 ~/services/odoo-ai-gateway-runtime/data
ls -lnd ~/services/odoo-ai-gateway-runtime/data
```

`ls -ln` çıktısında sahip sütununun 1005 olduğunu doğrulayın; keep-id ile host
sahibinin nasıl eşlendiği kurulumdan kuruluma değişebileceği için tahmin etmeyin,
`ls -ln` ile doğrulayın.

### Güncelleme sırası

Yeni quadlet dosyası; veri dizinini, ana anahtar dosyasını ve parola özeti
dosyasını volume olarak bağlar. Bunlardan biri host'ta yoksa podman container'ı
başlatamaz ve Odoo AI kesintiye uğrar. Bu nedenle sıra şöyledir:

1. Veri dizinini oluşturun (`Veri dizini` bölümü).
2. Ana anahtar dosyasını oluşturun (`Ana anahtar ve parola özetini oluşturma`).
3. Parola özeti dosyasını oluşturun (aynı bölüm).
4. Ancak bundan sonra yeni quadlet dosyasını kurun, `systemctl --user daemon-reload`
   çalıştırın ve servisi yeniden başlatın.

### Yedekleme

`/data/gateway.db` (host'ta `~/services/odoo-ai-gateway-runtime/data/gateway.db`) ve
ana anahtar dosyası (`gateway_master_key`) **ayrı yerlerde** saklanır; asla aynı
arşivde tutulmaz. Veritabanını tek başına ele geçiren kişi şifreli anahtarları
çözemez; anahtar kaybolursa kayıtlı API anahtarları geri alınamaz ve panelden yeniden
girilmelidir.

### Ana anahtar döndürme

Sıra önemlidir:

0. Birim, `mv` sonrasındaki 3. adımdaki yeniden başlatmaya kadar eski anahtarla
   çalışmaya devam eder.
1. Eski anahtarı yedekleyin, sonra yeni anahtar için yer açın ve yeni anahtarı üretin
   (komut var olan dosyanın üzerine yazmaz):

   ```bash
   cd ~/services/myodoo/secrets
   mv gateway_master_key gateway_master_key_previous
   podman run --rm -it --userns=keep-id --user 1005:1005 \
     -v ~/services/myodoo/secrets:/out:Z \
     localhost/myodoo-ai-gateway:local \
     python -m app.admin gen-master-key --output /out/gateway_master_key
   ```

2. Quadlet'e eski anahtarı da salt okunur bağlayın ve `gateway.env` içinde yolunu verin:

   ```ini
   Volume=%h/services/myodoo/secrets/gateway_master_key_previous:/run/secrets/gateway_master_key_previous:ro,Z
   ```

   ```dotenv
   GATEWAY_MASTER_KEY_PREVIOUS_FILE=/run/secrets/gateway_master_key_previous
   ```

3. Birimi yeniden başlatın (`systemctl --user daemon-reload` ve
   `systemctl --user restart myodoo-ai-gateway`).
4. Yeniden şifreleyin; çıktı, yeniden şifrelenen kayıt sayısıdır:

   ```bash
   podman exec myodoo-ai-gateway python -m app.admin rotate-master-key
   ```

   Bazı anahtarlar çözülemezse komut hiçbir şeyi değiştirmeden hata verir.
5. 3. adımdaki yeniden başlatma yeni anahtarı zaten yüklediği için ek bir okutma
   gerekmez; anahtar dosyalarını sonradan yerinde değiştirirseniz panelde
   **"Ortam dosyalarını yeniden oku"** düğmesi (veya yeniden başlatma) kullanılır.
6. `Volume=...gateway_master_key_previous` satırını ve
   `GATEWAY_MASTER_KEY_PREVIOUS_FILE` değişkenini kaldırın, birimi yeniden başlatın.
   Eski anahtar dosyasını, yedekleri doğruladıktan sonra silin.

### Secret dosyalarını yerinde yeniden yazma

Tek dosya bind mount'u dosyanın inode'unu izler. `mv` veya değiştirerek kopyalama
yeni inode oluşturur ve container eski içeriği görmeye devam eder. Bu yüzden mevcut
bir secret dosyası (API anahtarı, parola özeti) yerinde yeniden yazılır:

```bash
cat yeni_anahtar > ~/services/myodoo/secrets/openrouter_api_key
```

Ardından panelde **"Ortam dosyalarını yeniden oku"** düğmesine basın. Bu işlem
`*_FILE` secret dosyalarını ve ana anahtar dosyalarını yeniden okur. Ortam
değişkenleri (`gateway.env`) için container'ın yeniden başlatılması gerekir.
`gen-master-key` ve `hash-password` var olan dosyayı ezmediği için yeni bir `.new`
dosyasına yazılıp `cat yeni > mevcut` ile yerinde kopyalanır ve `.new` silinir
(parola için yukarıdaki örnek; ana anahtar için "Ana anahtar döndürme").

### Anahtarlarla çalışma kuralları

- Kayıtlı anahtarlar kaydedildikten sonra hiçbir yerde gösterilmez. Anahtar alanı
  her zaman boş gelir; yanında yalnızca durum yazar ("Anahtar kayıtlı", "Anahtar
  dosyadan", "Anahtar ortamdan", "Anahtar yok", "Anahtar çözülemedi").
- Alanı boş bırakıp kaydetmek anahtarı değiştirmez. Yeni bir anahtar yazıp kaydetmek
  onu değiştirir. Silmek için ayrı "Kayıtlı anahtarı sil" düğmesi vardır.
- Bağlantı testi, formdaki (henüz kaydedilmemiş) değerlerle çalışır. Anahtar alanı
  boş ve temel URL değiştirilmişse test, kayıtlı/geçerli anahtarı yeni URL'ye
  gönderir; bu yüzden URL'yi yalnızca güvendiğiniz bir sağlayıcıya çevirin. Test
  sonucu yalnızca durum kodu, süre ve kısaltılmış, temizlenmiş mesajı içerir.
- Embedding modeli, boyutu veya temel URL'si değişirse panel, Odoo'daki saklı
  vektörlerin kullanılamaz hale geleceğini belirten bir onay ister.
- Değişiklik geçmişi (Geçmiş sayfası) model adı, temel URL gibi alanların eski ve yeni
  değerlerini tutar; anahtarlar için yalnızca "kaydedildi/değiştirildi/silindi" yazar.

## Test

```bash
uv run --no-project --python 3.12 --with-requirements requirements-dev.txt python -m pytest -q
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

- Metin, embedding ve STT anahtarı `/run/secrets/openrouter_api_key` (veya
  `OPENROUTER_API_KEY` ortam değişkeni), OCR anahtarı `/run/secrets/datalab_api_key`
  üzerinden okunur. Doğrudan DeepSeek profili kullanılırsa ayrı
  `/run/secrets/deepseek_api_key` mount edilir (varsayılan değildir).
- Rootless Podman'de secret dosyaları `odoo:odoo 640` olabilir; container
  `User=1005:1005` + `UserNS=keep-id` ile host `odoo` kullanıcısına eşlenir.
- Odoo'ya bakan 8000 portu dışarıya açılmaz; yalnızca `myodoo-internal` ağından erişilir.
  Yönetim paneli (8001) yalnızca host loopback'inde yayımlanır; ayrıntılar "Yönetim paneli" bölümünde.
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
