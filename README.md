# Enterprise Integration Agent

An AI agent that resolves customer complaints across CRM, ERP, ticketing and email. It pulls data from
each system, checks company policy, proposes a resolution, **waits for a human to approve it**, then
updates every system and leaves a tamper-evident audit trail.

Each system sits behind an **adapter**. Replacing the mock CRM with HubSpot or Salesforce means writing one
class and changing one environment variable: the agent, the API and the MCP servers stay the same.

```
FastAPI · LangGraph · MCP (CRM, ERP, ticketing servers) · PostgreSQL · Redis / SQS · DeepEval · Docker · Terraform · AWS (CloudFront + Lambda + Aurora Serverless demo, ECS Fargate reference)
```

**Live demo: https://d1t9d15cv03hyf.cloudfront.net**: paste your own [Groq API key](https://console.groq.com/keys)
(free; it is used for your request only and never stored), connect as `demo-intake` to file a complaint, then
as `demo-supervisor` to approve it. The first request after a quiet spell takes ~30 s while the database wakes up.

## The workflow

```mermaid
flowchart LR
    A[Complaint<br/>POST /v1/complaints] --> B[intake<br/>open ticket, triage]
    B --> C[lookup_customer<br/>CRM]
    C --> D[lookup_order<br/>ERP + stock]
    D --> E[check_policy<br/>rules engine]
    E -->|allowed options| F[propose<br/>LLM picks + explains]
    E -->|blocked / risky| X[escalate<br/>ticket to a person]
    F --> G[request_approval]
    G --> H{{await_approval<br/>LangGraph interrupt}}
    H -->|approve| I[execute<br/>ERP refund/replacement,<br/>email, ticket, CRM note]
    H -->|reject| R[rejected<br/>ticket to a person]
    C -. not found .-> X
    D -. not found .-> X
    I -. permanent failure .-> X
    I --> Z[finalize]
    R --> Z
    X --> Z
```

1. A customer complaint arrives (`POST /v1/complaints`). A run is created and a job goes on the queue.
2. The agent opens a ticket and triages the complaint (category, order id, sentiment).
3. It retrieves the customer from the **CRM**.
4. It retrieves the order and stock levels from the **ERP**.
5. The **policy engine** (`policies/policies.yaml`) decides which resolutions are allowed: return windows by
   tier, late-delivery credits, stock, risk rules (suspended accounts, frequent complainers), refundable balance.
6. The model picks one allowed option and drafts the rationale and the customer email. Guardrails override it
   if it picks an option that isn't allowed or mentions an amount that isn't the approved one.
7. The run pauses (LangGraph `interrupt`, checkpointed in Postgres). An approver with a high enough limit
   approves, rejects, or picks another allowed option.
8. The agent executes: refund or replacement in the ERP, email to the customer, ticket resolved, CRM note.
9. Every step, tool call, denial, decision and failure is written to a hash-chained audit log.

## Architecture

```mermaid
flowchart TB
    subgraph clients[Clients]
        UI[Approvals console /]
        INT[Web form / email intake]
    end
    subgraph core[Agent]
        API[FastAPI]
        Q[(Redis or SQS)]
        W[Worker]
        ENG[LangGraph engine]
        GW[Tool gateway<br/>permissions · retries · timeouts · audit]
    end
    subgraph adapters[Adapters: one per system]
        MC[McpCRMAdapter]
        ME[McpERPAdapter]
        MT[McpTicketingAdapter]
    end
    subgraph mcp[MCP servers]
        SC[crm server] --> AC[Mock CRM / HubSpot / Salesforce]
        SE[erp server] --> AE[Mock ERP / SAP / NetSuite]
        ST[ticketing server] --> AT[Mock helpdesk / Zendesk + email]
    end
    PG[(PostgreSQL<br/>runs · approvals · audit · checkpoints)]
    LLM[Groq model<br/>or heuristic]

    UI & INT --> API --> Q --> W --> ENG
    API --> ENG
    ENG --> GW --> MC & ME & MT
    MC --> SC
    ME --> SE
    MT --> ST
    ENG --> LLM
    API & W --> PG
```

