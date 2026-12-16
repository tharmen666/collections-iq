# CollectIQ v1.2

**An offline-first, Clean-Core AI Collections & Recoveries platform and SAP S/4HANA (FI-CA / FSCM) plugin for South African credit providers.**

CollectIQ sits cleanly alongside an ERP or collections system of record to decide the lawful, highest-value next best action for every account in arrears:
- **Offline-first & zero-dependency runtime:** pure Python 3.10+ standard library (`python server.py` runs air-gapped on `127.0.0.1` with zero external calls and deterministic offline copilot rules by default);
- **Rules-first statutory engine:** NCA s86 debt review, NCA s129 10-business-day sequencing (with dynamic SA Public Holidays Act 36 of 1994 calculation for any year), NCA s126B prescription, POPIA consent/opt-out, contact hours, weekly contact caps, and hardship handling;
- **Clean-Core SAP S/4HANA & Generic Plugin:** API-key secured inbound sync (`sap_fica`, `sap_fscm`, `generic`), SAP-ready writebacks, HMAC-SHA256 signed outbound webhooks (`sap_odata` & `generic`), and an embeddable SAP Fiori (`F0106A`) / CRM sidebar (`/?mode=plugin` or `/plugin`);
- **Commercial governance controls:** SQLite WAL persistence, `RLock` concurrency safety, RBAC (`AGENT` / `APPROVER` / `AUDITOR`), strict maker-checker approval separation, hard statutory override lock (`HTTP 409`), adversarial guardrails with structured telemetry, CSV Bring-Your-Own-Book upload with POPIA PII masking, and print-ready exportable compliance packs;
- **Tamper-evident audit ledger:** SHA-256 hash-chained ledger with live verification and downloadable Integrity Certificates.

> **Prototype & Pilot Platform.** Seeded accounts are synthetic. Statutory thresholds, interest/fee splits, and legal templates are starting points for review and sign-off by Legal & Compliance, not legal advice.

**Built by:** Desigan Tharmen

---

## Contents

