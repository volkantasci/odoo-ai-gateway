# Gateway admin UI: design

Sub-project A, step G2. Repository `odoo-ai-gateway`, based on commit `032dcb0` (`master`).
Status: final spec for checkpoint G2. It replaces the G1 draft (`g1-design-draft.md`) and applies
the owner's decisions of 2026-11-07.

## 1. Goal and scope

An administration UI for the gateway. One administrator, reaching the UI over an SSH tunnel, can:

- see the effective configuration of every feature, and where each value comes from;
- change providers, base URLs, keys, models and parameters, with the change in effect without a
  restart;
- store provider keys encrypted, never shown again after saving;
- test a connection before or after saving;
- read a history of changes.

The Odoo-facing behaviour of the gateway does not change. With no store configured, the gateway
behaves exactly as it does at `032dcb0`.

## 2. Owner decisions (G1, 2026-11-07)

| # | Question | Decision | Where applied |
|---|---|---|---|
| Q1 | Precedence | A value saved in the store overrides the environment field by field. Clearing it falls back to the environment, then the file, then the default. Every value shows its source. | §4.5 |
| Q2 | Configuration shape | Named connections plus one route per feature. | §4.1–4.3 |
| Q3 | Admin server | A second uvicorn server in the same process. | §7.1 |
| Q4 | Exposure | SSH tunnel with `PublishPort=127.0.0.1:8001:8001`. G3 checks which source address rootless Podman presents for published-port traffic and adds a source-IP allowlist only if that address is stable. Authentication and the Host and Origin checks apply in every case. | §7.2 |
| Q5 | Admin credential | An argon2id hash in a secret file, created with a CLI. | §7.3 |
| Q6 | First-run migration | "Take over into store" copies a secret-file key, encrypted, only when the admin ticks a box. | §4.7 |
| Q7 | Master key | A separate 32-byte secret file, mounted like the existing secrets. | §6.3 |
| Q8 | Change history | Old and new values for non-secret fields (model names, base URLs, timeouts, params). Keys only as set, replaced or removed, never their values. | §8 |
| — | UI language | Turkish. | §7.5 |
| Q9 | Deviations found in G3, approved 2026-11-07 | `Referrer-Policy` is `same-origin`, not `no-referrer`. Connection tests, the Datalab success statuses, the login throttle response, and the start-up and validation behaviour were brought in line with the implementation. | §7.3, §7.7, §4.1, §4.5, §4.8, §7.1, §13 |

## 3. Current state (at `032dcb0`)

### 3.1 Size and dependencies

- Seven modules in `app/`, about 1,780 lines. Five test files, 25 tests.
- Runtime dependencies: FastAPI, uvicorn[standard], httpx, pydantic, pydantic-settings.
- Nothing the admin UI needs is installed: no Jinja2, python-multipart, cryptography, password
  hashing or database library. No templates, static files, middleware or authentication exist.

### 3.2 Configuration

- One `Settings(BaseSettings)` class (`app/config.py:16`). Matching is case-insensitive; it also
  reads `.env` from the working directory.
- Keys are `SecretStr`. Each has a direct field and a `*_file` field; the direct value wins over the
  file (`config.py:142-208`). The Datalab key file defaults to `/run/secrets/datalab_api_key`.
- Inheritance: embeddings fall back to the text key and base URL when the provider names match
  (`config.py:163-186`); invoice extraction falls back to `text_model` (`config.py:194-196`).
- Built-in base URLs exist for `deepseek`, `openrouter` and `openai` (`config.py:9-13`). Any other
  provider needs an explicit base URL.
- `max_request_bytes` (`config.py:114`) is defined but read nowhere.

### 3.3 Configuration is read once

- `get_settings()` is cached; `create_app()` captures it once (`main.py:35`).
- The lifespan builds one `GatewayService` (`main.py:40`), whose constructor builds every client.
  Each client copies its key and base URL at construction and owns one `httpx.AsyncClient`.
- Rotating a key file therefore needs a container restart today.
- Per-request code still reads the settings object: `build_completion_request`
  (`protocol.py:266-327`), `callback_url` (`protocol.py:412`), and the OCR mode, webhook and
  extraction settings (`ocr.py`, `datalab.py`).

### 3.4 Providers and features

- Text: one `ChatClient` (`provider.py:19`) for `chat/completions`, with retries. The model is
  `text_model`, or `text_reasoning_model` for `boost_reasoning` without tools (`protocol.py:302`).
- Embeddings, transcription and image: one `OpenAICompatibleClient` each (`service.py:57-90`).
  Embeddings and transcription get OpenRouter headers when their provider is `openrouter`; the
  image client never gets them.
- OCR: Datalab performs OCR (`datalab.py`); extraction reuses the text `ChatClient` with
  `invoice_extraction_model_effective`. Jobs live in memory in `OCRService.jobs` (`ocr.py:165`).
- The OpenRouter header code exists twice (`provider.py:48-52`, `service.py:30-38`).

### 3.5 Logging and key exposure

