# OpenG2P Connector Service

Multi-transport integration gateway that ingests data from external platforms
(ODK Central, partner webhooks, Kafka topics, other registries) and feeds it
into the OpenG2P registry via `POST /partner/ingest_data` (Mode A).

## Quick start

```bash
# Install (core)
pip install -e .

# Install with Kafka consumer support
pip install -e ".[kafka]"

# Run API
python -m openg2p_connector_service.main

# Run Celery worker (for polling + async webhook processing)
celery -A openg2p_connector_service.worker worker --loglevel=info

# Run Celery beat (scheduled polls — dispatches every 60s, per-connector intervals gate execution)
celery -A openg2p_connector_service.worker beat --loglevel=info

# Run event consumer supervisor (Kafka / Rabbit / SQS)
python -m openg2p_connector_service.consumer_supervisor
# or: connector-consumer
```

Copy `.env.example` to `.env` and adjust values.

## Container deployment

For a production/deployment-oriented image, runtime roles, and env template,
see `DEPLOYMENT.md`.

## Architecture

```
External sources          Connector Service             Registry
─────────────────        ──────────────────────        ─────────
ODK Central ──poll──►    OdkCentralTransport
Partner API ──poll──►       │                          POST /partner/ingest_data
Webhook push ──────►    WebhookController ─► Worker ──►   │
Kafka topic  ──────►    ConsumerSupervisor              IngestionPipeline
                            │                            (classify → transform
                         IngestionService                 → change request)
                         (dedupe → map → send)
```

## Per-connector source configuration

Each connector stores its connection details in `source_config_json` (replaces
the old global `CONNECTOR_ODK_*` env vars):

### Webhook-only ODK

```json
{
  "name": "ODK Farm Survey (webhook)",
  "platform": "odk",
  "transport_type": "webhook",
  "webhook_path_slug": "odk-farm-survey",
  "webhook_verifier": "hmac_sha256",
  "webhook_secret": "<shared-secret>"
}
```

### ODK poll + session auth

```json
{
  "name": "ODK Household Poll",
  "platform": "odk",
  "transport_type": "odk_central",
  "auth_type": "odk_session",
  "source_config_json": "{\"base_url\":\"https://odk.example.com\",\"project_id\":1,\"form_id\":\"household\",\"poll_interval_seconds\":300}",
  "auth_secret_json": "{\"email\":\"admin@example.com\",\"password\":\"***\"}"
}
```

### ODK poll + OAuth2 (Keycloak token URL)

```json
{
  "name": "ODK via Keycloak",
  "platform": "odk",
  "transport_type": "odk_central",
  "auth_type": "oauth2_client_credentials",
  "source_config_json": "{\"base_url\":\"https://odk.example.com\",\"project_id\":2,\"form_id\":\"beneficiary\"}",
  "auth_secret_json": "{\"token_url\":\"https://keycloak.example.com/realms/odk/protocol/openid-connect/token\",\"client_id\":\"connector\",\"client_secret\":\"***\",\"scope\":\"openid\"}"
}
```

### Kafka event consumer

```json
{
  "name": "Partner Registry Events",
  "platform": "kafka_registry_events",
  "transport_type": "kafka_consumer",
  "auth_type": "none",
  "source_config_json": "{\"bootstrap_servers\":\"broker1:9092\",\"topic\":\"partner-events\",\"consumer_group\":\"connector-grp\",\"idempotency_key_path\":\"event_id\"}"
}
```

### WebSub push consumer

```json
{
  "name": "Partner WebSub",
  "platform": "partner_websub",
  "transport_type": "websub",
  "webhook_path_slug": "partner-websub",
  "webhook_verifier": "hmac_sha256",
  "webhook_secret": "<hub-secret>",
  "source_config_json": "{\"hub_url\":\"https://websub.example.org/hub\",\"partner_id\":\"connector-websub-consumer\",\"callback_url\":\"https://connector.example.org/webhook/by-slug/partner-websub\"}"
}
```

`websub` is a push transport: configure the WebSub hub to call the connector
webhook URL, and the connector will verify the hub signature, map the payload,
wrap it in the G2P envelope, and call the Registry Partner API.

### Generic partner webhook

```json
{
  "name": "Partner Push",
  "platform": "registry_partner",
  "transport_type": "webhook",
  "webhook_verifier": "plain_shared_token",
  "webhook_secret": "<token>"
}
```

## Document pull

Works for every transport (webhook, WebSub, Kafka, ODK...). Pulls files a
record refers to, uploads each one through the registry Partner API
(`POST /partner/documents/upload_documents`, multipart, as the connector's
`g2p_sender_id`; with signing on, the signed message carries each file's
sha256) and replaces the value in the payload with the returned
`document_id`. The registry accepts only documents the same partner uploaded. The registry links them on both pipeline paths when the
template puts them in a section row's `documents: [{document_id, label}]`:
ADD (intake form section documents) and UPDATE (change-request documents).
The connector needs no storage or registry database credentials.

A value can be:

| Value in the record | How it is fetched |
| --- | --- |
| `data:image/png;base64,...` (optionally `;name=file.png`) | decoded inline |
| raw base64 on a field with `"encoding": "base64"` | decoded inline |
| `https://host/...` with host in `http.allowed_hosts` | HTTP GET (no redirects) |
| id / filename on a field with `"url_template"` | GET on the template URL (host auto-allowed) |
| ODK attachment filename (ODK Central transport) | submission attachment API |