1. [Offline-First Guarantee & Quick Start](#offline-first-guarantee--quick-start)
2. [Clean-Core SAP S/4HANA (FSCM / FI-CA) & Generic Plugin Architecture](#clean-core-sap-s4hana-fscm--fi-ca--generic-plugin-architecture)
3. [Commercial Governance & Controls (v1.1 + v1.2)](#commercial-governance--controls-v11--v12)
4. [Bring-Your-Own-Book CSV Upload & Exportable Packs](#bring-your-own-book-csv-upload--exportable-packs)
5. [Project Structure](#project-structure)
6. [API Reference](#api-reference)
7. [Git & Vercel Deployment](#git--vercel-deployment)
8. [Configuration & Environment Variables](#configuration--environment-variables)
9. [Testing](#testing)
10. [Limitations](#limitations)

---

## Offline-First Guarantee & Quick Start

CollectIQ requires **zero `pip install` packages** for the core server, scoring model, compliance rules, SAP connectors, webhooks, and web UI:

```powershell
python server.py
```

Open **http://localhost:8765** (or specify a port with `python server.py 9000`).

- **Air-gapped local execution:** binds to `127.0.0.1` by default and runs completely offline with zero external API calls.
- **Deterministic offline copilot by default:** pre-call briefs, live reply suggestions, conduct-signal alerts, wrap-ups, and message drafts run locally with zero token cost unless an operator explicitly opts into `COLLECTIQ_LLM=claude`.
- **SQLite WAL persistence:** automatically creates `data/collectiq.db` in `PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;` mode and verifies audit chain integrity on every boot.

---

## Clean-Core SAP S/4HANA (FSCM / FI-CA) & Generic Plugin Architecture

CollectIQ operates as a **Clean-Core sidecar/plugin** without modifying ERP core tables or ABAP logic:

```mermaid
flowchart LR
  ERP[SAP S/4HANA FI-CA / FSCM<br/>or Generic Collections System] -->|POST /api/plugin/sync<br/>X-CollectIQ-API-Key| CONN[collectiq/connectors/sap.py]
  CONN --> RULES[Statutory Rules Gate<br/>NCA s86 / s129 / s126B / POPIA]
  RULES --> NBA[Propensity Model + NBA Optimiser]
  NBA -->|SAP Writeback JSON<br/>Priority, NBA, StatutoryBlocks, AuditHash| ERP
  UI[SAP Fiori F0106A / CRM iframe<br/>/?mode=plugin or /plugin] --> API[CollectIQ API + Guarded Copilot]
  API -->|HMAC-SHA256 Signed Webhooks<br/>sap_odata / generic| IS[SAP Integration Suite / OData]
  RULES & NBA & API --> DB[(SQLite WAL + SHA-256 Audit Chain)]
```

### Inbound Sync (`POST /api/plugin/sync`)
- Protected by constant-time `X-CollectIQ-API-Key` validation (`HTTP 401` if missing/invalid).
- Supported sources:
  - **`sap_fica`**: maps `BusinessPartner`, `ContractAccount`, `OpenItems` (`AmountInTransactionCurrency`, `NetDueDate`, `DunningLevel`, `LastPaymentDate`, `CollectionLockReason`, `InstallmentAmount`), `ProductCategory`, `S129SentDate`, consent flags, and statutory flags. Automatically converts SAP collection lock codes (`DR`/`DEBT_REVIEW`, `DE`/`DECEASED`, `IN`/`INSOLVENCY`, `DI`/`DISPUTE`, `HD`/`HARDSHIP`) into statutory hard-stop/hardship flags.
  - **`sap_fscm`**: maps `BusinessPartner`, `CollectionSegment`, `CreditSegment`, `OverdueAmount`, `DaysOverdue`, `DisputeCaseExists`, `BrokenPromisesCount`, consent flags, and statutory flags.
  - **`generic`**: clean JSON accounts array for TRAQ, Debtcol, or custom collections platforms.
- Returns both CollectIQ decisions and SAP-ready writebacks (`BusinessPartner`, `ContractAccount`, `PriorityScore`, `PropensityToPay`, `TopReasonCodes`, `RecommendedAction`, `StatutoryStatus`, `StatutoryBlocks`, `NextLawfulContactUTC`, `ModelVersion`, `AuditRecordHash`).

### Signed Outbound Webhooks (`collectiq/webhooks.py`)
- Subscribable events: `HITL_APPROVED`, `HITL_REJECTED`, `CONDUCT_SIGNAL`, `PTP_CREATED`, `ESCALATE_REVIEW`, `DISPUTE_DETECTED`, `PLUGIN_SYNC`.
- Supports `generic` JSON and `sap_odata` (`d: { EventType, BusinessPartner, ContractAccount, AccountId, Action, PanelType, ApproverId, StatutoryClearances, SHA256AuditReceipt, TimestampUTC }`).
- Every payload is signed with `X-CollectIQ-Signature: sha256=<hmac_sha256_hex>`.
- Supports `dry_run: true` for safe local/pilot payload inspection and signature verification without external HTTP calls, and 5-second non-blocking timeouts when `dry_run: false`.

### Embeddable SAP Fiori / CRM Sidebar (`/?mode=plugin` & `/plugin`)
- Opens a slim, chromeless side-panel layout (~420px) built to sit inside SAP Fiori (`F0106A` Process Receivables) or a collections CRM iframe.
- Displays SAP BP/CA badges, live `NCA s86` / `NCA s129` / `NCA s126B` / `POPIA` compliance badges, propensity score + top 4 reason codes + lawful NBA, Guarded Live Copilot (Brief / Suggest / Wrap-up), HITL status, and live SHA-256 chain verification status.
- Framing is controlled via `COLLECTIQ_FRAME_ANCESTORS` (`Content-Security-Policy: frame-ancestors ...`, default `'self'`).

---

## Commercial Governance & Controls (v1.1 + v1.2)

- **SQLite WAL Persistence & Concurrency (`collectiq/storage.py`):** persists the full SHA-256 audit ledger, payment arrangements, HITL packs, policy overrides, custom CSV books, synced external accounts, webhook subscribers, and webhook deliveries behind a single shared `threading.RLock`.
- **RBAC & Maker-Checker (`collectiq/auth.py`, `collectiq/handovers.py`):**
  - `AGENT` (`agent.thabo` / `agent123`): queue, copilot, outcomes, arrangements, draft AOD/handovers; blocked (`403`) on HITL approvals and strategy publishing.
  - `APPROVER` (`supervisor.lerato` / `approver123`, `manager.kagiso` / `manager123`): approve/reject HITL packs and publish strategies; self-approval of a pack drafted by the same user is rejected with `403`, and statutory gates re-run at approval time (`409` on statutory block).
  - `AUDITOR` (`compliance.sipho` / `auditor123`): read-only access to all screens, audit verification, and integrity certificate downloads (`403` on all mutations).
  - Includes a clean Login Modal and a 2-click **Pilot Demo Role Switcher** inside the `⚙` Settings drawer while keeping the sidebar footer strictly `Desigan Tharmen ⚙`.
- **Hard Statutory Override Lock:** `POST /api/account/{id}/outcome` with `outcome="OVERRIDE"` requires a non-empty `note` and `actor`, and returns `HTTP 409` (logging `OVERRIDE_BLOCKED` to the audit chain) on `debt_review`, `deceased`, `sequestration`, `disputed`, or prescribed (`NCA s126B`) accounts.
- **Dynamic SA Public Holidays & Statutory Precision (`collectiq/policy.py`):** computes South African public holidays dynamically for any year under the Public Holidays Act (Act 36 of 1994), including Easter computus (Good Friday & Family Day) and the automatic Sunday-to-Monday rule; supports explicit `s129_delivered_date` and `prescription_interrupted_date`.
- **Adversarial Guardrails & Telemetry (`collectiq/guardrails.py`, `collectiq/copilot.py`):** blocks spelled-out Rand amounts (`"five thousand rand"`), informal/unspaced currency strings (`R5000`, `5000zar`, `5k rand`), unauthorised percentage discounts (`"20% off"`, `"half price settlement"`), soft-coercion/sheriff/employer threats, and strips prompt-injection directives before any optional LLM call. Every `COPILOT_CALL` audit entry records `delivery_path` (`offline_passed`, `llm_passed`, `llm_blocked_fallback_offline`, `fallback_hold_wording`) and `blocked_rules`.
- **White-Label Panel Lock:** generic panel names only (`Credit Insurer Panel`, `External DCA Panel`, `Panel Attorneys`) with zero real company, bank, insurer, or retailer names.

---

## Bring-Your-Own-Book CSV Upload & Exportable Packs

- **CSV Upload (`collectiq/ingest.py`):**
  - Download the 25-column template (`GET /api/portfolio/template.csv`), upload raw CSV or JSON (`POST /api/portfolio/upload`), validate types with row-level `400` errors, optionally pseudonymise PII (`mask_pii: true`, keeping first initial + masked ID and stripping SA ID/phone/email patterns), immediately re-score & re-optimise the portfolio, and log `PORTFOLIO_UPLOADED` with file SHA-256.
  - Reset back to the seeded 1,500-account synthetic book anytime (`POST /api/portfolio/reset`).
- **Exportable Compliance Packs (`collectiq/exports.py`):**
  - `GET /api/account/{id}/aod/export`: standalone print-ready HTML AOD pack with principal/interest/fee breakdown, prototype disclaimer, repayment schedule, NCA s103(5) *in duplum* & s126B clearances, maker-checker IDs, and SHA-256 receipt.
  - `GET /api/account/{id}/handover/export?format=html|csv`: standalone print-ready HTML pack or structured CSV handover sheet for `Credit Insurer Panel`, `External DCA Panel`, or `Panel Attorneys`.
  - `GET /api/audit/certificate`: print-ready HTML **SHA-256 Audit Chain Integrity Certificate**.

---

## Project Structure

```
Collections IQ/
├── server.py                     Local HTTP server, Platform singleton (get_app_state), API router
├── vercel.json                   Vercel Edge static output + Python serverless rewrites & headers
├── .gitignore                    Excludes local DBs, build outputs, caches, and temp exports
├── api/
│   └── index.py                  Vercel Python serverless handler delegating to server.Handler
├── collectiq/
│   ├── storage.py                SQLite WAL persistence (audit, arrangements, HITL, webhooks, state)
│   ├── auth.py                   HMAC-SHA256 sessions, RBAC, and constant-time X-CollectIQ-API-Key
│   ├── audit.py                  Tamper-evident SHA-256 hash-chained ledger
│   ├── policy.py                 Dynamic SA Public Holidays Act calculator & statutory rules engine
│   ├── guardrails.py             Adversarial output guardrails, PII redaction, injection neutraliser
│   ├── copilot.py                Guarded copilot with structured delivery_path & blocked_rules telemetry
│   ├── llm.py                    Offline-default provider + optional Claude provider with startup checks
│   ├── data.py                   Seeded synthetic portfolio generator
│   ├── model.py                  Pure-Python IRLS logistic propensity model, AUC, Gini, PSI
│   ├── engine.py                 NBA expected-value engine, capacity allocation, champion/challenger
│   ├── assistant.py              Approved message templates and call guides
│   ├── arrangements.py           Payday-aligned PTP lifecycle & follow-up engine
│   ├── handovers.py              AOD & external handover packs, statutory re-checks & maker-checker
│   ├── ingest.py                 25-column CSV book ingestion, validation & POPIA PII masking
│   ├── exports.py                Print-ready HTML/CSV AOD, Handover, and Integrity Certificate exports
│   ├── webhooks.py               Signed outbound webhook registry & dispatcher (generic / sap_odata)
│   ├── training.py               Five scored South African collections training scenarios
│   └── connectors/
│       ├── __init__.py
│       └── sap.py                SAP S/4HANA FI-CA, FSCM & generic mappers + SAP writeback formatter
├── web/
│   └── index.html                Single-page dashboard, 2:30 guided tour, training UI & Fiori/CRM sidebar
├── scripts/
│   ├── vercel_build.py           Copies web/index.html & demo MP4 into public/ for Vercel Edge CDN
│   ├── generate_demo_video.py    2:30 narrated demo video orchestrator
│   └── blender_render_demo.py    Optional 3D studio renderer
├── docs/
│   ├── ARCHITECTURE.md           Target enterprise architecture and governance design
│   └── collectiq_demo_training.mp4   Shipped 2:30 narrated demo video (1920x1080, 30 fps)
└── tests/
    ├── test_collectiq.py         Model, compliance, scheduling, capacity tests
    ├── test_copilot.py           Guardrails, offline copilot, fake-client LLM tests
    ├── test_v1.py                Audit chain, hardened guardrails, training, arrangements, HITL tests
    ├── test_release.py           Branding lock, footer lock, panels, training & MP4 range checks
    ├── test_v1_1_commercial.py   WAL persistence, 20-thread stress, RBAC, override lock, CSV & exports
    └── test_v1_2_plugin_sap.py   SAP FI-CA/FSCM sync, API key, signed webhooks, holidays, Vercel pack
```

---

## API Reference

| Method | Path | Auth / Role | Purpose |
|---|---|---|---|
| GET | `/api/health` | Public | Liveness, model version & boot audit status |
| POST | `/api/auth/login` | Public | Authenticate (`username`, `password`) -> signed token + `HttpOnly` cookie |
| GET | `/api/auth/me` | Session | Current authenticated user & role |
| POST | `/api/auth/logout` | Session | Revoke token and clear cookie |
| GET | `/api/summary`, `/api/queue`, `/api/account/{id}` | Any role | Portfolio KPIs, ranked queue, account detail |
| POST | `/api/simulate` | Any role | Champion vs challenger simulation |
| POST | `/api/strategy/publish` | `APPROVER` | Publish policy to live queue (audited) |
| POST | `/api/account/{id}/copilot/{brief,suggest,wrapup,message}` | `AGENT` / `APPROVER` | Guarded copilot with telemetry & conduct webhooks |
| POST | `/api/account/{id}/outcome` | `AGENT` / `APPROVER` | Record outcome; `OVERRIDE` blocked (`409`) on statutory hard stops |
| POST | `/api/account/{id}/arrangement`, `/followup/run` | `AGENT` / `APPROVER` | Payday-aligned PTP creation & follow-up execution |
| POST | `/api/account/{id}/{aod,handover}/draft` | `AGENT` / `APPROVER` | Draft AOD or external handover pack |
| POST | `/api/account/{id}/{aod,handover}/approve` | `APPROVER` (maker-checker) | Re-run statutory gate, approve/reject, emit signed webhook |
| GET | `/api/account/{id}/aod/export` | Any role | Download print-ready HTML AOD compliance pack |
| GET | `/api/account/{id}/handover/export?format=html\|csv` | Any role | Download HTML or CSV external handover pack |
| GET | `/api/portfolio/template.csv` | Any role | Download 10-row 25-column CSV template |
| POST | `/api/portfolio/upload`, `/api/portfolio/reset` | `AGENT` / `APPROVER` | Upload/score CSV book (JSON or raw CSV) or reset synthetic book |
| GET | `/api/audit`, `/api/audit/verify`, `/api/audit/certificate` | Any role | Inspect ledger, verify SHA-256 chain, download Integrity Certificate |
| POST | `/api/plugin/sync` | `X-CollectIQ-API-Key` | Inbound `sap_fica` / `sap_fscm` / `generic` sync -> decisions + SAP writebacks |
| GET | `/api/plugin/sap/sample-payload` | Any role | Ready-to-run synthetic `sap_fica` and `sap_fscm` sample batches |
| GET | `/api/plugin/status` | Any role | Plugin mode, masked API key hint, synced count, webhook counts |
| GET / POST | `/api/plugin/webhooks` | Read: Any / Write: `APPROVER` or API key | List or register HMAC-SHA256 webhook subscribers |
| GET | `/api/plugin/webhooks/deliveries?limit=50` | Any role | Inspect captured/delivered signed webhook payloads |
| GET | `/plugin`, `/?mode=plugin&account_id={id}` | Public | Chromeless embeddable SAP Fiori / CRM sidebar UI |

---

## Git & Vercel Deployment

CollectIQ v1.2 deploys cleanly to Vercel with **zero extra Python packages** and serves the 26.3 MB demo MP4 directly from Vercel's Edge CDN (avoiding the 4.5 MB serverless response cap while preserving HTTP `206 Range` seeking):

1. `vercel.json` runs `python3 scripts/vercel_build.py`, which copies `web/index.html` -> `public/index.html` and `docs/collectiq_demo_training.mp4` -> `public/docs/collectiq_demo_training.mp4`.
2. Extension-safe rewrites route `/api/(.*)` -> `/api/index.py` and `/plugin` -> `/index.html`, leaving `.mp4`, `.html`, `.js`, `.css`, `.png`, and `.svg` served directly from `public/`.
3. When `VERCEL` is set, `collectiq/storage.py` automatically selects `/tmp/collectiq.db` (writable in serverless invocations).

> **Important storage note for Vercel:** `/tmp/collectiq.db` is ephemeral per serverless instance and suited for live demos and evaluation. For production pilots or enterprise deployments, configure persistent managed SQL storage (or run CollectIQ on an on-premise/cloud VM with persistent disk via `COLLECTIQ_DB_PATH`) and anchor the audit chain head hash in independent immutable storage.

### Push to Git & Deploy to Vercel (PowerShell)
```powershell
cd "C:\Users\Desigan Tharmen\.gemini\antigravity\scratch\Collections IQ"
git init
git add .
git commit -m "CollectIQ v1.2: Clean-Core SAP plugin, governance hardening, Vercel packaging"
# Connect your GitHub/GitLab remote and push:
# git remote add origin <your-repo-url>
# git branch -M main
# git push -u origin main
# Then import the repository in Vercel (zero extra build config needed; set COLLECTIQ_API_KEY and optional COLLECTIQ_FRAME_ANCESTORS in Project Environment Variables).
```

---

## Configuration & Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `COLLECTIQ_DB_PATH` | `data/collectiq.db` (`/tmp/collectiq.db` on Vercel) | SQLite WAL database path (`:memory:` supported for isolated tests) |
| `COLLECTIQ_API_KEY` | Auto-generated & persisted in `portfolio_state` | Required `X-CollectIQ-API-Key` header for `POST /api/plugin/sync` |
| `COLLECTIQ_AUTH_SECRET` | Auto-generated & persisted in `portfolio_state` | HMAC-SHA256 signing secret for session tokens |
| `COLLECTIQ_REQUIRE_AUTH` | `0` (off for legacy test compatibility) | Set `1` to enforce authentication on all API routes |
| `COLLECTIQ_PASS_AGENT` / `_APPROVER` / `_APPROVER2` / `_AUDITOR` | Seeded pilot defaults | Override built-in demo user passwords |
| `COLLECTIQ_USERS_JSON` | Unset | Optional JSON array/map of additional or replacement RBAC users |
| `COLLECTIQ_FRAME_ANCESTORS` | `'self'` | `Content-Security-Policy: frame-ancestors` allow-list for SAP Fiori / CRM iframes |
| `COLLECTIQ_LLM` | `offline` | Set `claude` to enable optional LLM copilot (requires `anthropic` SDK + API key) |
| `COLLECTIQ_MODEL` | `claude-opus-5-5` | Optional model override when `COLLECTIQ_LLM=claude` |

---

## Testing

```powershell
python -m unittest discover -s tests -v
```

All automated tests run locally with zero network access and zero third-party packages required.

---

## Limitations

- Seeded portfolio data is synthetic; treatment lift assumptions and AOD capital/interest/fee splits are illustrative.
- Statutory thresholds, AOD templates, and s129 notice wording require sign-off by Legal & Compliance prior to production use.
- Vercel serverless `/tmp/collectiq.db` storage is ephemeral for demo deployments; production pilots should use persistent storage.
- The hash chain makes silent tampering detectable; production deployments anchor the head hash in independent immutable storage to prevent full-chain rewrites.

---

*CollectIQ v1.2 · Desigan Tharmen*