- Keys and `Authorization` headers are not logged.
- Provider error bodies (up to 400 characters in `provider.py:84-88`, 500 in `datalab.py`) go into
  `ProviderError`, which is logged, returned to Odoo and sent as `llm_error` in callbacks. Some
  providers echo key fragments in 401 bodies. Nothing scrubs them.
- `LOG_PROMPTS=true` logs prompts at DEBUG level.
- `/healthz` is unauthenticated and shows provider names, models and whether keys are configured,
  never key values.

### 3.6 Packaging and deployment

- `Dockerfile`: `python:3.12-slim`, user `app` (uid 10001), single uvicorn worker on
  `0.0.0.0:8000` with `--proxy-headers --forwarded-allow-ips=*`, healthcheck on `/healthz`.
- Quadlet `deploy/myodoo-ai-gateway.container`: network `myodoo-internal`, environment file
  `%h/services/odoo-ai-gateway-runtime/gateway.env`, three read-only secret bind mounts under
  `/run/secrets/`, `User=1005:1005` with `UserNS=keep-id`, no published port, no data volume.
- `.dockerignore` excludes `tests/` and `scripts/` from the image.

### 3.7 Tests

- pytest with pytest-asyncio (`asyncio_mode = "auto"`) and FastAPI `TestClient`. Tests build
  `Settings(...)` directly and replace clients with fakes. No test makes a network call.
- The local virtual environment runs Python 3.14.8 and gives 25 passed with 38 pytest-asyncio
  deprecation warnings. The image runs Python 3.12; under Python 3.12 (uv) the suite also gives
  25 passed.

## 4. Configuration model

### 4.1 Connections

A connection is a named provider endpoint.

| Field | Meaning |
|---|---|
| `id` | Slug, `[a-z0-9][a-z0-9-]{0,39}`. Store ids never start with `env:`, and `new` is reserved because `/connections/new` opens the create form. |
| `kind` | `deepseek`, `openrouter`, `openai`, `openai_compatible` or `datalab`. |
| `display_name` | Free text for the UI. |
| `base_url` | Optional. Without it, the kind's built-in URL applies (§4.6). |
| `api_key` | Encrypted in the store; write-only in the UI. |
| `openrouter_referer`, `openrouter_title` | Sent as `HTTP-Referer` and `X-OpenRouter-Title`; only for kind `openrouter`. |
| `enabled` | A disabled connection cannot be selected by a route; a route that uses it is rejected at save time. |
| `env_fallback` | Optional id of an environment connection (§4.4). Empty fields of this connection fall back to that connection's values. Set by "Take over into store" (§4.7). |

Several routes may share one connection.

### 4.2 Feature routes

One route per gateway feature. A route has `connection`, `model`, `enabled` and typed `params`.
Feature keys are strings, so later features only add rows.

| Feature key | Connection (environment default) | Model (environment) | Enabled (environment) | Params (environment field) |
|---|---|---|---|---|
| `chat` | `env:text` | `text_model` | always on | `temperature`, `max_tokens`, `retries` (`max_provider_retries`) |
| `chat.reasoning` | same connection as `chat` | `text_reasoning_model` | on when the model is non-empty | — |
| `embeddings` | `env:embeddings` | `embeddings_model` | `embeddings_enabled` | `dimensions`, `allow_truncate`, `input_type` |
| `transcription` | `env:transcription` | `transcription_model` | `transcription_enabled` | — |
| `image` | `env:image` | `image_model` | `image_generation_enabled` | — |
| `ocr.engine` | `env:datalab` | — | `ocr_enabled` | `mode` (`datalab_ocr_mode`), `timeout_seconds` (`datalab_timeout_seconds`), `poll_interval_seconds` (`datalab_poll_interval_seconds`) |
| `ocr.extract.invoice` | same connection as `chat` | `invoice_extraction_model`, else the effective `chat` model | always on | `max_tokens` (`invoice_extraction_max_tokens`) |

Rules:

- `chat.reasoning` and `ocr.extract.invoice` follow the `chat` connection unless their own
  connection is set.
- `ocr.engine` accepts only `datalab` connections; every other route rejects `datalab`
  connections.
- `ocr.extract.invoice` uses its own chat client when its connection differs from `chat`'s, and
  shares `chat`'s client otherwise (today's behaviour).
- Reserved for later work, not created now: `ocr.extract.<type>`, `olg.chat`, `olg.placeholder`.

### 4.3 Global settings

Editable in the UI; stored as key–value overrides.

| Key | Environment field |
|---|---|
| `request_timeout_seconds` | `request_timeout_seconds` |
| `connect_timeout_seconds` | `connect_timeout_seconds` |
| `odoo_webhook_base_url` | `odoo_webhook_base_url` |
| `odoo_webhook_path` | `odoo_webhook_path` |
| `callback_timeout_seconds` | `callback_timeout_seconds` |
| `callback_retries` | `callback_retries` |
| `ocr_webhook_enabled` | `ocr_webhook_enabled` |
| `ocr_webhook_timeout_seconds` | `ocr_webhook_timeout_seconds` |
| `allow_inline_images` | `allow_inline_images` |

`max_request_bytes` stays an environment field and is not shown, because nothing reads it.

