CodeLens AI — SDE-2 Implementation Specification
Project type: AI-powered developer platform
Target: SDE-2 / Senior SDE-1 portfolio-level project
Primary stack: React + TypeScript + Python + FastAPI
Core differentiator: Dependency-aware PR risk and change-impact analysis

1. Product Definition
1.1 What is CodeLens AI?
CodeLens AI analyzes a software repository and builds a continuously updated representation of:
- source files
- functions/classes
- imports
- function calls
- dependencies
- API endpoints
- complexity
- Git history
- security findings
- test coverage
- semantic relationships
It then uses this information to answer:
"What will be affected if I change this?"
and:
"How risky is this pull request?"
The AI is the reasoning/explanation layer, while the underlying repository intelligence comes from deterministic code analysis.

2. The Core Problem
Developers working on large repositories often don't know:
- where functionality is implemented
- which modules depend on a particular function
- what APIs a change affects
- which tests need modification
- whether a change creates architectural risk
- whether a frequently modified module is becoming a hotspot
Existing AI coding assistants are good at generating code, but the important product opportunity here is:
Understand the entire system before recommending changes.

3. Primary Users
Developer
Wants:
"Where is authentication implemented?"
Reviewer
Wants:
"What could this PR break?"
Tech Lead
Wants:
"Which parts of our architecture are becoming risky?"
Engineering Manager
Wants:
"Which modules have the highest engineering risk?"

4. Product Scope
V1 — Must Have
Repository
- GitHub repository connection
- Repository ingestion
- Repository versioning
- Commit tracking
Code intelligence
- File discovery
- Language detection
- AST parsing
- Function extraction
- Class extraction
- Import analysis
- Function-call relationships
- Dependency graph
Code quality
- LOC
- complexity
- coupling
- dependency count
- duplication candidates
Search
- symbol search
- file search
- semantic code search
AI
- repository-aware Q&A
- source references
- architecture explanation
Impact analysis
- symbol selection
- dependency traversal
- blast-radius calculation
- impacted API detection
- impacted frontend component detection
PR analysis
- GitHub PR ingestion
- changed-file analysis
- risk scoring
- affected modules
- suggested tests
- AI explanation

5. V2
After V1 is stable:
- Git history intelligence
- engineering hotspots
- test coverage analysis
- security integration
- incremental repository analysis
- ML-based risk prediction
- architecture evolution
- PR comments
- Slack notifications

6. V3
Only after everything above works:
- VS Code extension
- multiple organizations
- team analytics
- custom risk rules
- self-hosted deployment
- enterprise SSO
- advanced ML models

7. What We Are Explicitly NOT Building
This is important for keeping the project finishable.
Do not initially build:
- your own LLM
- Kubernetes
- microservices everywhere
- mobile application
- 20 programming languages
- real-time collaborative editor
- full IDE
- custom graph database
- autonomous coding agent
The goal is depth, not feature count.

8. High-Level Architecture
                         ┌─────────────┐
                         │   GitHub    │
                         └──────┬──────┘
                                │
                         Webhooks / API
                                │
                                ▼
                     ┌────────────────────┐
                     │   FastAPI Gateway  │
                     └─────────┬──────────┘
                               │
               ┌───────────────┼────────────────┐
               │               │                │
               ▼               ▼                ▼
          PostgreSQL         Redis          Object Storage
               │               │
               │               ▼
               │        ┌──────────────┐
               │        │ Celery Worker │
               │        └───────┬──────┘
               │                │
               │      ┌─────────┼─────────┐
               │      ▼         ▼         ▼
               │   Parser     Graph     Metrics
               │   Engine     Engine    Engine
               │      │         │         │
               │      └─────────┼─────────┘
               │                │
               │                ▼
               │          Qdrant Vector DB
               │                │
               └────────────────┼───────────────┐
                                ▼               │
                           AI/RAG Engine        │
                                │               │
                                ▼               │
                           Risk Engine ◄────────┘
                                │
                                ▼
                           React Frontend

9. Architecture Philosophy
The most important design principle:
Deterministic intelligence first, AI second.
Bad:
User
 ↓
LLM
 ↓
"Probably auth.js"
Good:
Repository
 ↓
AST
 ↓
Symbols
 ↓
Dependency Graph
 ↓
Retrieval
 ↓
Evidence
 ↓
LLM
 ↓
Explanation
This gives you a strong answer when an interviewer asks:
"How do you prevent hallucinations?"

10. Frontend Stack
Core
- React
- TypeScript
- Vite
UI
- Tailwind CSS
- shadcn/ui
State
- Zustand
Server state
- TanStack Query
Visualization
- React Flow
Code editor
- Monaco Editor
Charts
- Recharts

11. Frontend Architecture
frontend/
│
├── src/
│   ├── app/
│   │
│   ├── components/
│   │
│   ├── features/
│   │   ├── repositories/
│   │   ├── architecture/
│   │   ├── code-explorer/
│   │   ├── impact-analysis/
│   │   ├── pull-request/
│   │   ├── assistant/
│   │   └── health/
│   │
│   ├── pages/
│   │
│   ├── hooks/
│   │
│   ├── stores/
│   │
│   ├── api/
│   │
│   └── types/
│
└── package.json

12. Main UI
Dashboard
Repository Health
────────────────────────────

Health Score       82

Files              1,284
Symbols            9,431
Dependencies       18,204
High Risk Modules  17

Complexity         71
Security           91
Test Coverage      76

13. Architecture Page
Interactive dependency graph.
Example:
                 API Controller
                       │
                       ▼
                VoyageService
                 /          \
                ▼            ▼
          DraftService   CargoService
               │              │
               ▼              ▼
          DraftModel      CargoModel
Users can:
- zoom
- search
- click nodes
- inspect dependencies
- inspect dependents
- highlight blast radius
- filter relationship types

14. Code Explorer
Three-pane UI:
┌─────────────┬─────────────────────┬───────────────┐
│ File Tree   │ Monaco Editor       │ Symbol Info   │
│             │                     │               │
│ src/        │ calculateDraft()    │ Dependencies  │
│ services/   │                     │               │
│ models/     │                     │ Callers       │
│ api/        │                     │               │
└─────────────┴─────────────────────┴───────────────┘