| Piece | Where | Notes |
| --- | --- | --- |
| Adapter contract | [`app/adapters/base.py`](app/adapters/base.py) | `CRMAdapter`, `ERPAdapter`, `TicketingAdapter`, `EmailAdapter` protocols, neutral domain models, neutral errors (`NotFoundError`, `TransientError`, `ValidationFailed`). |
| Mock systems | [`app/adapters/mock/`](app/adapters/mock/) | DB-backed CRM, ERP, helpdesk and email outbox with seeded customers and orders. Writes are idempotent. |
| HubSpot CRM | [`app/adapters/hubspot.py`](app/adapters/hubspot.py) | Real HubSpot v3 API mapping, a drop-in for the mock CRM. |
| MCP servers | [`app/mcp_servers/`](app/mcp_servers/) | Each wraps whichever adapter it's given and exposes it as MCP tools over Streamable HTTP. |
| MCP client adapters | [`app/adapters/mcp_client.py`](app/adapters/mcp_client.py) | Satisfy the same protocols by calling the MCP servers. |
| Registry | [`app/adapters/registry.py`](app/adapters/registry.py) | The only file that knows vendor names. |
| Workflow | [`app/agent/graph.py`](app/agent/graph.py), [`engine.py`](app/agent/engine.py) | LangGraph state machine, durable checkpoints, crash-safe resume. |
| Policy engine | [`app/agent/policy.py`](app/agent/policy.py) | Deterministic. The model chooses among options; it never invents them. |
| Reasoning | [`app/agent/llm.py`](app/agent/llm.py) | Groq model with structured output, or a heuristic with no model. Model failure falls back to the heuristic. |
| Gateway | [`app/agent/gateway.py`](app/agent/gateway.py) | Every tool call: scope check, approval grant check, retries with backoff on transient errors, timeout, audit. |
| Permissions | [`app/permissions.py`](app/permissions.py) | Roles, scopes, approval limits, `ActionGrant`. |
| Audit | [`app/audit.py`](app/audit.py) | Append-only, SHA-256 hash chain per run, secrets redacted, `verify()` detects edits. |
| Jobs | [`app/jobs/queue.py`](app/jobs/queue.py), [`app/worker.py`](app/worker.py) | Inline, Redis (reliable queue + dead letters) or SQS (+ DLQ via redrive). |
| API | [`app/api/main.py`](app/api/main.py) | Complaints, workflows, approvals, audit, integrations. Console at `/`. |

## Replacing the mock CRM with HubSpot or Salesforce

The agent depends on the `CRMAdapter` protocol, not on any vendor:

```python
class CRMAdapter(Protocol):
    async def get_customer(self, customer_id: str) -> Customer: ...
    async def find_customer_by_email(self, email: str) -> Customer: ...
    async def log_interaction(self, customer_id: str, summary: str) -> InteractionReceipt: ...
```

**HubSpot** ships with the project:

```bash
CRM_ADAPTER=hubspot
HUBSPOT_ACCESS_TOKEN=<private app token with contacts read/write>
```

**Your own system** (Salesforce, Dynamics, an in-house CRM): write a class with those three methods that maps
your records onto `Customer` and raises the neutral errors, then point the setting at it:

```bash
CRM_ADAPTER=mycompany.integrations.salesforce:SalesforceCRMAdapter
```

The class may take `settings` in its constructor. Before switching, run it through the contract suite in
[`tests/test_adapter_contract.py`](tests/test_adapter_contract.py) (it already runs against the mocks directly and
over MCP). The same applies to ERP, ticketing and email.

To change it behind MCP instead, so every MCP client gets the new system, set the backend on the server:
`CRM_BACKEND=hubspot python -m app.mcp_servers crm`. The agent keeps `CRM_ADAPTER=mcp` and doesn't change.

## Permissions

| Role | Can | Approval limit |
| --- | --- | --- |
| `intake` | submit complaints | – |
| `support_agent` | submit, read, decide | $100 |
| `supervisor` | submit, read, decide | $1,000 |
| `finance_manager` | read, decide | $25,000 |
| `auditor` | read workflows and audit trails | – |
| `admin` | everything, incl. `/v1/integrations` | $25,000 |

- The **agent** can read every system and write low-risk records (ticket comments, CRM notes, email). It holds
  no refund or replacement permission. After a human approves, it gets an `ActionGrant` for that one order,
  capped at the approved amount.
- Separation of duties: whoever submitted a complaint can't approve it.
- Anyone who may decide can reject; approving needs a limit at least as high as the amount.
- Denials are audited.