### 4.4 Bootstrap settings and environment connections

Bootstrap settings stay in the environment and are never editable in the UI. They are new fields
of `Settings`:

| Field (env name) | Default | Meaning |
|---|---|---|
| `log_level`, `log_prompts` | unchanged | Prompt logging is a privacy switch and must not be one click away. |
| `public_host` (`PUBLIC_HOST`) | `0.0.0.0` | Bind address of the Odoo-facing server. |
| `public_port` (`PUBLIC_PORT`) | `8000` | Port of the Odoo-facing server. |
| `admin_enabled` (`ADMIN_ENABLED`) | `false` | Starts the admin server. |
| `admin_host` (`ADMIN_HOST`) | `127.0.0.1` | Bind address of the admin server; the container sets `0.0.0.0`. |
| `admin_port` (`ADMIN_PORT`) | `8001` | Port of the admin server. |
| `admin_allowed_hosts` (`ADMIN_ALLOWED_HOSTS`) | `127.0.0.1:8001,localhost:8001` | Comma-separated `Host` header values the admin server accepts. |
| `admin_cookie_secure` (`ADMIN_COOKIE_SECURE`) | `false` | Adds `Secure` to the session cookie. |
| `gateway_db_path` (`GATEWAY_DB_PATH`) | unset | SQLite store. Unset means no store. |
| `gateway_master_key_file` (`GATEWAY_MASTER_KEY_FILE`) | `/run/secrets/gateway_master_key` | Current master key. |
| `gateway_master_key_previous_file` (`GATEWAY_MASTER_KEY_PREVIOUS_FILE`) | unset | Previous master key during rotation. |
| `gateway_admin_password_hash_file` (`GATEWAY_ADMIN_PASSWORD_HASH_FILE`) | `/run/secrets/gateway_admin_password_hash` | argon2id hash of the admin password. |

The environment produces five read-only connections. They are never stored.

| Id | Kind | Base URL | Key | OpenRouter headers |
|---|---|---|---|---|
| `env:text` | `provider_name` | `chat_base_url` | `chat_api_key` | when the kind is `openrouter` |
| `env:embeddings` | `embeddings_provider_name` | `embeddings_base_url_effective` | `embeddings_api_key_effective` | when the kind is `openrouter` |
| `env:transcription` | `transcription_provider`, as written | `transcription_base_url` | `transcription_api_key_effective` | when the kind is `openrouter` |
| `env:image` | `image_provider`, as written | `image_base_url` | `image_api_key_effective` | never |
| `env:datalab` | `datalab` | `datalab_base_url` | `datalab_key` | never |

Each column reproduces what today's clients receive, including the embeddings inheritance and the
missing headers on the image client. Environment connections keep the provider string exactly as
today's code uses it; only store connections are restricted to the kinds in §4.1.

### 4.5 Resolution and precedence

A pure function resolves the effective configuration:

```
resolve(settings: Settings, snapshot: StoreSnapshot | None, keyring: Keyring | None) -> ResolveResult
```

`ResolveResult` holds either a frozen `RuntimeConfig` or a list of validation errors, plus the
source of every value.

**Precedence, per field, highest first:**

1. **store**: a value saved in the store;
2. **env**: a value set in the environment, in `.env` or passed to `Settings(...)`;
3. **file**: for keys only, the contents of the `*_FILE` secret file;
4. **default**: the code default.

Clearing a stored value removes the override, and the next source in the list applies.

**Field-by-field rules:**

- Route fields (`connection`, `model`, `enabled`, each param) and global settings are overridden
  one by one. Fields the store leaves empty keep their environment value.
- A store connection's own fields are store values. An empty `base_url`, `api_key` or OpenRouter
  header falls back to the connection named in `env_fallback`, which resolves env, then file, then
  default. Without `env_fallback`, an empty `base_url` uses the kind's built-in URL (§4.6) and an
  empty key means "no key".
- Environment connections cannot be edited; the admin takes them over (§4.7).

**Sources:** every resolved value carries a source: `store`, `env`, `file` or `default`. A value
taken from another place, such as the embeddings key inherited from `env:text` or the extraction
model inherited from `chat`, also names that place. The UI shows the source as a badge (§7.5).

**Validation.** The resolver rejects:

- a route that points to a missing or disabled connection;
- a `datalab` connection on a non-OCR route, or a non-`datalab` connection on `ocr.engine`;
- a connection of kind `openai_compatible`, or an unknown environment provider, without a base URL
  on an enabled route;
- a param outside its type or range: positive timeouts, `max_tokens >= 1`, `retries` and
  `callback_retries` between 1 and 10, `dimensions >= 1`, `temperature` between 0 and 2,
  `mode` one of `fast`, `balanced`, `accurate`;
- a base URL that is not `http` or `https`, has no host, or has a port that is not a number in
  range (for example `http://host:80a`);
- on an `openrouter` connection, a Referer or Title that contains anything other than printable
  ASCII, or a Referer that is not an `http` or `https` URL (a non-ASCII header value would make
  every request on that connection fail).

A missing key is not an error; requests fail as they do today, with "API anahtarı yapılandırılmadı".