15. Backend Stack
Language
Python 3.x
Framework
FastAPI
ORM
SQLAlchemy
Validation
Pydantic
Migrations
Alembic
Database
PostgreSQL
Queue
Redis
Workers
Celery

16. Why Python?
Python gives you one ecosystem for:
API
+
AST processing
+
ML
+
AI
+
data processing
+
Git analysis
That makes it an excellent backend choice for this project.

17. Code Analysis Engine
This is the heart of CodeLens.
Use Tree-sitter as the parser layer. Tree-sitter produces concrete syntax trees and supports incremental parsing; official bindings include Python. 
Pipeline:
Source file
     ↓
Language detector
     ↓
Tree-sitter
     ↓
Syntax tree
     ↓
AST extractor
     ↓
Normalized symbols
Start with:
V1 languages
TypeScript
JavaScript
Python
That's enough.

18. Why Tree-sitter?
Suppose:
def calculate_draft(vessel):
    ...
Tree-sitter gives you structured nodes representing the function and its source locations rather than forcing you to parse source with regular expressions. It also supports retaining/updating syntax trees for changed source, which is useful for incremental analysis. 

19. Symbol Model
Normalize different languages into your own model.
{
  "name": "calculate_draft",
  "type": "function",
  "language": "python",
  "file": "services/draft.py",
  "start_line": 42,
  "end_line": 87
}
Same model for:
JavaScript function
TypeScript function
Python function
Java class method

20. Relationship Model
Build relationships such as:
IMPORTS
CALLS
EXTENDS
IMPLEMENTS
DEFINES
EXPOSES
USES
Example:
VoyageController
      │
     CALLS
      ▼
VoyageService
      │
     CALLS
      ▼
DraftService

21. Database Design
users
id
email
password_hash
created_at
organizations
id
name
created_at
repositories
id
organization_id
name
github_url
default_branch
created_at
repository_versions
id
repository_id
commit_sha
branch
status
created_at
files
id
repository_version_id
path
language
hash
size
symbols
id
file_id
name
type
start_line
end_line
signature
relationships
id
source_symbol_id
target_symbol_id
relationship_type
metrics
id
symbol_id
complexity
loc
fan_in
fan_out
pull_requests
id
repository_id
github_pr_id
base_commit
head_commit
status
risks
id
pull_request_id
symbol_id
risk_type
severity
score

22. Graph Storage
For V1:
PostgreSQL.
Don't use Neo4j initially.
Your graph is represented through:
relationships
----------------
source_symbol
target_symbol
relationship_type
Then queries can use recursive SQL or application-level graph traversal.
This gives you something interesting to explain:
"I evaluated Neo4j but chose PostgreSQL initially because the graph relationships are tightly coupled to repository/version/symbol metadata and the scale didn't justify another datastore."
That's an excellent SDE-2 trade-off discussion.

23. Vector Search
Use Qdrant for semantic code retrieval.
Qdrant is designed for vector/semantic search and supports metadata filtering, which is particularly useful for restricting searches to a repository, commit, language, file, or symbol. 
Pipeline:
Function/Class
      ↓
Code chunk
      ↓
Embedding
      ↓
Qdrant
Metadata:
{
  "repository_id": 12,
  "commit_sha": "abc123",
  "file": "services/draft.py",
  "symbol": "calculate_draft",
  "language": "python"
}

24. RAG Architecture
User:
"Where is authentication handled?"
System:
Question
   ↓
Query classifier
   ↓
 ┌──────────────┬──────────────┐
 ▼              ▼              ▼
Symbol Search  Vector Search  Graph Search
 └──────────────┬──────────────┘
                ▼
          Reranking
                ▼
          Context Builder
                ▼
               LLM
                ▼
       Answer + References
Qdrant supports both semantic search and filtering, which fits the repository-scoped retrieval model. 

25. AI Grounding
Every AI response should ideally contain:
Answer

Sources:
─────────────────────
draft_service.py
Lines 42–87

voyage_service.py
Lines 103–126
The user can click the source and open it in Monaco.

26. Signature Feature — Change Impact Analysis
This is the most important feature.
User selects:
calculate_draft()
System performs:
Selected symbol
       ↓
Direct callers
       ↓
Indirect callers
       ↓
API endpoints
       ↓
Frontend consumers
       ↓
Tests
       ↓
Risk signals

27. Graph Algorithm
Use DFS/BFS.
Example:
calculateDraft()
       │
       ├── finalizeVoyage()
       │       │
       │       └── /voyage/finalize
       │
       ├── DraftController
       │       │
       │       └── /draft
       │
       └── VoyageDashboard
Calculate:
direct dependents
indirect dependents
depth
fan-out
fan-in
Also detect cycles.

28. Blast Radius
Example:
Impact Analysis
──────────────────────

Risk: HIGH

Direct dependencies      4
Indirect dependencies   17
APIs affected             2
Frontend components       5
Tests affected            8

Blast Radius             36

29. PR Risk Engine
For every PR calculate:
Risk Score =
  dependency impact
+ complexity
+ change size
+ historical churn
+ test coverage
+ security
For example:
Dependency impact    25%
Complexity           20%
Change size          15%
Historical risk      15%
Test coverage        15%
Security             10%
Keep these weights configurable.

30. ML Layer
Don't start with ML.
First create deterministic signals.
Then collect:
commit
files changed
lines changed
complexity
dependency count
author
historical bugs
test coverage
Label:
Did this change introduce a defect?
Then train:
XGBoost
Input:
complexity
churn
dependency centrality
LOC changed
files changed
test coverage
historical failure rate
Output:
probability_of_defect
Example:
ML Risk Probability: 0.78
The LLM can then explain why based on the evidence.

31. Git Intelligence
Use Git history to calculate:
File churn
draft_service.py
Changes: 43
Co-change
draft_service.py
frequently changed with
voyage_service.py
Hotspot
High complexity
+
High churn
+
High dependency centrality
=
HOTSPOT

32. PR Workflow
Developer opens PR
        ↓
GitHub webhook
        ↓
FastAPI
        ↓
Create analysis job
        ↓
Redis
        ↓
Celery worker
        ↓
Fetch diff
        ↓
Incremental analysis
        ↓
Dependency impact
        ↓
Risk scoring
        ↓
AI explanation
        ↓
Store result
        ↓
React dashboard

