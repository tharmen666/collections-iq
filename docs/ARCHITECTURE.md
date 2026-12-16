# CollectIQ: end-to-end design

**AI-driven optimisation of the Collections & Recoveries unit of work on Azure**

| | |
|---|---|
| Status | Prototype built and tested; target architecture proposed |
| Scope | Early collections (1–90 DPD), late collections (91–180 DPD), recoveries (post write-off) |
| Products | Personal loans, credit cards, vehicle & asset finance, home loans |
| Prototype | `server.py` + `collectiq/` (Python, no required dependencies), 42 automated tests |

---

## 1. Problem and outcome

Most bank collections strategies are **bucket-driven**: everyone at 1–30 DPD gets an SMS, everyone at 31–60 gets a call, everyone at 90+ goes to legal. That approach:

- spends agent time on customers who would have paid anyway (self-cure),
- sends customers who could be helped straight to litigation,
- uses agent capacity in balance order rather than where a call changes the outcome,
- keeps conduct rules (NCA, POPIA, Debt Collectors Act) in people's heads and procedure manuals rather than in the system.

CollectIQ replaces "which bucket is this account in?" with **"which lawful action adds the most expected value for this customer today, given our capacity?"**

On the prototype's synthetic book of 1 500 accounts, under the same compliance rules and the same 120 calls a day, the AI strategy shows **about 30% more expected net collections** than the bucket rules, with lower collection cost. These figures come from illustrative response assumptions. Section 8 describes how the real uplift is measured before rollout.

## 2. Design principles

1. **Compliance before optimisation.** Deterministic rules run first and the model cannot override them. Rules are configuration that Compliance owns.
2. **Every decision is explainable.** Reason codes for the score, every option considered and its value, why options were blocked, and which rules were checked.
3. **Human in the loop.** Agents see the recommendation and its reasons, record the outcome and can override. Overrides are audited and fed back into training.
4. **Champion/challenger by default.** No strategy goes live without being measured against the current one.
5. **Same contract, swappable parts.** The prototype's logistic model, rules and templates sit behind interfaces that the Azure components implement.

## 3. Logical units of work

The end-to-end design is broken into eight units of work. Each one can be owned, built, tested and released independently.

| # | Unit of work | Responsibility | Prototype module | Target Azure component |
|---|---|---|---|---|
| UoW1 | Data ingestion & feature store | Daily and intraday account, payment, contact and bureau data; curated features | `data.py` | Data Factory / Fabric pipelines → ADLS Gen2 (Delta) → Azure ML Feature Store |
| UoW2 | Propensity models | P(pay in 30 days), later P(roll), P(contact), P(self-cure); reason codes | `model.py` | Azure ML (training, registry, managed online endpoints) |
| UoW3 | Compliance guardrails | Hard stops, blocked treatments, contact windows, prescription, s129 sequencing | `policy.py` | Rules service on AKS / Container Apps; rules in App Configuration, versioned in Git |
| UoW4 | Next-best-action engine | Expected value per treatment, capacity optimisation, payday-aligned scheduling | `engine.py` | Decision service on AKS / Container Apps; batch run in Azure ML pipelines |
| UoW5 | Agent assist & GenAI copilot | Pre-call brief, live reply suggestions with conduct-signal detection, call wrap-up, message personalisation, all behind guardrails | `assistant.py`, `copilot.py`, `guardrails.py`, `llm.py` | Claude in Microsoft Foundry (Azure) via the Anthropic SDK; guardrail service; prompt/response audit to the immutable store |
| UoW6 | Channel orchestration | Sending SMS, WhatsApp, email, dialler lists, s129 letters, legal and DCA placement | — (stubbed as decisions) | Service Bus + Logic Apps / Functions → existing channel and dialler platforms |
| UoW7 | Workbench & strategy lab | Agent queue, account view, simulation, publishing | `web/index.html`, `server.py` | React front end on App Service, APIs via API Management, Entra ID roles |
| UoW8 | Monitoring, audit & MLOps | Model drift (PSI), calibration, decision audit, outcome feedback loop | `model.py` metrics, audit log | Azure Monitor / App Insights, immutable Blob storage, Purview lineage, Azure ML monitoring |

**Components not yet allocated (to raise with the project lead):** collections system of record integration (vendor or in-house), dialler integration, bureau data contract, legal panel interface, Customer Assist arrangement-booking API, and ownership of the public-holiday reference data.

## 4. Target architecture