### 4.6 Built-in base URLs

`deepseek`: `https://api.deepseek.com/v1`; `openrouter`: `https://openrouter.ai/api/v1`;
`openai`: `https://api.openai.com/v1`; `datalab`: `https://www.datalab.to`. `openai_compatible` has
none.

### 4.7 First-run migration ("Take over into store")

- Nothing is copied automatically. An empty store gives the environment configuration.
- Each environment connection offers **"Panele aktar"** ("Take over into store"). It creates a
  store connection with a new id, the same kind (a kind outside §4.1 becomes `openai_compatible`)
  and display name, `env_fallback` set to the
  environment connection, and empty fields, so every value keeps resolving from the environment.
  Every route whose environment default is that connection is pointed at the new connection in the
  same transaction; routes that follow `chat` keep following it.
- A tick box, unticked by default, **"Anahtarı da şifreli olarak panele kopyala"**, copies the
  currently resolved key (from env or file) into the store, encrypted. It is refused when the
  master key is missing. The audit row records `api_key: set` with `via: takeover`.
- After a key has been copied, the admin can remove the secret file from the quadlet.

### 4.8 Start-up

- With `GATEWAY_DB_PATH` unset, the store is not used and the gateway is environment-only. This is
  today's behaviour, and it holds whether or not the admin server is enabled; the admin server
  needs the store, so it refuses to start without one (§7.1).
- If `GATEWAY_DB_PATH` is set but the store cannot be opened, `app.serve` logs one error line with
  the exception class and errno, runs environment-only, and does not start the admin server.
- `uvicorn app.main:app` ignores `GATEWAY_DB_PATH` and logs a warning saying so.
- With a store, the gateway resolves environment plus store. If that fails validation, the
  gateway logs one error line, starts on the environment-only configuration and the overview page
  shows a banner. If the environment-only configuration also fails, start-up fails as it does
  today.

## 5. Changes without restart

### 5.1 Runtime bundle

`GatewayService` becomes a bundle built from one `RuntimeConfig`. It holds the chat client(s), the
embeddings, transcription and image clients, the `OCRService` with its `DatalabClient`, the
callback client and their `httpx.AsyncClient`s. A `RuntimeRegistry` on `app.state.registry` holds
the current bundle and a generation number that rises by one per build.

`app.state.service` remains an alias of the current bundle and is updated on every swap.

### 5.2 Pinning

- Each Odoo request takes one lease on the current bundle and uses that bundle to the end. A
  request never mixes an old key with a new model.
- An async completion keeps the lease of the request that scheduled it until its callback has
  finished.
- An OCR job runs on the bundle that accepted it. A bundle counts as busy while it has leases or
  running OCR tasks.

### 5.3 Apply

All admin writes and rebuilds run under one `asyncio.Lock` in the registry:

1. Build the candidate snapshot: the current store snapshot with the change applied in memory.
2. Resolve it. On validation errors, nothing is written; the UI shows the errors, and the audit log
   records `rejected:<reason>`.
3. Write the change, bump `config_version` and append the audit row in one SQLite transaction. If
   the write fails (for example a locked or read-only database), nothing is applied, the old bundle
   stays and the UI shows a Turkish error.
4. Build the new bundle and swap the reference. In single-threaded asyncio this is one assignment.
5. Retire the old bundle (§5.4).

Readers never lock. Changes take effect in milliseconds because the admin server shares the
process (§7.1). There is no polling of `config_version`.

### 5.4 Retiring a bundle

- The registry closes the old bundle's clients when it is no longer busy, checking once a second.
- At the latest it closes them after a grace period of
  `2 × max(request_timeout_seconds, datalab_timeout_seconds) + 60 s`, taken from the old bundle's
  configuration (420 s with the defaults). Work still running then fails with a JSON-RPC error.
- On shutdown, all bundles are closed and their tasks cancelled, as today.

### 5.5 OCR job state

`OCRService.jobs` moves into an `InMemoryJobStore` (a `dict` subclass) held by the registry and
shared by every bundle. A swap therefore loses no job. This is also the extension point for
persistent OCR jobs later.

### 5.6 Reloading secret files

The **"Ortam dosyalarını yeniden oku"** ("Reload environment files") action re-reads the `*_FILE`
secret files and the master key files and rebuilds the bundle. Environment variables still need a
restart. A single-file bind mount follows the file's inode, so the runbook tells the owner to
rewrite secret files in place rather than replace them.

## 6. Storage and encryption

### 6.1 File

- `GATEWAY_DB_PATH`, `/data/gateway.db` in the container, on a host volume
  `%h/services/odoo-ai-gateway-runtime/data:/data:Z`.
- `journal_mode=WAL`, `foreign_keys=ON`; the database file is created with mode `0600`.
- stdlib `sqlite3`, one short-lived connection per operation, run through `asyncio.to_thread`.
- A hand-written `schema_version` runner creates and migrates the schema on start-up. No ORM, no
  Alembic.

### 6.2 Schema (version 1)