33. Incremental Analysis
This is essential for SDE-2.
Don't:
PR changes 3 files
        ↓
Analyze 500,000 lines
Instead:
Base commit
      +
Head commit
      ↓
Git diff
      ↓
Changed files
      ↓
Changed symbols
      ↓
Affected graph nodes
      ↓
Recalculate only impacted data
Tree-sitter's incremental parsing capabilities are useful to this overall design because the parser can work with an existing syntax tree when source changes. 

34. Async Job Architecture
Analysis shouldn't happen inside the HTTP request.
POST /repositories/123/analyze

        ↓

{
  "job_id": "abc"
}

        ↓

Redis

        ↓

Celery Worker

        ↓

Parser
Graph
Metrics
Embedding
Risk
Frontend polls:
GET /jobs/abc
or later use WebSockets/SSE for live progress.

35. Job States
QUEUED
   ↓
CLONING
   ↓
PARSING
   ↓
GRAPH_BUILDING
   ↓
INDEXING
   ↓
RISK_ANALYSIS
   ↓
COMPLETED
Failure:
FAILED
with retry support.

36. Reliability Requirements
This is where I'd deliberately make the project SDE-2 quality.
Implement:
Idempotency
repository_id + commit_sha
should uniquely identify an analysis.
Retry
Transient failures:
1st attempt
 ↓
2nd attempt
 ↓
3rd attempt
 ↓
dead-letter
Timeouts
Prevent:
worker hangs forever
Job locking
Prevent two workers processing the same repository version.

37. Observability
Use:
OpenTelemetry
Prometheus
Grafana
Track:
analysis_duration
queue_latency
files_processed
parse_errors
embedding_latency
LLM_latency
LLM_cost
worker_failures
Example dashboard:
Analysis Performance

Average analysis time      48 sec
P95 analysis time          91 sec
Queue latency               4 sec
Failed jobs                 1.2%
LLM cost / PR               $0.08

38. Security
Important because you're processing source code.
Implement:
- GitHub OAuth
- encrypted secrets
- repository access validation
- tenant isolation
- API authentication
- rate limiting
- file-size limits
- archive bomb protection
- malicious repository handling
- no execution of arbitrary repository code
Very important:
The analyzer should parse source code.
It should not execute repository code during analysis.

39. Multi-Tenant Design
Even for a personal project, design:
Organization
     ↓
Repository
     ↓
RepositoryVersion
Every query should be scoped:
organization_id
repository_id
This allows you to discuss:
"How would you convert this into a SaaS product?"

40. API Design
Repository
POST   /api/repositories
GET    /api/repositories
GET    /api/repositories/{id}
DELETE /api/repositories/{id}
Analysis
POST /api/repositories/{id}/analyze
GET  /api/repositories/{id}/analysis
GET  /api/jobs/{id}
Architecture
GET /api/repositories/{id}/graph
GET /api/repositories/{id}/symbols
GET /api/repositories/{id}/dependencies
Search
GET  /api/repositories/{id}/search
POST /api/repositories/{id}/semantic-search
AI
POST /api/repositories/{id}/assistant
Impact
POST /api/repositories/{id}/impact-analysis
PR
GET  /api/repositories/{id}/pull-requests
POST /api/pull-requests/{id}/analyze
GET  /api/pull-requests/{id}/risk

41. Repository Structure
codelens/
│
├── frontend/
│
├── backend/
│   ├── app/
│   │   ├── api/
│   │   ├── models/
│   │   ├── schemas/
│   │   ├── services/
│   │   ├── repositories/
│   │   ├── workers/
│   │   ├── core/
│   │   └── main.py
│   │
│   └── tests/
│
├── analyzer/
│   ├── parsers/
│   ├── extractors/
│   ├── graph/
│   ├── metrics/
│   ├── git/
│   ├── security/
│   └── embeddings/
│
├── ml/
│   ├── datasets/
│   ├── features/
│   ├── training/
│   └── models/
│
├── infrastructure/
│   ├── docker/
│   ├── nginx/
│   └── terraform/
│
├── docs/
│   ├── architecture.md
│   ├── api.md
│   ├── database.md
│   └── decisions/
│
├── docker-compose.yml
└── README.md

42. Development Roadmap
I'd build this over 16–20 weeks part-time, rather than rushing it.
Sprint 0 — Architecture
1 week
Deliver:
- PRD
- architecture diagram
- DB schema
- API contract
- repository structure
- ADRs

Sprint 1 — Platform foundation
1–2 weeks
Build:
- React
- FastAPI
- PostgreSQL
- authentication
- repository CRUD
- Docker Compose

Sprint 2 — Repository ingestion
1–2 weeks
Build:
GitHub
 ↓
Clone
 ↓
File discovery
 ↓
Language detection
Support:
- GitHub
- ZIP

Sprint 3 — AST analyzer
2 weeks
Implement:
- Tree-sitter
- JS
- TS
- Python
- symbol extraction
- source locations
Tree-sitter's parser model is well suited to this because it produces syntax trees with nodes carrying source positions and supports multiple language bindings. 

Sprint 4 — Dependency graph
2 weeks
Implement:
- imports
- function calls
- classes
- relationships
- graph traversal
- cycle detection
Then build the architecture UI.

Sprint 5 — Metrics
1 week
Implement:
- LOC
- complexity
- coupling
- fan-in
- fan-out
- hotspot candidates

Sprint 6 — Semantic search
1–2 weeks
Implement:
chunking
 ↓
embeddings
 ↓
Qdrant
 ↓
semantic search
Use metadata filters for repository/commit/language/symbol scoping; Qdrant supports payload filtering and indexing for this purpose. 

Sprint 7 — AI Assistant
1–2 weeks
Implement:
- query classification
- hybrid retrieval
- context builder
- LLM
- citations
- conversation history

Sprint 8 — Impact Analysis
2 weeks
This is your major feature.
Implement:
- symbol selection
- dependency traversal
- blast radius
- API impact
- frontend impact
- test impact
- risk score

Sprint 9 — GitHub PR Intelligence
2 weeks
Implement:
PR webhook
 ↓
Diff
 ↓
Incremental analysis
 ↓
Impact analysis
 ↓
Risk
 ↓
AI report

Sprint 10 — ML
1–2 weeks
Build:
Git history dataset
 ↓