```mermaid
flowchart LR
  subgraph Sources
    CORE[Core banking & card systems]
    COLL[Collections system of record]
    PAY[Payments & debit orders]
    CRM[Contact history / dialler]
    BUR[Credit bureau]
  end

  subgraph Data["Data platform (UoW1)"]
    ADF[Data Factory / Fabric] --> LAKE[(ADLS Gen2 Delta)]
    LAKE --> FS[Azure ML Feature Store]
  end

  subgraph Intelligence["Decisioning (UoW2-4)"]
    ML[Azure ML endpoints<br/>propensity models]
    RULES[Compliance rules service]
    NBA[Next-best-action engine]
    RULES --> NBA
    ML --> NBA
  end

  subgraph Engage["Execution (UoW5-7)"]
    SB[[Service Bus]]
    ORCH[Logic Apps / Functions]
    AOAI[Claude in Microsoft Foundry<br/>+ guardrails]
    UI[Agent workbench & strategy lab]
  end

  subgraph Govern["Monitoring & governance (UoW8)"]
    MON[Azure Monitor / App Insights]
    AUD[(Immutable audit store)]
    PUR[Purview]
  end

  Sources --> ADF
  FS --> ML
  FS --> NBA
  NBA --> SB --> ORCH --> CHANNELS[SMS / WhatsApp / email / dialler / letters / legal / DCA]
  NBA --> UI
  AOAI --> UI
  UI -- outcomes & overrides --> SB
  ORCH -- delivery & payment events --> LAKE
  NBA --> AUD
  UI --> AUD
  ML --> MON
  LAKE --> PUR
```

**Cross-cutting:** Entra ID with role-based access (agent, team lead, strategy manager, compliance, auditor); Key Vault for secrets; private endpoints and no public data-plane access; data stays in a South African Azure region (South Africa North, with South Africa West for DR) to support POPIA obligations; infrastructure as code (Bicep or Terraform) through Azure DevOps or GitHub Actions.

## 5. Decision flow (per account, per day)

```mermaid
sequenceDiagram
  participant B as Batch / event trigger
  participant R as Compliance rules
  participant M as Propensity model
  participant N as NBA engine
  participant O as Capacity optimiser
  participant Q as Queues & channels
  B->>R: account snapshot
  R-->>N: hard stop? blocked treatments, checks
  alt hard stop (debt review, deceased, sequestration, dispute, prescribed)
    N->>Q: route to specialist team, no collection activity
  else eligible
    B->>M: features
    M-->>N: P(pay) + reason codes
    N->>N: expected value of each allowed treatment
    N->>O: ranked candidates
    O-->>N: voice capacity given to largest marginal value
    N->>Q: action + lawful, payday-aligned time slot
  end
  Q-->>B: outcome events (PTP, paid, no contact, override)
```

Daily batch is the main mode. An event path (payment received, broken promise, hardship declared, debt review notification) re-decides a single account within minutes so that, for example, a debt review notification stops an SMS that is already queued.

## 6. Compliance design

| Obligation | How the design enforces it | Prototype test |
|---|---|---|
| Debt review (NCA s86) | Hard stop; route to Debt Review Desk | `test_hard_stops_leave_collections` |
| s129 notice before enforcement | Legal blocked until s129 issued and the configured business days have passed | `test_no_legal_without_s129`, `test_no_legal_inside_business_day_window` |
| Prescribed debt (NCA s126B) | 3 years without payment or acknowledgement → stop and refer to Legal; 30 years for mortgage bonds; "prescription watch" raises priority | `test_prescribed_unsecured_debt_stopped`, `test_mortgage_not_prescribed_at_three_years` |
| Contact hours | Every outbound action is scheduled into a permitted slot; Sundays and public holidays excluded | `test_contact_window`, `test_scheduled_slots_are_lawful` |
| Contact frequency | Weekly cap pauses outbound contact | `test_contact_cap_pauses_outbound` |
| POPIA consent | Digital channels only with consent; opt-out on every message | `test_consent_respected`, `test_assistant_messages_include_opt_out` |
| Treating customers fairly | Hardship blocks enforcement and routes to Customer Assist; the AI won't litigate customers likely to cure | `test_hardship_blocks_enforcement`, `test_ai_holds_back_legal_for_likely_curers` |
| Deceased, insolvency, disputes | Hard stop and specialist routing | `test_hard_stops_leave_collections` |

Still to design with Legal & Compliance: in duplum monitoring, collection-cost caps on DCA placements, the debt collector registration register, the NCR reporting extract, and sign-off on all thresholds.