Uploads use `CONNECTOR_PARTNER_INGEST_BASE_URL`. With `CONNECTOR_SIGNING_ENABLED`
and `CONNECTOR_SIGNING_PRIVATE_KEY_PEM` set, each upload carries a detached JWS
over `{header, message}`, which the registry verifies against the sender's
Partner Management key. Each upload is recorded in the connector's
`pulled_documents` table, so a retried or replayed record reuses it.

Per connector, in `source_config_json`:

```json
{
  "document_pull": {
    "mode": "fields",
    "fields": [
      {"path": "household_documents.*.household_attachment_*", "label": "{key}"},
      {"path": "members[*].photo", "encoding": "base64", "content_type": "image/jpeg",
       "filename": "{key}.jpg", "label": "Photo"},
      {"path": "consent_doc_id", "url_template": "https://dms.example.org/files/{value}"}
    ],
    "http": {
      "allowed_hosts": ["files.example.org", "*.partner.example.org"],
      "headers": {"Authorization": "Bearer ..."},
      "use_connector_auth": false,
      "verify_tls": true
    },
    "output": "object",
    "collect_into": null,
    "on_error": "skip",
    "max_bytes": 10485760
  }
}
```

- `mode`: `fields` pulls only the listed paths. `auto` also pulls, anywhere in
  the payload, every data URI, every URL on an allowed host, and every value
  equal to an attachment name the transport lists (ODK).
- `path`: dotted keys; `*` / `prefix*` match mapping keys, `[*]` iterates a
  list, `[n]` picks an index.
- `label` / `filename`: literal or template with `{key}` (leaf key) and
  `{filename}`.
- `http.allowed_hosts`: host globs (`*` = any). URLs to other hosts are
  refused; `headers` and (with `use_connector_auth`) the connector's own auth
  headers are only sent to allowed hosts.
- `output`: `object` → `{"document_id", "label"}`; `id` → bare id string.
- `collect_into`: optional dotted path of a list that also gets every pulled
  `{document_id, label}`.
- `on_error`: `skip` keeps the original value; `fail` fails the run into the
  DLQ. Either way, an upload the registry could not take or a file the source has not
  received yet (ODK `exists: false`) fails the run as `transient` so nothing
  is silently lost. Too-large, refused-host and 4xx/404 errors are
  `permanent`.
- `max_bytes`: per file; the registry's `partner_document_max_bytes`
  (default 10 MiB) also applies. A file the registry rejects (type, size)
  fails the run as `permanent`.

ODK Central connectors can normalize a few NSR field shapes before mapping;
set `"odk_normalize": true` in `source_config_json` to turn it on. It is off
by default, and other transports never run it.

Document ids are derived from connector, source event and the document's
source key, so retries and DLQ replays reuse the stored document, while the
same file in two different records gets its own catalog row.

## Auth strategies

| `auth_type` | Description | Secrets required |
|---|---|---|
| `none` | No auth headers | — |
| `static_bearer` | Fixed Bearer token | `token` |
| `odk_session` | ODK `POST /v1/sessions` | `email`, `password` |
| `oauth2_client_credentials` | Standard CC flow | `token_url`, `client_id`, `client_secret` |
| `oauth2_password` | ROPC flow | `token_url`, `client_id`, `username`, `password` |

## Webhook verification

| `webhook_verifier` | Header | Description |
|---|---|---|
| `hmac_sha256` (default) | `X-Hub-Signature-256: sha256=<hex>` | HMAC-SHA256 over raw body |
| `plain_shared_token` | `X-Webhook-Token: <token>` or `Authorization: Bearer <token>` | Simple token comparison |

Webhooks can be addressed by connector ID (`POST /webhook/{connector_id}`) or
by a human-readable slug (`POST /webhook/by-slug/{slug}`).

## Event consumers

Install the optional broker client:

```bash
pip install openg2p-connector-service[kafka]    # Kafka via aiokafka
pip install openg2p-connector-service[rabbit]   # RabbitMQ via aio-pika
pip install openg2p-connector-service[sqs]      # AWS SQS via aiobotocore
```

Run the supervisor:

```bash
connector-consumer   # or: python -m openg2p_connector_service.consumer_supervisor
```

Kafka auth (SASL) is configured via `auth_secret_json`:

```json
{
  "sasl_mechanism": "PLAIN",
  "username": "user",
  "password": "pass",
  "security_protocol": "SASL_SSL"
}
```

## Feature flags

| Env var | Default | Purpose |
|---|---|---|
| `CONNECTOR_OTEL_ENABLED` | `false` | Enable OpenTelemetry instrumentation |
| `CONNECTOR_VALIDATE_MAPPED_PAYLOAD` | `false` | Validate mapped payloads against `validation_schema_json` |
| `CONNECTOR_WEBHOOK_RATE_LIMIT_ENABLED` | `false` | Redis sliding-window rate limit per connector |

## Migration from global ODK env vars

The `CONNECTOR_ODK_CENTRAL_BASE_URL`, `CONNECTOR_ODK_CENTRAL_EMAIL`, and
`CONNECTOR_ODK_CENTRAL_PASSWORD` environment variables are deprecated. They
still work as fallbacks when `source_config_json` omits `base_url` / auth, but
will be removed in a future release. Move their values into per-connector API
calls or SQL seed data.