Feature engineering
 ↓
XGBoost
 ↓
Risk probability
Do not make this block the launch of the platform.

Sprint 11 — Production engineering
2 weeks
Add:
- Redis/Celery reliability
- retries
- idempotency
- rate limiting
- OpenTelemetry
- Prometheus
- Grafana
- CI/CD
- Terraform
- cloud deployment

43. Definition of Done
I would consider the project genuinely SDE-2-quality when this workflow works:
1. Connect GitHub repository

          ↓

2. CodeLens analyzes repository

          ↓

3. Architecture graph appears

          ↓

4. Developer searches:
   "Where is authentication implemented?"

          ↓

5. AI answers with actual source references

          ↓

6. Developer selects a function

          ↓

7. Clicks "Analyze Impact"

          ↓

8. System shows dependency blast radius

          ↓

9. Developer opens a PR

          ↓

10. CodeLens automatically analyzes it

          ↓

11. Risk score generated

          ↓

12. AI explains the risk

          ↓

13. Suggested tests displayed
If you can demo that entire flow, that's your project.

44. Final Technology Stack

[TABLE]
| Layer | Technology |
| Frontend | React |
| Language | TypeScript |
| Build | Vite |
| UI | Tailwind + shadcn/ui |
| State | Zustand |
| API state | TanStack Query |
| Graph UI | React Flow |
| Code editor | Monaco |
| Backend | Python |
| API | FastAPI |
| Validation | Pydantic |
| ORM | SQLAlchemy |
| Migration | Alembic |
| Database | PostgreSQL |
| Queue | Redis |
| Workers | Celery |
| Parser | Tree-sitter |
| Vector DB | Qdrant |
| Embeddings | Sentence Transformers / API |
| LLM | OpenAI API initially |
| ML | XGBoost + scikit-learn |
| Git | GitPython |
| Security | Semgrep + npm/pip scanners |
| Containers | Docker |
| CI/CD | GitHub Actions |
| IaC | Terraform |
| Monitoring | Prometheus + Grafana |
| Telemetry | OpenTelemetry |
| Reverse proxy | Nginx |
| Cloud | AWS |
[/TABLE]

45. What I'd emphasize in your SDE-2 interview
Don't present it as:
"I made an AI project."
Present it as:
"I built a developer platform that maintains a continuously updated code intelligence graph and uses that graph, static analysis, Git history and semantic retrieval to calculate change impact and provide grounded AI explanations for pull requests."
Then be prepared to go deep into five areas:
                  CodeLens AI
                      │
       ┌──────────────┼──────────────┐
       ▼              ▼              ▼
    Parsing         Graph           AI/RAG
       │              │              │
       └──────────────┼──────────────┘
                      ▼
                Impact Analysis
                      │
                      ▼
                  PR Risk
                      │
                      ▼
                Production System
Those five areas are where I'd spend most of the engineering effort.
The project becomes particularly strong because you can demonstrate DSA (graphs), backend engineering (FastAPI/Postgres), distributed processing (Redis/Celery), AI/RAG, ML, frontend architecture, Git integration, observability, security, and system design—all through one coherent product.
Recommended build order
Do not start with the AI.
Start:
Repository → Parser → Symbols → Dependency Graph → Impact Analysis → PR Risk → RAG/AI → ML → Production/Scale
That order is deliberate. The code intelligence graph is the actual product moat; AI sits on top of it.
https://tree-sitter.github.io/tree-sitter/?utm_source=chatgpt.com
https://qdrant.tech/documentation/?utm_source=chatgpt.com

Above is previous implementation plan now so improved one what actual we are making

CodeLens AI
GitHub PR Risk & Code Intelligence Platform
Target: SDE-2 / 2+ YOE
Primary goal: Build a production-grade developer platform that automatically analyzes GitHub Pull Requests and identifies high-confidence bugs, regressions, dependency risks, and missing tests.

1. Product Overview
One-line description
CodeLens is a GitHub App that understands a repository's code structure and automatically analyzes Pull Requests for potential bugs, dependency impact, architectural risks, security issues, and missing test coverage.
The developer experience should be:
Developer
    │
    ▼
Install CodeLens GitHub App
    │
    ▼
Select repositories
    │
    ▼
Developer opens PR
    │
    ▼
GitHub Webhook
    │
    ▼
CodeLens
    │
    ├── Analyze diff
    ├── Analyze dependencies
    ├── Run static analysis
    ├── Analyze tests
    ├── Calculate risk
    └── AI reasoning
    │
    ▼
GitHub PR
    │
    ├── Risk score
    ├── Inline issues
    ├── Summary
    └── Suggested tests
The GitHub PR is the primary user interface.
The web dashboard is secondary.

2. The Problem
Traditional code review requires developers to manually understand:
- What changed?
- What depends on this code?
- What other modules could break?
- Which APIs are affected?
- Are tests missing?
- Is this change risky?
- Has this area caused problems before?
AI coding assistants can understand snippets, but they often don't have a reliable model of the repository's architecture.
CodeLens solves this by combining:
Static Analysis
+
AST
+
Dependency Graph
+
Git History
+
Test Coverage
+
Semantic Search
+
ML
+
LLM
The LLM is not the source of truth.

3. Core Product Principle
Signal > Noise
CodeLens should not behave like an annoying AI reviewer.
Bad:
⚠ Rename this variable
⚠ Add a comment
⚠ Consider refactoring
⚠ This could be improved
Good:
🔴 Potential breaking change

calculateDraft() changed its signature.

3 existing callers were detected,
but only 2 were updated.

Confidence: 96%
Only high-confidence findings should become inline PR comments.

4. Product Scope
V1 — Core Product
GitHub integration
- GitHub App
- OAuth / installation flow
- Repository selection
- Webhook handling
- PR detection
- GitHub Check Run
- PR review comments
Repository intelligence
- Git repository ingestion
- File discovery
- Language detection
- AST parsing
- Symbol extraction
- Import analysis
- Function-call analysis
- Dependency graph
PR analysis
- Git diff analysis
- Changed symbols
- Impacted symbols
- Blast radius
- Complexity changes
- Test changes
- Risk scoring
AI
- PR summary
- Issue explanation
- Suggested tests
- Repository-aware reasoning
- Source references
Dashboard
- Repository list
- PR history
- Risk history
- Architecture graph
- Findings