## Error handling

| Failure | What happens |
| --- | --- |
| Transient (timeout, 429, 5xx, MCP server down) | Gateway retries with exponential backoff (3 attempts). |
| Still failing | The job fails; the queue retries it; after 3 attempts it's dead-lettered and the run is marked `failed`. |
| Crash halfway through execution | The job retries from the last checkpoint. Refund, replacement, ticket and email calls carry idempotency keys, so nothing happens twice. |
| Permanent (not found, rejected by the system, out of stock) | The run is escalated: the ticket goes to a person with the agent's findings. |
| Model outage or bad output | Falls back to the heuristic; guardrails override out-of-policy choices. Both audited. |
| Two approvers at once | The approval row is locked; the second gets `409`. |

## Run it

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
cp .env.example .env      # demo API keys, heuristic reasoner, mock systems, inline jobs
uv sync
uv run uvicorn app.api.main:app --reload
```

Open http://localhost:8000, connect with `demo-intake` to submit a complaint, then with `demo-supervisor` to
approve it. API docs are at `/docs`.

To go through the MCP protocol without starting the servers, set every `*_ADAPTER=mcp_local`: the mock
systems' MCP servers then run inside the API process. `RUN_JOBS_IN_REQUEST=true` runs each job inside the
request that created it, for serverless hosts that freeze after responding.

### Full stack with Docker

Postgres, Redis, the three MCP servers, the API and a worker. The agent reaches every system through MCP.

```bash
cp .env.example .env
docker compose up --build
```

### Using a Groq model

The project follows a bring-your-own-key rule: keys go in `.env` (gitignored) or per request, never in code.

- **Local / internal**: `LLM_PROVIDER=groq`, `LLM_KEY_MODE=server`, `GROQ_API_KEY=gsk_...` in `.env`.
- **Public deployment**: `LLM_KEY_MODE=byok`. Each caller sends `X-Groq-Api-Key` (the console has a field for
  it); the key is checked against Groq's model list (no tokens spent), used in memory for that run only, and
  never reaches the queue, database, checkpoints or logs. Get a key at
  [console.groq.com/keys](https://console.groq.com/keys).

### Try it with curl

```bash
curl -X POST localhost:8000/v1/complaints -H "X-API-Key: demo-intake" -H "Content-Type: application/json" \
  -d '{"customer_email":"maria.lopez@example.com","subject":"Blender arrived broken","body":"My order ORD-5001 arrived with a cracked jug."}'

curl localhost:8000/v1/approvals -H "X-API-Key: demo-supervisor"
curl -X POST localhost:8000/v1/approvals/<approval_id>/decision -H "X-API-Key: demo-supervisor" \
  -H "Content-Type: application/json" -d '{"approved": true}'
curl localhost:8000/v1/workflows/<run_id>/audit -H "X-API-Key: demo-auditor"
```

Seeded scenarios worth trying: `james.chen@example.com` + ORD-5002 (wrong item, $89: a support agent can
approve), `aisha.rahman@example.com` + ORD-5003 (late, platinum 20% credit), ORD-5007 (out of stock: refund
only), ORD-5004 (outside the window: escalated), `tom.becker@example.com` (risk review: escalated).

## Tests and evaluation

```bash
uv run pytest -q                                   # 63 tests: contract, workflow, API, policy, permissions
uv run deepeval test run evals/test_agent_eval.py  # agent evaluation
```

The DeepEval suite runs nine scenarios through the real workflow and scores:

- **Triage Category**, **Resolution** and **Tool Usage** (deterministic): the right category and resolution,
  every expected system called, and no forbidden call (no refund on an escalated case).
- **Customer Reply Quality** and **Policy Faithfulness** (GEval with a Groq judge, when `GROQ_API_KEY` is set).

Without a key it scores the heuristic reasoner on the deterministic metrics; one scenario with indirect wording
is marked as an expected miss for the heuristic.

## Deploy to AWS

Two Terraform layouts for the same code:

| | [`infra/terraform`](infra/terraform): live demo | [`infra/terraform-ecs`](infra/terraform-ecs): production reference |
|---|---|---|
| Entry point | CloudFront (HTTPS) | Application Load Balancer |
| Compute | One Lambda function (API, jobs, MCP servers in-process) | ECS Fargate: API, autoscaled worker, three MCP services |
| Jobs | Finish inside the request | SQS with dead-letter queue |
| Database | Aurora PostgreSQL Serverless v2, scales to zero, IAM sign-in | RDS PostgreSQL, password in Secrets Manager |
| Groq | Each visitor brings their own key | Own key per request, or a server key |
| Cost when idle | ~$0: billed per request (plus Aurora storage) | ~$4/day (NAT, ALB, RDS, Fargate) |

### Live demo: CloudFront + Lambda + Aurora Serverless

```mermaid
flowchart LR
    U[Browser] -->|HTTPS| CF[CloudFront]
    CF --> FN
    subgraph FN[Lambda function]
        API[FastAPI + LangGraph] -->|MCP| M[CRM / ERP / ticketing<br/>MCP servers]
    end
    API -->|IAM token, TLS| DB[(Aurora PostgreSQL<br/>Serverless v2, min 0 ACU)]
    M --> DB
    API -.->|visitor's own key| G[Groq]