```sql
meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)        -- schema_version, config_version
connections(id TEXT PRIMARY KEY, kind TEXT NOT NULL, display_name TEXT,
            base_url TEXT, openrouter_referer TEXT, openrouter_title TEXT,
            env_fallback TEXT,
            api_key_ct BLOB, api_key_nonce BLOB, api_key_kid TEXT, api_key_set_at TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)
feature_routes(feature TEXT PRIMARY KEY,
               connection_id TEXT REFERENCES connections(id) ON DELETE RESTRICT,
               model TEXT, enabled INTEGER, params_json TEXT NOT NULL DEFAULT '{}',
               updated_at TEXT NOT NULL)
settings(key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL)
audit_log(id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, source_ip TEXT,
          action TEXT NOT NULL, entity TEXT NOT NULL, entity_id TEXT,
          changes_json TEXT NOT NULL DEFAULT '[]', outcome TEXT NOT NULL)
admin_sessions(token_hash BLOB PRIMARY KEY, csrf_token TEXT NOT NULL,
               created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, expires_at TEXT NOT NULL,
               source_ip TEXT, user_agent TEXT)
```

- In `feature_routes`, `NULL` columns and keys absent from `params_json` mean "no override".
  `connection_id = NULL` means the environment default from §4.2.
- A row in `settings` is an override; deleting it clears the override.
- Times are ISO 8601 UTC strings.

### 6.3 Encryption at rest