5. V2
After V1 works:
- Incremental repository indexing
- Git history intelligence
- Code hotspots
- Historical bug correlation
- ML risk prediction
- Security integration
- Custom rules
- Team analytics
- Slack notifications

6. V3
Only after the core system is stable:
- GitLab
- Bitbucket
- CLI
- VS Code extension
- Enterprise SSO
- Self-hosted deployment
- Advanced ML
- Organization-wide architecture analytics

7. What We Will NOT Build Initially
To prevent scope explosion:
❌ Full AI coding agent
❌ Own LLM
❌ IDE replacement
❌ Mobile application
❌ Kubernetes
❌ 20 programming languages
❌ Neo4j initially
❌ Real-time collaborative editor
❌ Autonomous code modification
The objective is:
Deep engineering rather than feature quantity.

8. High-Level Architecture
                           ┌───────────────┐
                           │    GitHub     │
                           └───────┬───────┘
                                   │
                         GitHub App / Webhook
                                   │
                                   ▼
                         ┌──────────────────┐
                         │   FastAPI API    │
                         └────────┬─────────┘
                                  │
                           Event Processor
                                  │
                                  ▼
                            Redis Queue
                                  │
               ┌──────────────────┼──────────────────┐
               │                  │                  │
               ▼                  ▼                  ▼
          Diff Worker        AST Worker       Security Worker
               │                  │                  │
               ▼                  ▼                  ▼
           Git Diff          Tree-sitter         Semgrep
                                  │
                                  ▼
                          Dependency Graph
                                  │
                     ┌────────────┴─────────────┐
                     │                          │
                     ▼                          ▼
                PostgreSQL                   Qdrant
                     │                          │
                     └────────────┬─────────────┘
                                  ▼
                            Risk Engine
                                  │
                         ┌────────┴─────────┐
                         ▼                  ▼
                        ML                 LLM
                         │                  │
                         └────────┬─────────┘
                                  ▼
                           Review Generator
                                  │
                                  ▼
                               GitHub
                                  │
                         ┌────────┴─────────┐
                         ▼                  ▼
                    PR Comments         Check Run

9. Technology Stack
Frontend

[TABLE]
| Purpose | Technology |
| Framework | React |
| Language | TypeScript |
| Build | Vite |
| Styling | Tailwind CSS |
| Components | shadcn/ui |
| Client state | Zustand |
| Server state | TanStack Query |
| Graph | React Flow |
| Code editor | Monaco |
| Charts | Recharts |
[/TABLE]

10. Backend

[TABLE]
| Purpose | Technology |
| Language | Python |
| API | FastAPI |
| Validation | Pydantic |
| ORM | SQLAlchemy |
| Migration | Alembic |
| Database | PostgreSQL |
| Queue | Redis |
| Workers | Celery |
[/TABLE]

Python is particularly useful here because the same ecosystem handles:
API
+
AST
+
Git
+
ML
+
AI
+
Data Processing

11. Code Intelligence
Parser
Tree-sitter
Tree-sitter provides syntax trees for source code and supports incremental parsing, making it suitable for extracting structured code information rather than treating source as plain text. Tree-sitter documentation
V1 languages
Start with:
Python
JavaScript
TypeScript
Don't add more languages until the core analyzer is reliable.

12. Code Analysis Pipeline
Repository
    │
    ▼
File Discovery
    │
    ▼
Language Detection
    │
    ▼
Tree-sitter
    │
    ▼
AST
    │
    ▼
Symbol Extraction
    │
    ▼
Relationship Extraction
    │
    ▼
Dependency Graph

13. Symbols
Normalize code across languages.
Example:
{
  "name": "calculate_draft",
  "type": "function",
  "language": "python",
  "file": "services/draft.py",
  "start_line": 42,
  "end_line": 87
}
Support:
Function
Class
Method
Interface
Variable
Constant
API Endpoint

14. Relationships
CodeLens should understand:
IMPORTS
CALLS
EXTENDS
IMPLEMENTS
DEFINES
EXPOSES
USES
TESTS
Example:
VoyageController
       │
      CALLS
       ▼
VoyageService
       │
      CALLS
       ▼
DraftService

15. Dependency Graph
The graph is the core intelligence layer.
Example:
              API
               │
               ▼
        VoyageController
               │
               ▼
         VoyageService
          /          \
         ▼            ▼
 DraftService     CargoService
      │
      ▼
 DraftModel
CodeLens can answer:
"What is affected if I modify DraftService?"

16. Graph Storage
Use PostgreSQL initially.
Example:
relationships
────────────────────────
source_symbol_id
target_symbol_id
relationship_type
Why not Neo4j initially?
Because the graph is tightly connected to:
- repository
- commit
- file
- symbol
- PR
- risk
PostgreSQL lets us keep those relationships together.
Later, if graph workloads justify it, Neo4j can be evaluated.
That decision itself becomes a useful SDE-2 architecture discussion.

17. Database Schema
organizations
id
name
created_at
users
id
organization_id
email
created_at
repositories
id
organization_id
github_installation_id
github_repo_id
name
default_branch
created_at
repository_versions
id
repository_id
commit_sha
branch
status
created_at
files
id
repository_version_id
path
language
hash
size
symbols
id
file_id
name
type
signature
start_line
end_line
relationships
id
source_symbol_id
target_symbol_id
relationship_type
pull_requests
id
repository_id
github_pr_id
base_sha
head_sha
status
findings
id
pull_request_id
file_id
symbol_id
severity
confidence
category
message
line
analysis_jobs
id
repository_id
commit_sha
status
attempt
started_at
completed_at

18. GitHub App
This is the most important product integration.
The user:
CodeLens Website
       │
       ▼
Install GitHub App
       │
       ▼
GitHub
       │
       ▼
Choose repositories
       │
       ▼
Authorize
CodeLens stores:
GitHub installation ID
Repository ID
Organization
Permissions
Do not store unnecessary GitHub credentials.
Use GitHub's installation authentication model.

19. Required GitHub Events
Initially:
pull_request.opened
pull_request.synchronize
pull_request.reopened
pull_request.closed
installation
installation_repositories
The most important event is:
pull_request.synchronize
because it fires when new commits are pushed to an existing PR.

