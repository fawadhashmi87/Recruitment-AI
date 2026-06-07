# AtcoGenie System Map

Last updated: 2026-05-26

## 1) Runtime Architecture

```mermaid
flowchart LR
    U[User Browser]
    SPA[SPA Assets\nserved from wwwroot]

    subgraph DOTNET[AtcoGenie.Server (.NET 9)]
        P[Program.cs API Host]
        GW[Gatekeeper Middleware\nWindows identity hydration]
        AUTH[/api/auth/token]
        QRY[/api/query SSE proxy]
        CHATAPI[/api/chats/* + /api/folders/*]
        ISYNC[IdentitySyncService]
    end

    subgraph PY[AtcoGenie.AI (FastAPI)]
        AICHAT[/api/chat + /api/chat/stream]
        AIAUTH[Bearer auth middleware\nsession -> Redis profile]
        AGENT[LangChain Agent Executor]
        TOOLS[Report Tools\nsearch_products\ncustomer_sales_report\nsales_vs_target_report\nincentive_summary_report]
        DBM[DatabaseManager\npyodbc/aioodbc/asyncpg]
        LF[Langfuse Tracer]
    end

    subgraph DATA[Data + Infra]
        R[(Redis)]
        PGIMD[(Postgres IMD\nimd_usermapping + imd_userformrights)]
        PGGENIE[(Postgres genie schema\nChatSessions/ChatMessages/Folders)]
        HCMS[(SQL Server\nHCMS + Security)]
        CRM[(SQL Server\nPharmaCRM)]
        AD[(Active Directory/LDAP)]
    end

    U --> P
    P --> SPA
    P --> GW
    P --> AUTH
    P --> QRY
    P --> CHATAPI

    AUTH --> PGIMD
    AUTH --> R
    QRY --> R
    QRY --> AICHAT

    AICHAT --> AIAUTH
    AIAUTH --> R
    AICHAT --> AGENT
    AGENT --> TOOLS
    TOOLS --> DBM
    DBM --> CRM
    AICHAT --> LF

    CHATAPI --> PGGENIE

    ISYNC --> AD
    ISYNC --> HCMS
    ISYNC --> PGIMD
```

## 2) Main Request Flows

### A) Auth + Session Bootstrap

```mermaid
sequenceDiagram
    participant B as Browser
    participant N as .NET /api/auth/token
    participant I as Postgres IMD
    participant R as Redis

    B->>N: POST /api/auth/token (Windows-authenticated request)
    N->>I: Read user form rights
    N->>R: SET atcogenie:session:{sessionId}
    N->>R: SET atcogenie:user-token:{username}
    N-->>B: access_token=sessionId
```

### B) AI Query Streaming

```mermaid
sequenceDiagram
    participant B as Browser
    participant N as .NET /api/query
    participant R as Redis
    participant P as FastAPI /api/chat/stream
    participant T as Agent Tools
    participant C as PharmaCRM SQL
    participant G as Postgres genie

    B->>N: POST /api/query (prompt + optional sessionId)
    N->>R: Resolve atcogenie:user-token:{username}
    N->>P: Forward request + Bearer session token
    P->>R: Load atcogenie:session:{sessionId}
    P->>T: Execute LangChain agent + tool calls
    T->>C: Execute authorized SPs
    C-->>T: Result sets
    T-->>P: Summarized analytics
    P-->>N: SSE stream events
    N-->>B: SSE stream passthrough
    N->>G: Persist user/bot messages (when sessionId provided)
```

### C) Chat + Folder Management

```mermaid
sequenceDiagram
    participant B as Browser
    participant N as .NET /api/chats or /api/folders
    participant G as Postgres genie schema

    B->>N: CRUD chats/folders
    N->>G: Read/write ChatSessions, ChatMessages, Folders, ChatFolderMappings
    G-->>N: Persisted state
    N-->>B: JSON response
```

## 3) Key Integration Contracts

- Redis session payload key: `atcogenie:session:{sessionId}`
- Redis reverse lookup key: `atcogenie:user-token:{username}`
- .NET -> Python AI base URL: `AiEngine:BaseUrl` (defaults to `http://localhost:8000`)
- Python secured chat endpoints: `/api/chat` and `/api/chat/stream`
- .NET streaming relay endpoint used by frontend: `/api/query`