- AES-256-GCM (`cryptography`'s `AESGCM`), a random 96-bit nonce per write.
- Associated data: `"connection:" + id + ":api_key"`. A ciphertext copied to another row does not
  decrypt.
- **Master key:** 32 random bytes, base64-encoded, in the file named by
  `GATEWAY_MASTER_KEY_FILE`, mounted read-only like the existing secrets. It is never in the
  database or the environment. Its key id (`kid`) is the first 8 hex characters of the SHA-256 of
  the raw key.
- **Previous key:** `GATEWAY_MASTER_KEY_PREVIOUS_FILE` is optional. Decryption picks the key whose
  `kid` matches the row.
- **Missing, unreadable or malformed master key** (anything but 32 bytes after base64 decoding):
  the gateway starts. Encrypted keys count as absent, so each
  falls back as in §4.5. The overview shows a warning and the log carries one line. Saving or
  copying a key is refused.
- **Rotation:** `python -m app.admin rotate-master-key` re-encrypts every row to the current key in
  one transaction and prints only the number of rows. The runbook (§10) covers the sequence.
- **Lost master key:** the stored keys must be entered again. Environment fallbacks keep serving
  meanwhile.

### 6.4 CLI (`python -m app.admin`)

| Command | Effect |
|---|---|
| `gen-master-key --output PATH` | Writes 32 random bytes, base64, to `PATH` with mode `0600`. Refuses to overwrite. Never prints the key. |
| `hash-password --output PATH` | Reads the password twice from a no-echo prompt, writes its argon2id hash to `PATH` with mode `0600`. Refuses to overwrite. Rejects passwords under 12 characters. |
| `rotate-master-key` | Uses `GATEWAY_DB_PATH` and both master key files from the environment. Re-encrypts, records an audit row with actor `cli`, prints the row count. |

## 7. Admin app

### 7.1 Process

- A new entrypoint `python -m app.serve` builds the Odoo-facing app (`create_app`) and, when
  `ADMIN_ENABLED=true`, the admin app (`create_admin_app`). Both share one `RuntimeRegistry` and one
  store. It runs both `uvicorn.Server`s with `asyncio.gather` on one event loop.
- `app.serve` installs its own SIGINT and SIGTERM handlers that stop both servers; the servers'
  own signal capture is disabled.
- `log_config=None` is passed to both uvicorn configs, so all records, including access logs, go
  through the root logger and its scrubbing filter (§9).
- The Odoo-facing server keeps today's `proxy_headers=True, forwarded_allow_ips="*"`. The admin
  server uses `proxy_headers=False`, so the throttle sees the real peer address.
- If `ADMIN_ENABLED=true` but the store path, the store or the password hash file is missing, the
  admin server does not start, one error line is logged, and the Odoo-facing server runs alone.
  The same holds if the admin server fails to bind its port: the failure is logged and port 8000
  keeps running.
- `ADMIN_ENABLED=false` (the default) makes `app.serve` behave like today's single server.
  `uvicorn app.main:app` keeps working.
- The two apps are separate FastAPI instances. No admin route exists on the Odoo-facing port, and
  no Odoo route exists on the admin port.

### 7.2 Exposure

- Inside the container the admin server binds `0.0.0.0:8001` (`ADMIN_HOST=0.0.0.0`).
- The quadlet publishes it on host loopback only: `PublishPort=127.0.0.1:8001:8001`.
- Access: `ssh -L 8001:127.0.0.1:8001 <host>`, then `http://127.0.0.1:8001` in the browser.
- `myodoo-internal` peers, such as the Odoo container, can still reach port 8001 by container
  address. These controls therefore apply to every admin request:
  - authentication (§7.3);
  - a strict `Host` allowlist (`ADMIN_ALLOWED_HOSTS`), which also defeats DNS rebinding; any other
    `Host` gives 403;
  - on every non-GET request, an `Origin` header equal to `http://` or `https://` plus an allowed
    host; a missing or foreign `Origin` gives 403.
- **Source-IP allowlist (conditional).** G3 measures which source address rootless Podman
  presents to the container for published-port traffic on a bridge network. The address is stable
  if it is identical across repeated requests and a container restart, and differs from the
  address of a peer container on the same network. Only then G3 adds `ADMIN_ALLOWED_SOURCES`
  (comma-separated IPs or CIDRs; empty means no check), checked on every admin request, with 403
  for any other peer. G3 records the measurement in the README either way.

### 7.3 Authentication

- **Credential:** the argon2id hash (`argon2-cffi`) read from `GATEWAY_ADMIN_PASSWORD_HASH_FILE`.
  The username is fixed: `admin`. The hash file is re-read on each login attempt, so replacing it
  needs no restart. An unreadable or invalid file makes the login fail and logs a rate-limited
  warning.
- **Throttle:** after 5 failures within 15 minutes from one source address, further attempts from
  that address are refused for 1 minute, doubling with each further failure up to 15 minutes. A
  success resets the counter. State is in memory. A refused attempt gets the login page with status
  429 and a `Retry-After` header (seconds). Every client behind the published port reaches the
  container from the same source address, so failed logins from anyone block the real
  administrator too, for up to 15 minutes. The admin port therefore stays on loopback behind an
  SSH tunnel and is never put behind a shared proxy.
- **Session:**
  - a 256-bit random token in cookie `gw_admin`, `HttpOnly`, `SameSite=Strict`, `Path=/`, and
    `Secure` when `ADMIN_COOKIE_SECURE=true`;
  - only the SHA-256 of the token is stored in `admin_sessions`;
  - idle timeout 30 minutes, absolute timeout 12 hours; a new token at every login;
  - logout deletes the row; expired rows are deleted on login.
- **CSRF:** a synchronizer token per session, checked on every non-GET request. Forms send it as a
  hidden field `csrf_token`; HTMX sends it as header `X-CSRF-Token`, set once on `<body>` with
  `hx-headers`. A missing or wrong token gives 403.
- **Unauthenticated requests:** a page request redirects to `/login` (303); an HTMX request
  (`HX-Request: true`) gets 401 with `HX-Redirect: /login`, so no login page lands inside a
  partial. The login form uses a pre-session CSRF token in
  a short-lived cookie.
- **Response headers on every admin response:**
  `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; frame-ancestors 'none'; form-action 'self'`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, `Cache-Control: no-store`.
  The owner approved `same-origin` on 2026-11-07 in place of `no-referrer`: under `no-referrer`,
  Chromium sends `Origin: null` for plain form POSTs, so the Origin check (§7.2) would block login
  and logout, while `same-origin` still sends no Referer to other origins.

### 7.4 Front end

- Jinja2 templates with HTMX partials. No inline scripts or styles.
- HTMX 2.0.4 is vendored as `app/admin/static/htmx.min.js`, with its source URL and SHA-256 in
  `app/admin/static/VENDOR.md`. No CDN. HTMX's indicator styles are turned off through the
  `htmx-config` meta tag so the CSP holds.
- One small stylesheet, `app/admin/static/admin.css`.

### 7.5 Pages (Turkish UI)

All user-visible text is Turkish. Source badges: `panel` (store), `ortam` (env), `dosya` (file),
`varsayılan` (default). An inherited value adds "← `<yer>`".

| Path | Page | Content |
|---|---|---|
| `GET/POST /login` | Giriş | Password form. |
| `POST /logout` | — | Ends the session. |
| `GET /` | Genel bakış | Effective configuration of every feature and global setting with badges; generation and in-flight count of the current bundle; `config_version`; last test result per connection; banners for a missing master key or a store that failed validation. |
| `GET /connections`, `GET /connections/new`, `POST /connections`, `GET/POST /connections/{id}`, `POST /connections/{id}/delete`, `POST /connections/{id}/remove-key`, `POST /connections/{id}/takeover` | Bağlantılar | List of environment and store connections; create, edit, enable/disable, delete. Delete is refused while a route uses the connection. Take-over on environment connections only. |
| `GET /features`, `POST /features/{feature}` | Özellikler | One form per route: connection, model (free text), enabled, params. |
| `GET /ocr` | OCR | The `ocr.engine` and `ocr.extract.invoice` routes and the OCR webhook settings, posting to the same handlers as the Features and Settings pages. |
| `GET/POST /settings` | Ayarlar | The global settings of §4.3. |
| `POST /reload-env` | — | Reloads secret files (§5.6). |
| `POST /connections/{id}/test`, `POST /features/{feature}/test` | — | Connection test (§7.7), returns an HTMX partial. |
| `GET /history` | Geçmiş | Audit log, newest first, 50 rows per page (`?page=N`). |

**Form semantics** (one rule for every non-key field):

- An input shows the stored override, or is empty when there is none. Its placeholder shows the
  value that applies without an override, with its badge.
- Submitting a value stores it as an override. Submitting an empty input clears the override.
- Booleans are a three-way choice: "Ortamdan (<değer>)", "Açık", "Kapalı".

**Embeddings guard.** A save that changes the effective embeddings model, dimensions or base URL
is refused unless the form carries `confirm_embeddings_change=1`. The refusal returns a partial that
explains, in Turkish, that Odoo's stored vectors become unusable, and offers the confirming submit.
The check runs on the server.

### 7.6 Write-only key field

- The key input is always rendered empty:
  `<input type="password" name="api_key" value="" autocomplete="new-password">`.
- A status line next to it shows one of: "Anahtar kayıtlı · <time> · kaynak: panel",
  "Anahtar dosyadan: `<path>`", "Anahtar ortamdan", "Anahtar çözülemedi (ana anahtar yok)",
  "Anahtar yok". The file path is shown; file contents are never read for display.
- **Replace:** typing a key and saving stores it, with surrounding whitespace stripped as for
  secret files. An empty or whitespace-only key input means "unchanged".
- **Remove:** a separate button, "Kayıtlı anahtarı sil", with confirmation. The key then falls back
  as in §4.5.

### 7.7 Connection tests

The test runs against a candidate built from the submitted form, or from the saved configuration
when nothing is submitted. An empty key input uses the currently resolved key. Results show the
HTTP status, the latency and a scrubbed message of at most 200 characters, never the raw body.

| Target | Request | Success |
|---|---|---|
| chat route (`chat`, `chat.reasoning`, `ocr.extract.invoice`) | `POST chat/completions` with one user message and `max_tokens: 1` | 2xx |
| `embeddings` route | `POST embeddings` with one short input | 2xx and the vector length equals the effective `dimensions` |
| `transcription`, `image` routes | `GET models` | 2xx |
| OpenAI-compatible connection tested on its own (kinds `deepseek`, `openrouter`, `openai`, `openai_compatible`) | `GET models` | 2xx |
| `datalab` connection or `ocr.engine` | `GET api/v1/convert/00000000000000000000000000000000` with `X-Api-Key` | 2xx, 400 or 404; 401 and 403 are failures, and so is every other status |

A test started from a connection (not from a feature route) uses `GET models` for every kind except
`datalab`, which uses the Datalab request; it sends no chat request. The Datalab check has never been
confirmed against the real service: that 400 or 404 answers a valid key and 401 or 403 a wrong one is an
assumption (§13, item 7). The test without a Datalab key fails without sending a request. The
message is a fixed Turkish phrase chosen from the status. The request timeout is the global timeout,
capped at 20 seconds. Each test is recorded in the audit log with its result only. The last result
per connection is kept in memory for the overview.

## 8. Change history

- **Each row:** UTC time, actor (`admin` or `cli`), source IP, action, entity and id, changes,
  outcome (`ok` or `rejected:<reason>`).
- **Changes** (`changes_json`) is a list of entries:
  - non-secret fields: `{"field": "model", "old": "a", "new": "b"}`, where `old` or `new` is
    `null` when an override is added or cleared. This covers models, base URLs, display names,
    OpenRouter headers, timeouts, `enabled`, connection choices, params and global settings;
  - keys: `{"field": "api_key", "change": "set" | "replaced" | "removed"}`, plus `"via": "takeover"`
    when copied from a file. Key values, ciphertexts, nonces and hashes are never recorded.
- **Also recorded:** login success and failure, logout, connection tests (result only), take-over,
  "Reload environment files", and master-key rotation from the CLI.
- **Retention:** everything is kept.

## 9. Log and error scrubbing

- `app/scrub.py` holds one process-wide scrubber. Its known-secret set holds every key of every live
  bundle (store, env and file keys) and is updated on each build and retirement.
- `scrub(text)` replaces each known secret with `***`, then masks `Bearer <token>` and
  `sk-`-prefixed tokens of 16 or more characters.
- A `logging.Filter` on the root handlers scrubs the formatted message and the formatted exception
  text of every record.
- `ProviderError` scrubs its message on construction. The async callback's `llm_error` and the OCR
  job's `error` are scrubbed too. This closes the error-body exposure of §3.5.
- Decrypted keys exist only inside bundle clients and the scrubber. Classes that hold a key mask it
  in `__repr__`.
- `/healthz` keeps its current fields and reads them from the current bundle's configuration.

## 10. Deployment and runbook

- **Dockerfile:** `CMD ["python", "-m", "app.serve"]`; `EXPOSE 8000 8001`; the healthcheck stays on
  port 8000. Templates and static files ship inside `app/`.
- **Quadlet:**
  - `PublishPort=127.0.0.1:8001:8001`;
  - `Volume=%h/services/odoo-ai-gateway-runtime/data:/data:Z`; the host directory is owned by
    uid 1005 with mode `0700`;
  - read-only bind mounts of `gateway_master_key` and `gateway_admin_password_hash` from
    `%h/services/myodoo/secrets/`, in the style of the existing ones.
- **`deploy/gateway.env.example` and `.env.example`:** `ADMIN_ENABLED=true`, `ADMIN_HOST=0.0.0.0`,
  `ADMIN_PORT=8001`, `GATEWAY_DB_PATH=/data/gateway.db`, and the key file paths.
- **README runbook (Turkish, like the README):** the tunnel command; generating the master key and
  the password hash with the image (`podman run --rm -it --userns=keep-id --user 1005:1005` and the
  secrets directory mounted); preparing the data directory; backing up `/data` and the master key
  separately, never together; master-key rotation; rewriting secret files in place; the source-IP
  measurement result.
- **Master-key rotation sequence:** generate a new key file; mount the old key as
  `gateway_master_key_previous` and the new one as `gateway_master_key`; restart; run
  `podman exec myodoo-ai-gateway python -m app.admin rotate-master-key`; remove the previous mount;
  restart.
- **Odoo side:** no change. Odoo keeps calling port 8000.

## 11. Testing

- pytest and `TestClient`. The store lives in `tmp_path`; master keys and password hashes are
  generated per test. No test makes a network call; provider calls use `httpx.MockTransport` or
  fakes.
- Tests run on Python 3.12, the image's version.
- **Parity:** characterization tests written against `032dcb0`'s behaviour before the refactor
  (resolved values, client attributes and headers, request payloads, `/healthz` body) stay green
  after it. The existing 25 tests stay green unchanged.
- **Resolver:** the precedence table (store, env, file, default), `env_fallback`, inheritance,
  validation errors.
- **Crypto:** round trip; wrong associated data fails; rotation with the previous key; missing key
  degrades.
- **Store:** schema creation and migration from empty; file mode `0600`; audit diffs.
- **Registry:** a request blocked mid-flight finishes on the old bundle after a swap; the old bundle
  closes after release; the grace period closes it at the latest; a rejected change keeps the old
  bundle; OCR jobs survive a swap.
- **Admin security:** login, wrong password, throttle, idle and absolute expiry, CSRF, foreign
  `Host` and `Origin`, security headers, route isolation between the two apps.
- **Never rendered:** a stored sentinel key `SENTINEL-KEY-DO-NOT-RENDER` is absent from every admin
  page and partial, from all log records, from `audit_log`, and from the raw database file.

## 12. Out of scope

- OLG endpoints and further OCR document types (their feature keys are reserved).
- Persistent OCR jobs (the `InMemoryJobStore` is the extension point).
- Several administrators, roles, TOTP or SSO.
- Multi-worker or multi-replica deployment.
- Usage and cost dashboards; fetching provider model lists.
- Editing Odoo's system parameters from the gateway.
- Removing environment and secret-file configuration.
- Merge and deployment, which belong to the owner.

## 13. Assumptions

These fill gaps the draft and the decisions left open. The owner can overturn any of them at G2.

1. **Store connections and Q1.** Field-by-field fallback for a store connection runs through its
   `env_fallback` (set by take-over). Environment connections are read-only; the admin changes them
   by taking them over.
2. **No `config_version` polling.** With one process (Q3), admin saves apply directly and the CLI
   only re-encrypts, so the draft's per-request version check is dropped.
3. **Store without the admin server.** When `GATEWAY_DB_PATH` is set, stored values apply even with
   `ADMIN_ENABLED=false`.
4. **Grace period** for retiring a bundle: `2 × max(request_timeout_seconds,
   datalab_timeout_seconds) + 60 s`, longer than the draft's figure, because OCR jobs chain Datalab
   and extraction.
5. **Timeouts are global settings,** not chat params, because every client uses them today.
6. **`max_request_bytes`** is not shown in the UI, because nothing reads it.
7. **Datalab test endpoint:** Datalab answers 401 or 403 to a bad key on
   `GET api/v1/convert/<id>`, and 400 or 404 for a valid key with an unknown id (the test counts 2xx,
   400 and 404 as success). G3 cannot verify this without a provider call; the owner checks it on
   the first Datalab test after deployment: a valid key must report success and a wrong key failure.
8. **Admin bind default** is `127.0.0.1` outside the container; the container sets `0.0.0.0` in
   `gateway.env`.
9. **Throttle back-off** starts at 1 minute and caps at 15 minutes.
10. **Minimum admin password length** is 12 characters.
11. **HTMX 2.0.4** is the vendored version; G3 downloads it once from the npm registry.
12. **The image is built under a test tag** (`localhost/myodoo-ai-gateway:admin-ui-test`) in G3, so
    the deployed tag `:local` is never overwritten before the owner deploys.

## 14. Risks

- **The refactor touches every feature path.** Mitigation: Task 1 does it alone, behind
  characterization tests written first.
- **Embeddings changes break Odoo silently.** The server-side guard reduces the risk but cannot
  remove it.
- **The admin port is reachable from `myodoo-internal`.** Only application controls protect it,
  unless the source-IP allowlist proves possible.
- **Bundle retirement with long requests.** Closing too early fails OCR jobs; too late leaks
  connections. Covered by registry tests.
- **Master key and backup coupling.** A backup without the key is useless; a backup with it exposes
  every key. The runbook keeps them apart.
- **Volume permissions.** The quadlet's uid 1005 differs from the image's 10001; the data directory
  must be prepared for 1005.