20. Webhook Architecture
GitHub
   │
   ▼
POST /webhooks/github
   │
   ▼
Verify Signature
   │
   ▼
Validate Event
   │
   ▼
Create Analysis Job
   │
   ▼
Redis
The webhook endpoint should return quickly.
Never perform repository analysis directly inside the webhook request.

21. Async Analysis
Instead:
Webhook
   │
   ▼
Create Job
   │
   ▼
HTTP 200
Then:
Redis
   │
   ▼
Celery
   │
   ├── Clone
   ├── Diff
   ├── Parse
   ├── Graph
   ├── Static Analysis
   ├── Risk
   └── AI

22. PR Analysis Pipeline
This is the central workflow.
PR Created
    │
    ▼
Fetch Base SHA
    │
    ▼
Fetch Head SHA
    │
    ▼
Generate Diff
    │
    ▼
Identify Changed Files
    │
    ▼
Identify Changed Symbols
    │
    ▼
Dependency Analysis
    │
    ▼
Blast Radius
    │
    ▼
Static Analysis
    │
    ▼
Test Analysis
    │
    ▼
Risk Engine
    │
    ▼
AI Reasoning
    │
    ▼
Finding Filter
    │
    ▼
GitHub Review

23. Diff Analysis
Suppose the PR contains:
- calculateDraft(vessel)
+ calculateDraft(vessel, season)
CodeLens detects:
Changed function:
calculateDraft()

Signature changed:
YES
Then searches the dependency graph for callers.

24. Impact Analysis
Example:
calculateDraft()
      │
      ├── VoyageService
      │
      ├── FinalizeVoyage
      │
      ├── DraftController
      │
      └── ReportService
CodeLens determines:
Direct callers:      4
Indirect callers:   13
APIs affected:       2
Tests affected:      6

25. Blast Radius
Display:
CHANGE IMPACT
──────────────────────

Files affected       7
Symbols affected     31
APIs affected         2
Tests affected        6

Blast Radius: HIGH
This is one of the major differentiators.

26. Risk Engine
Start deterministic.
Example:
Risk =
    25% dependency impact
  + 20% complexity
  + 15% change size
  + 15% historical churn
  + 15% test coverage
  + 10% security
Output:
0–30      LOW
31–60     MEDIUM
61–80     HIGH
81–100    CRITICAL
Weights should eventually be configurable.

27. Static Analysis
Integrate existing tools instead of reinventing them.
Python
Ruff
mypy
Semgrep
pip-audit
JavaScript / TypeScript
ESLint
TypeScript compiler
Semgrep
npm audit
CodeLens becomes an orchestration/intelligence layer over these tools.

28. Test Analysis
Determine:
Which tests changed?
Which tests cover the changed code?
Are important paths uncovered?
Example:
Changed:
calculateDraft()

Tests changed:
0

Existing related tests:
test_draft.py

Coverage:
62%

Finding:
Potentially insufficient test coverage

29. AI Architecture
AI should come after deterministic analysis.
                PR
                │
       ┌────────┼────────┐
       ▼        ▼        ▼
     Diff     Graph    Static
       │        │        │
       └────────┼────────┘
                ▼
          Evidence Layer
                │
                ▼
             RAG
                │
                ▼
              LLM
                │
                ▼
        Structured Findings
The LLM should reason over evidence.

30. Vector Database
Use Qdrant for semantic retrieval. Qdrant supports vector search with metadata/payload filtering, which is useful for limiting retrieval to a repository, commit, language, file, or symbol. Qdrant documentation
Store:
repository_id
commit_sha
file
symbol
language
embedding

31. RAG
Example:
User/PR change:
calculateDraft()
Retrieval:
Changed function
+
Related callers
+
Related tests
+
Related documentation
+
Relevant Git history
Then:
Context
   ↓
LLM
   ↓
Risk explanation

32. AI Output
The AI should return structured data.
Example:
{
  "severity": "HIGH",
  "confidence": 0.94,
  "category": "BREAKING_CHANGE",
  "file": "draft_service.py",
  "line": 84,
  "title": "Potential breaking change",
  "explanation": "The function signature changed...",
  "evidence": [
    "VoyageService calls calculateDraft()",
    "FinalizeVoyage calls calculateDraft()"
  ],
  "suggested_action": "Update affected callers"
}
Don't allow free-form LLM output to directly become a GitHub comment.
Validate it first.

33. Finding Filter
This is extremely important.
LLM findings
      │
      ▼
Confidence filter
      │
      ▼
Duplicate filter
      │
      ▼
Severity filter
      │
      ▼
Evidence validation
      │
      ▼
GitHub
Example:
Confidence < 70%
       ↓
Don't post
This keeps CodeLens useful rather than noisy.

34. GitHub PR Output
Check Run
CodeLens AI
──────────────────────────

Risk: HIGH

Score: 76/100

Files changed: 8
Symbols affected: 31
Potential issues: 2

🔴 1 High
🟡 1 Medium
Inline comment
🔴 HIGH — Potential breaking change

`calculateDraft()` changed its signature.

CodeLens found 4 callers.

3 callers were updated, but:

FinalizeVoyage()
still uses the old signature.
Confidence: 96%

35. PR Summary
CodeLens should also post a concise summary:
## CodeLens Analysis

### Risk
HIGH — 76/100

### Changes
• Draft calculation modified
• Voyage service updated
• 8 files changed

### Impact
• 31 symbols
• 2 APIs
• 6 tests

### Findings
🔴 Potential breaking change
🟡 Missing test coverage

### Recommendation
Update FinalizeVoyage() and add
season-specific regression tests.

36. ML — V2
Do not start with ML.
First collect deterministic features.
For every historical commit:
commit
files_changed
lines_added
lines_removed
complexity
dependency_count
fan_in
fan_out
test_coverage
historical_churn
bug_introduced
Then train:
XGBoost
Prediction:
probability_of_defect
Example:
ML prediction:

Defect probability = 0.78
The ML model predicts risk.
The LLM explains the risk.

37. Engineering Hotspots — V2
Combine:
Complexity
+
Change frequency
+
Dependency centrality
+
Historical defects
Example:
draft_service.py

Complexity       HIGH
Changes/month    31
Dependents       27
Defects           5

HOTSPOT: HIGH
This can become a dashboard feature.

