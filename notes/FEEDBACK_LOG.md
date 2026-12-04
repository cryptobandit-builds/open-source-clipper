# Feedback log — Nebius Token Factory, Qloo, GLM, PayPal

Notes from wiring this repo to the hackathon APIs in October 2026. Nebius, Qloo, and Tavily were not called live from this environment, and those tests mock every call. PayPal sandbox payouts were confirmed live; the batch and item ids are recorded below. Where a default is a guess, the setting is env-driven so it can be corrected without a code change.

## PayPal sandbox (ClipPay)

Checked against the public Orders v2, Payouts, and Webhooks docs in October 2026 (`developer.paypal.com`). No sandbox app was available here, so none of these calls returned a live 200. The client is written to fail closed when a shape is wrong (no approval link, amount mismatch, bad signature). `scripts/paypal_sandbox_verify.py` is the live check (OAuth, create payout, poll). It stays skipped in pytest unless `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET`, and `PAYPAL_SANDBOX_RECEIVER` are all set.

What the docs agree on, and what this client does:

- Sandbox REST host is `https://api-m.sandbox.paypal.com`. OAuth is `POST /v1/oauth2/token` with HTTP Basic and `grant_type=client_credentials`.
- Create order is `POST /v2/checkout/orders` with `intent: CAPTURE`. `application_context` is deprecated. Return and cancel URLs, `brand_name`, `shipping_preference: NO_SHIPPING`, and `user_action: PAY_NOW` sit on `payment_source.paypal.experience_context`.
- The migration guide says the approval link is `rel: payer-action` when `payment_source` is set, and `rel: approve` when it is not. This client accepts either, https, on a `paypal.com` host.
- Capture is `POST /v2/checkout/orders/{id}/capture`. A second capture is expected to come back as HTTP 422 `ORDER_ALREADY_CAPTURED`; the client then `GET`s the order and reads `purchase_units[].payments.captures[]`. Not confirmed live.
- Refunds are `POST /v2/payments/captures/{capture_id}/refund`, not on the order. The capture id is required. Status `COMPLETED` or `PENDING` counts as submitted.
- Webhook signature headers are `PAYPAL-TRANSMISSION-ID`, `PAYPAL-TRANSMISSION-TIME`, `PAYPAL-TRANSMISSION-SIG`, `PAYPAL-CERT-URL`, `PAYPAL-AUTH-ALGO` (`SHA256withRSA`). The signed message is `id|time|webhook_id|crc32` where crc32 is the unsigned decimal CRC-32 of the **raw** body. This client checks that locally (PKCS#1 v1.5 SHA-256) with the cert from `PAYPAL-CERT-URL`. It does **not** call `POST /v1/notifications/verify-webhook-signature`, because that endpoint wants the re-parsed JSON object and a live token, and re-serializing the body is a known way to break verification.
- Cert URLs in the docs look like `https://api.sandbox.paypal.com/v1/notifications/certs/CERT-...` (note `api.sandbox`, not `api-m`). The allow-list includes both `api` and `api-m`, sandbox and live hosts, https only, no redirects. A live host on the **API** base URL is still refused; only the cert download may be on `api.paypal.com`, which is where PayPal publishes certs.

Friction:

- Two base URLs. Orders traffic is `api-m.sandbox.paypal.com`. Webhook certificates in the verify examples are on `api.sandbox.paypal.com`. Using one host for both is how integrations 404.
- `approve` versus `payer-action` depends on whether `payment_source` was sent. Looking up only one `rel` drops the buyer on a blank page.
- `PAYMENT.CAPTURE.COMPLETED` does not put the order id in `resource.id`. That field is the capture id. The order id is documented under `resource.supplementary_data.related_ids.order_id`. This was not confirmed with a sandbox delivery. If a real event nests it somewhere else, the client can still match `custom_id` / `invoice_id`, which we set to the job id on the purchase unit. If both the order id and the custom id disagree with the job, the clips stay locked.
- Amounts are strings with two decimal places (`"3.50"`). A JSON number or a float will be rejected by PayPal. The quote type is `Decimal`, formatted with two places.
- Webhooks need a public HTTPS URL. `http://127.0.0.1:8765/api/clippay/webhook` cannot be registered. The return URL has the same problem if PayPal refuses plain http; set `CLIPPAY_PUBLIC_BASE_URL` to the tunnel origin. Whether sandbox still accepts `http://localhost` return URLs was not tried.
- The webhook simulator signs events only when PayPal delivers them to the registered URL. A hand-built JSON body cannot be signed with PayPal's key. Tests sign a fixture with a local RSA key and stub the cert fetch, so they prove the check, not PayPal's cert chain.
- CRC-32 must be the unsigned decimal (Python `zlib.crc32(body) & 0xFFFFFFFF`). A signed 32-bit printout will not verify. Assumed equivalent to Java `java.util.zip.CRC32`, which is what PayPal's samples use. Not compared against a real transmission.
- `PAYPAL_ENV=live` and `api-m.paypal.com` are refused in code. There is no live-mode flag that turns real charges on.
- Invoicing (`/v2/invoicing/invoices`) was not integrated. It needs a buyer email and sends PayPal's own invoice, which this desktop-style flow does not have. Orders v2 is the checkout that matches "pay, then download."
- OAuth scope was left unset so the app's granted scopes come back. The verify-webhook REST API wants `https://uri.paypal.com/services/applications/webhooks` on some write-ups. We do not call that API. If a future change does, a default client-credentials token might 403 until that scope is ticked on the sandbox app.
- `drawtext` (the unpaid watermark) needs ffmpeg built with libfreetype. The Debian ffmpeg in this repo's image has it. A build without `drawtext` refuses the preview instead of saving an unwatermarked file under a preview name. The paid render does not use `drawtext`.
- Payouts (`POST /v1/payments/payouts`, then `GET /v1/payments/payouts/{payout_batch_id}`) are a separate product from Orders. The live verify script uses them because a sandbox payout to a personal-account email can reach `SUCCESS` without a browser. A default REST app often 403s until Payouts is enabled on the sandbox business account. The batch is final at `SUCCESS`, `DENIED`, or `CANCELED`. The receiver email is `PAYPAL_SANDBOX_RECEIVER` and is not printed.
- A payout item amount is `{"value": "1.00", "currency": "USD"}`. The key is `currency`, not Orders' `currency_code`, and `value` is a two-decimal string. The batch header is only `sender_batch_id` and `email_subject`. `email_message`, `sender_item_id`, a header `recipient_type`, and `recipient_wallet` are not sent. A sandbox call with that extra shape returned HTTP 400; the smaller body returned `PENDING`.
- Live sandbox verification: batch `C5CYBCG7X4HT4` went `PENDING`, then `PROCESSING`. Item `YMXXQ2CNET636` reached `transaction_status=SUCCESS` while the batch was still `PROCESSING`. That counts as success. The poll waits up to about two minutes and backs off between reads.
- Live sandbox verification on Oct 12 2026: batch `THETASQLG6N7U` reached `SUCCESS`. Item `CB33J9S9F9WMA` reached `transaction_status=SUCCESS`.

## Nebius Token Factory

What matched across the docs:

- The API introduction (`https://docs.tokenfactory.nebius.com/api-reference/introduction`) shows an OpenAI-compatible client with base URL `https://api.tokenfactory.nebius.com/v1/` and `Authorization: Bearer`. That is the default for `NEBIUS_BASE_URL`. Chat completions are `POST /v1/chat/completions`.
- The public model catalog (`https://tokenfactory.nebius.com/model-catalog.md`, which points at `/api/public/models_info` as the machine-readable source) listed these NVIDIA Nemotron text models:
  - `nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B` — eu-north1 (proposer / single-pass default)
  - `nvidia/nemotron-3-super-120b-a12b` — us-central1 (critic fallback)
  - `nvidia/Nemotron-3-Ultra-550b-a55b` — us-central1 (critic default)
  - `nvidia/Nemotron-3_5-Lightning` — eu-north1 (not the default; set `NEBIUS_MODEL` if you want it)

Friction:

- Model ids are not one scheme. Casing and separators change per row (`NVIDIA-Nemotron-3-Nano-30B-A3B` vs `nemotron-3-super-120b-a12b` vs `Nemotron-3-Ultra-550b-a55b` vs `Nemotron-3_5-Lightning`). Copying the "pretty" name from a marketing page 404s.
- Base URLs disagree by page. The API introduction uses `https://api.tokenfactory.nebius.com/v1/`. A Nemotron marketing snippet uses `https://api.tokenfactory.nebius.com/` with no `/v1`, and another sample uses `https://api.tokenfactory.us-central1.nebius.com/v1/` for Super. Dedicated-endpoint docs say eu-north1 traffic can use the global host, while eu-west1 and us-central1 have their own hosts.
- Because Ultra and Super are catalogued in us-central1, the critic base defaults to `https://api.tokenfactory.us-central1.nebius.com/v1`. That is an inference from the catalog region column, not a successful completion call. If the global host actually routes those model ids, set `NEBIUS_CRITIC_BASE_URL` back to the global `/v1` URL.
- No live call was made, so context windows, whether reasoning tags come back inside `content`, and whether a 404 vs 400 is what an unknown model id returns are still assumptions. The client treats 404 and "model not found" style 400s as "try the next model" and strips `<think>` blocks if they appear.

## Qloo hackathon API

What the public material agrees on:

- Hackathon keys go to `https://hackathon.api.qloo.com` with header `X-Api-Key`. A Devpost reply from the hackathon shows `GET /search?query=test&type=urn:entity:movie`. Production/staging docs on `docs.qloo.com` use `staging.api.qloo.com` instead, and those examples will not accept a hackathon key.
- Insights are `GET /v2/insights` with dotted query parameters (`filter.type`, `signal.demographics.age`, `signal.demographics.gender`, `signal.demographics.audiences`, `filter.results.entities`). Demographic age buckets in this repo match the Insights parameter list used by the audience control.
- Tags are a separate route, `GET /v2/tags` (and `GET /v2/tags/types` in the docs). This client uses `/v2/tags` and does not call `/recs` or `/recommendations`.

Friction:

- Location is not a demographic signal in the parameter list I could read. The docs describe `filter.location` and `filter.location.query`. An earlier draft of this code sent `signal.location.query`, which does not appear in that list. Audience location is now `filter.location.query`. Unverified live.
- `/search` parameter name is unstable across write-ups: the hackathon curl uses `type` (singular), some SDK samples use `types`. This client sends `type`, matching the hackathon curl.
- `/v2/tags` query parameter is not shown in a hackathon curl. The public docs and the community TS SDK use a filter query (`filter.query` / `filterQuery`). This client sends `filter.query`. If the hackathon route wants `query` instead, affinity scoring still works; only the tag labels on the "why this audience cares" note would be empty.
- Insights response shape is documented as `results.entities[]`, and affinity is read from `query.affinity` when that number is present. If the field is missing the client falls back to rank order. Both shapes are guesses until a real response is cached locally.
- Several hackathon projects POST `/v2/insights` with a JSON body. The official examples and this client use GET with a query string. A POST-only deployment would fail until `QlooClient.insights` is switched.
- Entity type spelling for games is inconsistent (`urn:entity:video_game` vs `urn:entity:videogame`). Both are accepted when reading a search hit; requests use `urn:entity:video_game`.
- Qloo's terms allow a private server-side cache and forbid publishing the data. The cache is `<work_dir>/qloo_cache` (gitignored, including a top-level `qloo_cache/` directory). Do not commit those files.

## GLM (OpenAI-compatible)

`GLM_BASE_URL` has no default host. The client appends `/api/v1` when the URL has no path, sends `Authorization: Bearer`, and defaults the model id to `GLM-5.3-Flash-EXL3`.

Upstream GLM servers (vLLM and similar) often leave thinking on unless the request includes `chat_template_kwargs.enable_thinking=false`. This client never sends `thinking`, `reasoning`, `reasoning_effort`, `enable_thinking`, or `chat_template_kwargs`. If a deploy turns thinking on by default, replies can come back empty or wrapped in `<think>` blocks (those tags are stripped).

Other client rules, not live-checked: `stream: false` under 4000 characters of prompt and streaming above that, `max_tokens` 512 on short calls and at most 1024 (hard ceiling 2048) on long ones, a process-wide semaphore of two in-flight requests, and retries with backoff on timeouts, HTTP 5xx/429, and responses slower than 45 seconds.

## Tavily

Title enrichment is optional and already specified as `POST https://api.tavily.com/search` with `Authorization: Bearer`. It is skipped when `TAVILY_API_KEY` is unset. Not called live.