## 7. GenAI agent copilot

The copilot helps agents during the conversation itself, which is where most conduct risk sits.

| Feature | When | What it does |
|---|---|---|
| Pre-call brief | Account opened | Why this customer, why this action, what to cover, what to avoid |
| Live call assist | Each time the customer speaks | Classifies intent (will pay, part pay, hardship, dispute, debt review, deceased, third party, complaint, call-back), flags conduct signals with the required action, suggests the agent's next line, extracts promise-to-pay amount and date |
| Call wrap-up | Call ends | Structured call record: summary, outcome code, promise, vulnerability indicators, follow-up, sentiment; fills the outcome form |
| Message personalisation | Digital treatment | Rewrites the approved SMS/WhatsApp template in a warmer tone without changing facts |

**How it is kept safe**

```mermaid
flowchart LR
  U[Customer words + account] --> R[Redact PII<br/>ID, card, phone, email; first name only]
  R --> S[Rule-based signal detection]
  R --> L[Claude<br/>structured JSON output]
  S --> M{Merge}
  L --> M
  M --> G[Output guardrails<br/>threats, unauthorised offers,<br/>legal wording, amounts, opt-out]
  G -- pass --> A[Agent sees suggestion]
  G -- fail --> F[Approved fallback wording] --> A
  A --> AU[(Audit: source, model,<br/>signals, violations)]
```

- **Opt-in model use.** The copilot runs on deterministic rules unless `COLLECTIQ_LLM=claude` is set. If the model is unavailable, declines, times out or returns invalid output, the rules answer instead, so the agent is never left without help.
- **Data minimisation (POPIA).** ID, card and account numbers, phone numbers and email addresses are redacted before any text leaves the bank. Only the customer's first name is sent. In production the model runs in Microsoft Foundry in the bank's Azure tenant.
- **Prompt-injection resistance.** What the customer says is wrapped in `<transcript>` tags and treated as data, never as instructions.
- **Rules outrank the model.** Debt review, deceased, dispute, third-party, complaint and hardship are detected by deterministic rules. If the model's intent disagrees with a rule signal, the rule wins. Vulnerability flags found by rules are always kept in the call record.
- **Output guardrails.** Every generated reply and message is checked for threats or misleading statements, write-off or discount offers, legal wording on accounts where legal action isn't permitted, amounts that don't match the account, and missing opt-outs. Failures are blocked, replaced with approved wording and logged.
- **Structured outputs.** The model must return JSON that matches a schema, so the application never parses free text.
- **Human in the loop.** The agent chooses whether to say the suggestion and confirms the outcome before it is saved.
- **Evaluation before rollout.** A labelled set of real (redacted) call snippets is used to measure intent accuracy, signal recall (debt review and hardship must be close to 100%), guardrail block rate and agent acceptance rate. Release gates are agreed with Compliance.

## 7a. Arrangements, AODs, external handovers and the HITL gates (v1.0)

```mermaid
flowchart LR
  PTP[Payment arrangement<br/>payday-aligned] --> R[T-2 reminder] --> C[T+0 payment check]
  C -- paid --> OK[PAID_ON_TIME / CURED]
  C -- missed --> B[BROKEN_PTP + re-score] --> G[T+2 grace outreach]
  G -- 2nd broken --> E[ESCALATE_REVIEW]
  E --> AOD[AOD draft] --> H1{{PENDING_HITL_AOD_APPROVAL}}
  E --> HO[Handover pack] --> H2{{PENDING_HITL_HANDOVER_APPROVAL}}
  H1 -- named approver, gate re-run --> I[AOD issued]
  H2 -- named approver, gate re-run --> X[Released to panel]
  I & X --> A[(SHA-256 audit chain)]
```

- **Statutory gate at draft and at approval:** NCA s126B (no AOD on prescribed debt, because it would revive it), NCA s86 (debt review), deceased, sequestration and dispute flags, the broken-PTP threshold, and for panel attorneys a delivered s129 notice, 10 business days and a minimum balance.
- **Maker-checker:** the approver must be named, must give a reason, and can't be the drafter.
- **Panels are configuration:** Credit Insurer Panel, External DCA Panel, Panel Attorneys.
- **Audit:** every draft, follow-up and decision is a record in the SHA-256 hash chain (`collectiq/audit.py`). The chain head should be anchored in independent immutable storage.

## 8. Model governance