38. Incremental Analysis
This is essential for scalability.
Bad:
PR changes 4 files
       ↓
Analyze entire repository
Good:
Base SHA
   +
Head SHA
   ↓
Git diff
   ↓
Changed files
   ↓
Changed symbols
   ↓
Affected graph
   ↓
Recalculate only impacted data
Tree-sitter's incremental parsing capabilities can help optimize changed-source processing. Tree-sitter parsing documentation

39. Idempotency
This is an important SDE-2 feature.
Use:
repository_id + head_sha
as an analysis identity.
If GitHub sends the webhook twice:
Same repository
+
Same commit
=
Same analysis
Don't process it twice.

40. Retry System
Job
 ↓
Attempt 1
 ↓ failure
Attempt 2
 ↓ failure
Attempt 3
 ↓ failure
Dead Letter
Use exponential backoff.
Record:
attempt_count
error
last_attempt
status

41. Security
The platform processes source code, so security matters.
Implement:
- GitHub App permissions
- webhook signature verification
- encrypted secrets
- tenant isolation
- repository authorization
- API authentication
- rate limiting
- file-size limits
- archive protection
- dependency scanning
Important
Never execute repository code.
CodeLens should parse and analyze code, not run arbitrary project scripts.

42. Multi-Tenant Architecture
Even as a personal project, design:
Organization
      │
      ├── Repository A
      │
      ├── Repository B
      │
      └── Repository C
Every query must be scoped by organization/repository.
This gives you a path toward SaaS.

43. Frontend Dashboard
The dashboard isn't the primary interface.
It exists for deeper investigation.
Repository page
Repository
────────────────────────────

Health Score       82
Risk Score         31
Hotspots           14
Open PRs            7

Recent PRs
────────────────────────────

#142   HIGH       76
#141   LOW        22
#140   MEDIUM     48

44. PR Details Page
PR #142
──────────────────────────

Risk: HIGH 76/100

Files changed          8
Symbols affected      31
Issues                  2

──────────────────────────

Findings

🔴 Breaking Change
🟡 Missing Test

──────────────────────────

Impact Graph

Controller
     ↓
Service
     ↓
Changed Function
     ↓
17 dependents

45. Architecture Explorer
Users can inspect:
Repository
    ↓
Modules
    ↓
Files
    ↓
Symbols
    ↓
Dependencies
React Flow renders the graph.

46. CLI — V3
Eventually:
codelens review
Output:
Analyzing changes...

✓ 12 files
✓ 38 dependencies
✓ 4 risk signals

HIGH  calculateDraft()
      3 callers not updated

MEDIUM test coverage

Risk Score: 71
The CLI should use the same backend API.

47. GitHub Actions — V2
Provide:
name: CodeLens

on:
  pull_request:

jobs:
  review:
    runs-on: ubuntu-latest

    steps:
      - uses: codelens-ai/review-action@v1
Architecture:
GitHub Actions
       │
       ▼
CodeLens API
       │
       ▼
Analysis Queue
       │
       ▼
Workers
       │
       ▼
GitHub PR
Don't duplicate your entire analyzer inside the Action.

48. API Design
Authentication
POST /api/auth/login
POST /api/auth/logout
GET  /api/auth/me
GitHub
GET  /api/github/install
GET  /api/github/callback
POST /api/webhooks/github
Repositories
GET    /api/repositories
GET    /api/repositories/{id}
DELETE /api/repositories/{id}
Analysis
POST /api/repositories/{id}/analyze
GET  /api/jobs/{id}
PR
GET  /api/repositories/{id}/pull-requests
GET  /api/pull-requests/{id}
POST /api/pull-requests/{id}/analyze
Impact
POST /api/impact-analysis
AI
POST /api/repositories/{id}/assistant

49. Backend Structure
backend/
│
├── app/
│   ├── main.py
│   │
│   ├── api/
│   │   ├── auth.py
│   │   ├── github.py
│   │   ├── repositories.py
│   │   ├── pull_requests.py
│   │   └── analysis.py
│   │
│   ├── models/
│   ├── schemas/
│   ├── services/
│   │   ├── github/
│   │   ├── analysis/
│   │   ├── risk/
│   │   └── ai/
│   │
│   ├── workers/
│   │
│   ├── repositories/
│   │
│   └── core/
│
└── tests/

50. Analyzer Structure
analyzer/
│
├── parsers/
│   ├── python/
│   ├── javascript/
│   └── typescript/
│
├── extractors/
│   ├── symbols.py
│   ├── imports.py
│   └── calls.py
│
├── graph/
│   ├── builder.py
│   ├── traversal.py
│   └── cycle_detection.py
│
├── git/
│   ├── diff.py
│   └── history.py
│
├── metrics/
│   ├── complexity.py
│   ├── coupling.py
│   └── hotspots.py
│
└── embeddings/

51. ML Structure
ml/
│
├── datasets/
├── features/
├── training/
├── evaluation/
└── models/

52. Infrastructure
infrastructure/
│
├── docker/
├── terraform/
├── nginx/
└── monitoring/

53. Complete Repository
codelens/
│
├── frontend/
│
├── backend/
│
├── analyzer/
│
├── ml/
│
├── infrastructure/
│
├── docs/
│   ├── architecture.md
│   ├── api.md
│   ├── database.md
│   ├── security.md
│   └── decisions/
│
├── docker-compose.yml
├── .github/
└── README.md

54. Development Plan
Now the modified implementation plan.
I'd target approximately 16–20 weeks part-time, but the milestones matter more than the exact calendar.

Phase 0 — Product & Architecture
Week 1
Create:
- PRD
- architecture diagram
- database ERD
- API specification
- GitHub App design
- ADRs
- repository structure
Deliverable
You should be able to explain the entire system before writing the major features.

Phase 1 — Foundation
Weeks 2–3
Build:
React
+
FastAPI
+
PostgreSQL
+
Docker
Implement:
- authentication
- organizations
- repositories
- basic dashboard
- database migrations
- API structure
- CI pipeline
Goal
Production-style skeleton.

Phase 2 — GitHub App
Weeks 4–5
Implement:
GitHub App
     ↓
Installation
     ↓
Repository selection
     ↓
Webhook
Build:
- installation flow
- webhook verification
- installation storage
- repository synchronization
- PR event processing
Goal
Create a PR and successfully receive it inside CodeLens.