```

- **Pay per use.** No VPC, NAT gateway, load balancer or always-on server. Lambda and CloudFront bill per
  request; Aurora pauses at 0 ACU when idle (the first request after a pause waits ~15 s while it resumes).
- **No stored secrets.** The function signs a 15-minute IAM token for each database connection
  ([`app/db_auth.py`](app/db_auth.py)); its role may connect only as `eia_app`. No Groq key is held either:
  visitors paste their own, it is checked against Groq's model list (no tokens spent) and used in memory for
  that run.
- **Same agent.** The [Lambda Web Adapter](https://github.com/aws/aws-lambda-web-adapter) runs the FastAPI app
  unchanged; `RUN_JOBS_IN_REQUEST=true` finishes each workflow step inside its request, and
  `*_ADAPTER=mcp_local` hosts the mock systems' MCP servers in the same process.

Needs an Aurora PostgreSQL Serverless v2 cluster with IAM authentication (on AWS free-plan accounts, create
one with *express configuration*; it can be shared with other projects).

```bash
uv run python scripts/aurora_init.py <cluster-id>     # once: database `eia` + IAM-only role `eia_app`

cd infra/terraform
cp terraform.tfvars.example terraform.tfvars          # set aurora_cluster_identifier
terraform init
terraform apply -target=aws_ecr_repository.app        # the image repository

REPO=$(terraform output -raw ecr_repository_url)
aws ecr get-login-password | docker login --username AWS --password-stdin ${REPO%%/*}
docker build --platform linux/amd64 --provenance=false -f ../../Dockerfile.lambda -t $REPO:latest ../..
docker push $REPO:latest

terraform apply                                       # Lambda, IAM, CloudFront; prints `url`
```

To roll out a new image: push it, then
`aws lambda update-function-code --function-name eia-demo --image-uri $REPO:latest`.
`terraform destroy` removes everything it created (the Aurora cluster is not managed here).

### Production layout: ECS Fargate

[`infra/terraform-ecs`](infra/terraform-ecs) creates a VPC, RDS PostgreSQL (password managed by RDS in Secrets
Manager), SQS with a dead-letter queue and alarm, ECR, an ECS Fargate cluster running the API behind an ALB,
the worker (scaled on queue depth) and the three MCP servers (private, reached through ECS Service Connect),
CloudWatch logs and least-privilege IAM roles. It uses the main `Dockerfile`.

Before production: remote encrypted state (the backend block is in `versions.tf`), HTTPS with your own
domain, your identity provider instead of API keys, Alembic migrations instead of `create_all`, and the real
adapters.

## Project layout

```
app/
  adapters/        contract, mock systems, HubSpot, MCP client adapters, registry
  agent/           LangGraph graph, engine, policy engine, reasoning, tool gateway
  api/             FastAPI app
  jobs/            queue backends and job handlers
  mcp_servers/     CRM, ERP and ticketing MCP servers
  static/          approvals console
  audit.py  permissions.py  runs.py  db.py  config.py  services.py  worker.py
policies/          company policy (rules + documents)
evals/             DeepEval scenarios, harness, metrics
tests/             pytest suite
infra/terraform/      AWS live demo (CloudFront + Lambda + Aurora Serverless)
infra/terraform-ecs/  AWS ECS Fargate (production reference)
scripts/              one-time Aurora database setup
```