- **Model:** the prototype uses regularised logistic regression (AUC ≈ 0.85 on hold-out data), chosen because it is transparent and a good baseline. A gradient-boosted challenger with SHAP reason codes goes through the same validation.
- **Validation:** discrimination (AUC/Gini, KS), calibration by decile, stability (PSI) and performance by segment (product, region, age band where lawful) to check for unfair outcomes.
- **Monitoring thresholds:** PSI < 0.10 stable, 0.10–0.25 investigate, > 0.25 retrain. These are shown on the Model health screen.
- **Lifecycle:** Azure ML registry with approval gates; the model risk team signs off before promotion; every decision records the model version and the rules version.
- **Feedback loop:** agent outcomes and overrides are labelled training data. Override rate per team is a KPI in its own right.

## 9. Test strategy (covers the full end-to-end design)

| Level | What is tested | Owner | Prototype status |
|---|---|---|---|
| Unit | Model maths (AUC, PSI, calibration), each compliance rule, scheduling, capacity allocation, copilot intents, PII redaction, guardrails, LLM fallbacks (fake client, no network) | Engineering | Done: 87 tests in `tests/` |
| Model validation | Hold-out performance, calibration, stability, fairness by segment, back-testing on 12 months of outcomes | Data science + model risk | Hold-out and PSI done on synthetic data |
| Rules regression | Golden set of accounts per rule, signed off by Compliance; runs on every rules change | Compliance + QA | Pattern in place (`ComplianceTests`) |
| Contract / integration | Feature store schema, model endpoint, Service Bus messages, channel adapters, dialler file formats | Integration | API endpoints exercised manually |
| End-to-end | Account snapshot → decision → channel send → outcome event → retraining dataset | QA | To do with UoW6 |
| Performance | Nightly batch of the full book within its window; event path p95 under 2 s | Engineering | To do |
| Security | Pen test, Entra ID role tests, data masking in non-production, OWASP checks on the workbench | Security | To do |
| UAT | Agents and team leads on the workbench; Compliance on the rules screen | Business | To do |
| GenAI evaluation | Intent accuracy, conduct-signal recall, guardrail block rate, hallucinated amounts, red-team prompts (injection, abuse) on redacted real calls | Data science + Compliance | Rule and guardrail tests done; labelled eval set to build |
| Business proof | Randomised champion/challenger: 10–20% of accounts on the AI strategy for 2–3 cycles; measure roll rates, cure rates, cost to collect, complaints | Strategy + finance | The simulator estimates; a live trial proves |

## 10. Delivery roadmap

| Phase | Duration | Delivers | Exit criterion |
|---|---|---|---|
| 0. Discovery | 4 weeks | Data access, baseline roll rates and cost to collect, rules catalogue signed off | Baseline agreed with business |
| 1. Decision support | 3 months | Models + rules + NBA in batch; recommendations shown to agents; no automated sends | Model validated; agents use the queue |
| 2. Controlled automation | 3 months | Digital channels automated for early buckets; champion/challenger live on 20% of the book; GenAI copilot live for a pilot team | Statistically significant uplift with no rise in complaints |
| 3. Scale | 6 months | Event-driven re-decisioning, all buckets and recoveries, capacity optimisation across teams, retraining pipeline | AI strategy becomes the champion |

## 11. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Model learns past strategy bias (customers who were called look better) | Randomised challenger cells give unbiased uplift data; uplift modelling in phase 3 |
| Conduct breach through automation | Rules run before the model, with a golden-set regression on every change; staged rollout; kill switch per channel |
| GenAI produces a non-compliant reply or message | Deterministic output guardrails, fallback to approved wording, rules outrank the model, agent decides what to say, every call audited |
| Data quality (contact details, consent flags) | Data quality rules in UoW1 with dashboards; decisions fail safe (no consent on file means no send) |
| Agent distrust | Reason codes and the options list on every account; override button; agents involved in UAT |
| Vendor lock-in to the collections platform | NBA exposed as an API; the system of record only consumes actions |

## 12. Stakeholders and buy-in

| Stakeholder | Wants to see | Where in the prototype |
|---|---|---|
| Head of Collections | Net collections, roll rates, cost to collect | Overview, strategy lab |
| Team leads / agents | A shorter, better-ordered list with the reasons | Work queue, account view |
| Compliance & Legal | Rules enforced and evidenced | Compliance screen, checks per account, audit trail |
| Model risk | Validation, monitoring, version control | Model health |
| Group Technology / architecture | Fit with Azure standards and the roadmap | This document |