Phase 3 — Git & Diff Engine
Week 6
Implement:
- clone repository
- base/head SHA
- Git diff
- changed files
- changed lines
- changed symbols
Goal
Given a PR:
CodeLens knows exactly what changed.

Phase 4 — AST / Code Intelligence
Weeks 7–8
Implement:
- Tree-sitter
- Python
- JS
- TypeScript
- symbols
- imports
- function calls
- classes
- relationships
Goal
Convert:
source code
into:
structured code model

Phase 5 — Dependency Graph
Weeks 9–10
Implement:
- graph construction
- graph storage
- DFS
- BFS
- cycle detection
- fan-in
- fan-out
- dependency traversal
Build React Flow visualization.
Goal
You can select:
calculateDraft()
and see:
all affected code

Phase 6 — PR Impact Engine
Weeks 11–12
Implement:
PR
 ↓
Changed symbols
 ↓
Dependency graph
 ↓
Blast radius
 ↓
Risk signals
Add:
- complexity
- dependency impact
- API impact
- test impact
Goal
CodeLens can identify actual engineering impact.
This is the most important milestone.

Phase 7 — Static Analysis
Week 13
Integrate:
Semgrep
ESLint
Ruff
mypy
npm audit
pip-audit
Normalize their output into:
Finding
model.

Phase 8 — AI / RAG
Weeks 14–15
Implement:
Embeddings
 ↓
Qdrant
 ↓
Hybrid retrieval
 ↓
Context builder
 ↓
LLM
Features:
- PR summary
- finding explanation
- suggested tests
- source references

Phase 9 — GitHub Review
Week 16
Implement:
Risk Engine
     ↓
Finding Filter
     ↓
GitHub Check Run
     ↓
Inline Comments
This is your MVP launch point.
The demo should now be:
Install → Open PR → CodeLens reviews → Findings appear in GitHub.

Phase 10 — Reliability
Week 17
Add:
- Celery retries
- idempotency
- job locking
- timeouts
- dead-letter handling
- rate limiting
- structured logging

Phase 11 — Observability
Week 18
Add:
OpenTelemetry
Prometheus
Grafana
Track:
analysis duration
queue latency
worker failures
LLM latency
LLM cost
files processed
finding rate

Phase 12 — ML
Weeks 19–20
Only now:
Git history
 ↓
Feature extraction
 ↓
Training dataset
 ↓
XGBoost
 ↓
Risk prediction
Compare:
Deterministic risk
vs
ML risk

55. MVP Definition
Don't wait until every feature is complete.
Your first real MVP is:
GitHub App
     ↓
PR webhook
     ↓
Diff
     ↓
Tree-sitter
     ↓
Dependency graph
     ↓
Impact analysis
     ↓
Risk score
     ↓
GitHub Check
     ↓
AI explanation
If that works reliably, you already have a very strong project.

56. Final Technology Stack
Frontend
────────────────────────
React
TypeScript
Vite
Tailwind
shadcn/ui
Zustand
TanStack Query
React Flow
Monaco
Recharts

Backend
────────────────────────
Python
FastAPI
Pydantic
SQLAlchemy
Alembic

Data
────────────────────────
PostgreSQL
Redis
Qdrant

Code Intelligence
────────────────────────
Tree-sitter
GitPython

Static Analysis
────────────────────────
Semgrep
Ruff
mypy
ESLint
npm audit
pip-audit

AI
────────────────────────
LLM API
Embeddings
RAG

ML
────────────────────────
scikit-learn
XGBoost
pandas
NumPy

Infrastructure
────────────────────────
Docker
GitHub Actions
Nginx
Terraform
AWS

Observability
────────────────────────
OpenTelemetry
Prometheus
Grafana

57. SDE-2 Engineering Requirements
This is where I'd deliberately push the project beyond a normal portfolio project.
You should be able to explain:
Scalability
How do you process 10,000 repositories?
Reliability
What happens when a worker crashes?
Idempotency
What happens if GitHub sends the webhook twice?
Performance
Why don't you analyze the entire repository on every PR?
AI cost
How do you reduce LLM token consumption?
Security
How do you safely analyze an untrusted repository?
Architecture
Why PostgreSQL instead of Neo4j?
AI reliability
How do you prevent hallucinated findings?
Distributed systems
How do you handle thousands of concurrent PRs?
Multi-tenancy
How do you ensure Organization A cannot access Organization B's repository data?
Those are exactly the kinds of questions that make the project useful for SDE-2 interview preparation.

58. The Final Product
The finished experience should look like this:
                    CODELENS
                       │
                       ▼
                Install GitHub App
                       │
                       ▼
                 Select Repository
                       │
                       ▼
                  Developer PR
                       │
                       ▼
                 ┌────────────┐
                 │   GitHub   │
                 └─────┬──────┘
                       │
                    Webhook
                       │
                       ▼
                ┌──────────────┐
                │   CodeLens   │
                └──────┬───────┘
                       │
       ┌───────────────┼────────────────┐
       ▼               ▼                ▼
      Diff            AST             Static
     Engine         Analysis          Analysis
       │               │                │
       └───────────────┼────────────────┘
                       ▼
                Dependency Graph
                       │
                       ▼
                  Impact Engine
                       │
                       ▼
                   Risk Engine
                       │
                 ┌─────┴─────┐
                 ▼           ▼
                ML          RAG
                 │           │
                 └─────┬─────┘
                       ▼
                      LLM
                       │
                       ▼
                Finding Filter
                       │
                       ▼
                 GitHub Review
                       │
          ┌────────────┼────────────┐
          ▼            ▼            ▼
       Summary      Comments     Risk Score
The key change from the previous plan
Earlier, the project was essentially:
"Build a codebase intelligence platform and then add GitHub."
I would not do that now.
The better architecture is:
"Build a GitHub PR intelligence product, and build the codebase intelligence engine underneath it."
That gives you a clear product, a realistic user workflow, and a much stronger SDE-2 engineering story.
Your north-star demo should be only this:
Install CodeLens → create a PR → CodeLens understands the diff and dependency graph → identifies a real potential issue → explains it with evidence → posts it directly on GitHub.
Everything else exists to make that workflow accurate, fast, scalable, and reliable.
