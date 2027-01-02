# NubrixAI Analytics Hub API — Endpoints Specification

All endpoints are mounted under `/api/latest/`. Authentication is via `Authorization: Bearer <jwt_token>` header (HS256 signed with `SECRET_KEY`).

## Table of Contents
1. [Authentication](#1-authentication)
2. [Project Management](#2-project-management)
3. [Data Loading](#3-data-loading)
4. [Table Viewer](#4-table-viewer)
5. [Metadata & Insights](#5-metadata--insights)
6. [Reporting & Charts](#6-reporting--charts)
7. [Data Blends](#7-data-blends)
8. [Dashboard](#8-dashboard)
9. [Transformations](#9-transformations)
10. [Utility Endpoints](#10-utility-endpoints)
11. [Subscriptions](#11-subscriptions)
12. [Billing Admin](#12-billing-admin)
13. [Webhooks](#13-webhooks)
14. [Credits](#14-credits)
15. [Admin Panel](#15-admin-panel)
16. [Support](#16-support)

---

## 1. Authentication

All auth routes are under `/api/latest/auth/`.

### 1.1 `GET /api/latest/auth/verify`

Verify a JWT token and return the user's credit balance snapshot.

**Auth:** Required (`verifyUser`)

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Token is valid and has not expired.",
  "credits": {
    "planTier": "pro",
    "monthlyTokenQuota": 10000000,
    "usedTokens": 480000,
    "remainingTokens": 9520000,
    "monthlyCredits": 1000.0,
    "usedCredits": 48.0,
    "remainingCredits": 952.0,
    "usagePercentage": 4.8,
    "periodStart": "2026-07-01T00:00:00Z",
    "periodEnd": "2026-08-01T00:00:00Z",
    "lastResetAt": "2026-07-01T00:00:00Z",
    "initialized": true
  }
}
```

---

### 1.2 `POST /api/latest/auth/signUp`

Register a new user.

**Auth:** Not required

**Request Body:**
```json
{
  "email": "user@example.com",
  "password": "securePassword123"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "userId": "62b43abe-f5b6-48ea-8231-35ee822bff71",
  "profileImage": "https://<storage-host>/.../default-avatar.png"
}
```

---

### 1.3 `GET /api/latest/auth/confirmMail/{userId}`

Resend the confirmation email to a user.

**Path Params:** `userId` (str)

**Response (200):**
```json
{
  "status": "SUCCESS"
}
```

---

### 1.4 `POST /api/latest/auth/login`

Authenticate with email + password.

**Request Body:**
```json
{
  "email": "user@example.com",
  "password": "securePassword123"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "token": "eyJ...",
  "userId": "62b43abe-...",
  "email": "user@example.com",
  "profileImage": "https://..."
}
```

---

### 1.5 `POST /api/latest/auth/loginWithProvider`

Authenticate or register via OAuth provider (Google, Azure AD).

**Request Body:**
```json
{
  "email": "user@example.com",
  "provider": "google",
  "sub": "google-oauth-sub-id",
  "profileImage": "https://...", // optional
  "idToken": "eyJ..."            // optional: the ID token from Google or Microsoft
}
```

With `idToken`, the account is the one named in the token. Needs `GOOGLE_CLIENT_IDS` for Google, and `MICROSOFT_CLIENT_IDS` and `MICROSOFT_TENANT_ID` for Microsoft.

| Status | When |
|---|---|
| `401` | The token is not valid for this app |
| `403` | `email` is not the token's email |
| `503` | The token cannot be checked right now (retry later) |

**Response (200):**
```json
{
  "status": "SUCCESS",
  "token": "eyJ...",
  "userId": "62b43abe-...",
  "email": "user@example.com"
}
```

---

### 1.6 `POST /api/latest/auth/onboarding`

Save the signed-in user's onboarding details. An `email` in the body is ignored.

**Auth:** Required (`verifyUser`)

**Request Body:**
```json
{
  "usage": "Business Intelligence",
  "fullName": "Jane Doe",
  "role": "Data Analyst",
  "companyName": "Acme Corp",
  "industryType": "E-commerce",
  "companySize": "50-200",
  "country": "United States",
  "goals": "Build dashboards for sales tracking",
  "source": "Google Search"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "User onboarded successfully."
}
```

---

### 1.7 `GET /api/latest/auth/initiatePasswordReset?emailId={email}`

Send a password reset email.

**Query Params:** `emailId` (str)

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Password reset initiated successfully."
}
```

---

### 1.8 `PATCH /api/latest/auth/resetPassword`

Set a new password for the account that owns the reset token.

**Auth:** Required. `Authorization: Bearer <token>`, where the token is the `access_token` in the URL fragment the emailed reset link redirects to. It is a Supabase Auth token, not a session token from `/auth/login`.

**Request Body:** `email` must be the token's account.
```json
{
  "email": "user@example.com",
  "newPassword": "newSecurePassword456"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Password updated successfully!"
}
```

**Errors:** `401` when the token is missing, invalid or expired; `403` when it belongs to a different account than `email`. Nothing is changed.

---

### 1.9 `GET /api/latest/auth/logout`

End the current session.

**Auth:** Required (`verifyToken`)

**Response (200):**
```json
{
  "status": "SUCCESS"
}
```

---

## 2. Project Management

All routes under `/api/latest/projects/`. Auth via `verifyToken` unless otherwise noted.

### 2.1 `POST /api/latest/projects/createProject`

**Auth:** Required, and `workspaceId` must be a workspace the session's user owns (`404 WORKSPACE_NOT_FOUND` otherwise; `503 WORKSPACE_ACCESS_UNAVAILABLE` when the owner lookup fails).

**Request Body:**
```json
{
  "projectName": "Q4 Sales Analysis",
  "projectDescription": "Tracking Q4 sales across regions",  // optional
  "workspaceId": "workspace-uuid",
  "domainExpert": "ecommerce"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "projectId": "effeaef7-50bf-412b-89c1-d523eba1028b",
  "message": "Project created successfully"
}
```

---

### 2.2 `POST /api/latest/projects/createWorkspace/{workspaceName}`

**Path Params:** `workspaceName` (str)

**Response (200):**
```json
{
  "status": "SUCCESS",
  "workspaceId": "workspace-uuid",
  "message": "Workspace created successfully"
}
```

---

### 2.3 `GET /api/latest/projects/listProjects/{workspaceId}`

**Response (200):**
```json
{
  "projects": [
    {
      "projectId": "effeaef7-...",
      "projectName": "Q4 Sales",
      "isBookmarked": 0,
      "isArchived": 0,
      "isTrash": 0,
      "domainExpert": "ecommerce",
      "modifiedAt": "2025-01-15T10:30:00Z"
    }
  ]
}
```

---

### 2.4 `GET /api/latest/projects/listWorkspaces`

**Response (200):**
```json
{
  "workspaces": [
    {
      "id": "workspace-uuid",
      "name": "Acme Corp",
      "current": true
    }
  ]
}
```

---

### 2.5 `PATCH /api/latest/projects/updateCurrentWorkspace/{updatedWorkspaceId}`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Current workspace updated successfully"
}
```

---

### 2.6 `PATCH /api/latest/projects/updateWorkspaceName/{workspaceId}/{newWorkspaceName}`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Workspace name updated successfully"
}
```

---

### 2.7 `DELETE /api/latest/projects/deleteWorkspace/{workspaceId}`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Workspace and all associated projects deleted successfully"
}
```

---

### 2.8 `PATCH /api/latest/projects/updateBookmark`

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "action": "add"  // or "remove"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Project bookmark status updated successfully"
}
```

---

### 2.9 `PATCH /api/latest/projects/updateArchive`

**Request Body:** Same as `updateBookmark`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Project archive status updated successfully"
}
```

---

### 2.10 `PATCH /api/latest/projects/updateTrash`

**Request Body:** Same as `updateBookmark`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Project trash status updated successfully"
}
```

---

### 2.11 `DELETE /api/latest/projects/deleteProject?projectId={projectId}`

**Query Params:** `projectId` (str)

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Project deleted successfully"
}
```

---

### 2.12 `PATCH /api/latest/projects/renameProject`

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "newProjectName": "Q1 2026 Sales"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Project renamed successfully"
}
```

---

### 2.13 `GET /api/latest/projects/listTriggers/{projectId}`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "triggers": [
    {
      "triggerId": "uuid",
      "triggerName": "Daily Report",
      "schedule": "0 9 * * *",
      "enabled": true
    }
  ]
}
```

---

### 2.14 `GET /api/latest/projects/listTriggersUnderUserId`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "triggersAssignedToUser": [ ... ]
}
```

---

### 2.15 `GET /api/latest/projects/getUserProfile`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "profile": {
    "userId": "62b43abe-...",
    "email": "user@example.com",
    "userName": "Jane Doe",
    "company": "Acme Corp",
    "position": "Data Analyst",
    "bio": "...",
    "profileImage": "https://...",
    "credits": {
      "monthlyCredits": 1000.0,
      "usedCredits": 240.0,
      "topupCredits": 50.0,
      "remainingCredits": 810.0,
      "usagePercentage": 24.0,
      "periodEnd": "2026-08-01T00:00:00+00:00",
      "initialized": true
    },
    "plan": {
      "planType": "monthly",
      "status": "ACTIVE",
      "planExpire": "2026-08-01T00:00:00+00:00",
      "nextBilling": "2026-08-01T00:00:00+00:00",
      "subscribedExperts": [],
      "domainCount": 0,
      "pendingRemovals": [],
      "subscriptionDaysLeft": 4,
      "billingMode": "recurring",
      "renewalDueAt": "2026-08-01T00:00:00+00:00"
    }
  }
}
```

> `credits` is a **trimmed, credits-only** view of the balance snapshot — just the
> fields the UI renders. Token counts, `planTier`, `periodStart`, and `lastResetAt`
> are omitted here (the full snapshot lives on `GET /credits/balance`). It is
> best-effort: on a credit-service error the field is `null` and the rest of the
> profile still returns.

---

### 2.16 `PUT /api/latest/projects/editUserProfile`

Multipart form upload.

**Form Fields:**
| Field | Type | Required |
|---|---|---|
| `userName` | str | No |
| `company` | str | No |
| `position` | str | No |
| `bio` | str | No |
| `profileImage` | file (or empty string) | No |

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Profile updated successfully",
  "profile": { ... }
}
```

---

## 3. Data Loading

All routes under `/api/latest/dataLoader/`. Auth via `verifyToken` unless noted.

CSV, Excel, MySQL, PostgreSQL and MongoDB loads check the table name first. A name already in the project returns `409`. If `metadata.json` cannot be read the load is refused with `503` and can be retried.

If two tables of one CSV, Excel or PDF upload would get the same name (for example sheet `Sales` in both `book.xls` and `book.xlsx`), the whole upload returns `409` and nothing is stored. The message names the table and both files.

A CSV, Excel or PDF load also describes the new tables. If the model fails or leaves a table out, the load still answers `200` and the table is listed with its columns, types and shape, and empty descriptions.

### 3.1 `POST /api/latest/dataLoader/loadCsvData`

Multipart form upload.

**Form Fields:**
| Field | Type | Required |
|---|---|---|
| `projectId` | str | Yes |
| `files` | file[] (.csv) | Yes |

**Response (200):**
```json
{
  "status": "SUCCESS"
}
```

---

### 3.2 `POST /api/latest/dataLoader/loadExcelData`

**Form Fields:**
| Field | Type | Required |
|---|---|---|
| `projectId` | str | Yes |
| `files` | file[] (.xls, .xlsx, .xlsm) | Yes |

**Response (200):**
```json
{
  "status": "SUCCESS"
}
```

---

### 3.3 `POST /api/latest/dataLoader/loadPdfData`

**Auth:** Required + `requireCredits("pdf_extraction_per_page")`

**Form Fields:**
| Field | Type | Required |
|---|---|---|
| `projectId` | str | Yes |
| `files` | file[] (.pdf) | Yes |

**Response (200):**
```json
{
  "status": "SUCCESS"
}
```

---

### 3.4 `POST /api/latest/dataLoader/loadMySql`

Step 1 of a database import: connects and lists the tables, so the user can choose which to import with `importDatabase` (3.8). Imports nothing, writes nothing and takes no credits; needs product access and the project's owner. Tables are listed in the order `importDatabase` uses, with the same skipped schemas and partitions. `name` is what the user sees (schema-qualified outside `public`), `storedAs` the name the table would be stored under. An older body that still sends `table` gets the list too; nothing is loaded.

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "host": "db.example.com",
  "port": 3306,
  "user": "readonly",
  "password": "password",
  "db": "sales_db"
}
```

**Response (200):**
```json
{
  "tables": [
    {"name": "orders", "storedAs": "orders"},
    {"name": "sales.orders", "storedAs": "sales_orders"}
  ]
}
```

**Errors:** `400` (missing field, blocked address or connection failure; never the driver's text), `404` (not the project's owner), `422` (no tables found, or a malformed body).

---

### 3.5 `POST /api/latest/dataLoader/loadPostgreSQL`

Step 1 for PostgreSQL: same body, answer and errors as `loadMySql` (3.4).

---

### 3.6 `POST /api/latest/dataLoader/loadMongoDB`

Step 1 for MongoDB: lists the collections, with the same answer and errors as `loadMySql` (3.4).

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "connectionString": "mongodb+srv://user:pass@cluster.mongodb.net",
  "db": "analytics"
}
```

---

### 3.7 `DELETE /api/latest/dataLoader/deleteTable`

Also clears `latest_approved_artifact` on the transformation that produced the table, once the table is gone. The transformation stays, and deleting it later leaves any new table of that name alone. Every load clears it too for the name it takes.

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "tableName": "users"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Table deleted successfully"
}
```

---

### 3.8 `POST /api/latest/dataLoader/importDatabase`

Step 2 of a database import: starts a background import of the tables the user chose from the list `loadMySql`, `loadPostgreSQL` or `loadMongoDB` (3.4–3.6) returned. `source` names the database (`mysql`, `postgresql` or `mongodb`) and `tables` holds the chosen entries exactly as the loader returned them; the tables are listed again and every entry must still match a table by both `name` and `storedAs`; if any entry does not, the whole import is refused with 400 and nothing is queued, so a table added since cannot take a chosen name. The import only loads the tables; metadata and KPIs are step 3. Needs the project's owner and a `metadata_generation` credit balance (a gate only: the import itself spends no credits). PostgreSQL system and managed-platform schemas (for example Supabase's `auth` and `storage`) and partitions of partitioned tables are skipped. Table names are stored sanitized, schema-qualified outside `public`, with `_2`, `_3`, ... when two map to the same name.

**Request Body (MySQL / PostgreSQL):**
```json
{
  "projectId": "effeaef7-...",
  "source": "postgresql",
  "host": "db.example.com",
  "port": 5432,
  "user": "readonly",
  "password": "password",
  "db": "sales_db",
  "tables": [{"name": "orders", "storedAs": "orders"}, {"name": "sales.orders", "storedAs": "sales_orders"}]
}
```

**Request Body (MongoDB):**
```json
{
  "projectId": "effeaef7-...",
  "source": "mongodb",
  "connectionString": "mongodb+srv://user:pass@cluster.mongodb.net",
  "db": "analytics",
  "tables": [{"name": "events", "storedAs": "events"}]
}
```

**Response (202):**
```json
{
  "jobId": "4f1c...",
  "tables": ["orders", "sales_orders"]
}
```

**Errors:** `400` (missing field, blocked address or connection failure, never the driver's text; "Choose at least one table." for an empty `tables`; "Some selected tables were not found. Connect again to refresh the list." when an entry no longer matches), `402` (credits), `404` (not the project's owner), `409` (an import is already running for this project), `422` (no tables found), `503` (the import could not be enqueued).

---

### 3.9 `GET /api/latest/dataLoader/importStatus/{projectId}`

Progress record of the project's latest import, kept 7 days. `state` is `running`, `done` or `failed` (a job whose worker stopped is reported `failed`); table `status` is `pending`, `loading`, `loaded`, `skipped` or `failed` with a fixed `reason`. The record never holds connection details. The import only loads tables: once `state` is `done`, the client runs metadata and KPIs through `generateMetadata` and `generateKpis`, as for the other connectors.

**Response (200):**
```json
{
  "jobId": "4f1c...",
  "state": "running",
  "tables": [
    {"name": "orders", "storedAs": "orders", "status": "loaded", "rows": 1200, "reason": null},
    {"name": "sales.orders", "storedAs": "sales_orders", "status": "pending", "rows": null, "reason": null}
  ]
}
```

**Errors:** `404` (no import found, or not the project's owner)

---

### 3.10 Photo-to-Data: `/api/latest/loaders/scanBatch/...`

The mobile app photographs a handwritten register (up to 150 pages per batch), the scans worker reads the pages with Gemini vision into a draft table, the user reviews it on the phone and confirms it into a project table. Every route but the status poll needs an active subscription: no plan answers `403 SUBSCRIPTION_INACTIVE`, a trial `403 FEATURE_BLOCKED`. The status poll takes the cached plan check, which admits a trial. Every route checks the caller owns the project; the status poll checks the batch is the caller's, which only the project's owner can create. Errors are flat: `{"status", "message", "errorCode"}`; malformed input is `400 BAD_REQUEST`, never a validation `422`. Plan and ownership lookups that are down answer `503` with `ENTITLEMENT_UNAVAILABLE` or `PROJECT_ACCESS_UNAVAILABLE`; any other outage answers `503` with no `errorCode`. An unknown batch, a batch in someone else's project and a batch removed after 30 days all answer `404 NOT_FOUND`. Batch states: `open` → `queued` → `processing` → `ready` | `failed`, then `confirmed`.

| Route | Does | Success | Errors |
|---|---|---|---|
| `POST /loaders/scanBatch/{projectId}` | Open a new, empty batch (always a new one) | `200 {"batchId"}` | `404 NOT_FOUND` |
| `POST /loaders/scanBatch/{batchId}/page` | Multipart `file` (a whole JPEG, at most 3 MB; one cut short is refused) and `index` (0–149). Sending an index again replaces its page | `200 {"pageId", "index"}` | `400 BAD_REQUEST` (index, missing/unreadable/oversized photo) · `409 UPLOADS_CLOSED` (batch already being read or confirmed) · `404` |
| `POST /loaders/scanBatch/{batchId}/process` | Close uploads and queue the reading task on the `scans` queue. Calling it again on a queued batch sends the task again (only one delivery reads it), so a retry after a failed send still gets the batch read | `202 {"state"}` | `400 BAD_REQUEST` (no pages, or over `[SCANTABLE] dailyPageLimit` pages started by the user in 24 h, discarded batches included) · `409 ALREADY_CONFIRMED` · `404` |
| `GET /loaders/scanBatch/{batchId}/status` | Pure read for polling | `200 {"batchId", "state", "pagesProcessed", "pageCount", "etaSeconds"?, "reason"?, "reviewState"?}` (`reason` when `failed`, `reviewState` only when `ready`: see the automatic review below) | `404` |
| `GET /loaders/scanBatch/{batchId}/result` | The whole draft, no pagination | `200 {"batchId", "columns", "rows", "provenance": [{"rowIndex", "pageIndex"}], "lowConfidenceCells": [{"rowIndex", "colIndex"}], "review"?}` (`review`: see below) | `409 STILL_PROCESSING` · `422 DEGENERATE_RESULT` (failed, or nothing usable) · `409 ALREADY_CONFIRMED` · `404` |
| `GET /loaders/scanBatch/open/{projectId}` | The caller's unconfirmed batches, newest first | `200 {"batches": [{"batchId", "state", "pageCount", "updatedAt"}]}` | `404 NOT_FOUND` |
| `DELETE /loaders/scanBatch/{batchId}` | Delete an unconfirmed batch and its photos; a missing or confirmed batch also answers success | `200 {"removed": true}` | `503` (storage down: the batch is kept, retry) |
| `POST /loaders/scanBatch/{batchId}/confirm` | JSON `{"tableName", "columns", "rows"}` (strings), at most 2 MB and 5,000 rows | `201 {"tableName"}` (the name as stored, cleaned like other loads) | `400 BAD_REQUEST` · `409 TABLE_NAME_EXISTS` · `409 ALREADY_CONFIRMED` · `409 STILL_PROCESSING` · `422 DEGENERATE_RESULT` · `404` |

Rows are cell text exactly as read. Column names are the headings as read, made fit to confirm: a blank heading becomes `Column 7`, a repeated one `Amount 2`. A page the model could not read, read with more than half its cells in doubt, or found no rows on (after the page that gave the heading), appears as one row whose first cell says so (`Page N could not be read...`), with every cell in `lowConfidenceCells`; confirm drops it if it was left unedited. A page whose columns hold other kinds of values than the heading page's (names under Date, numbers under Item: a page of another register) has every cell in `lowConfidenceCells`. A page whose photo is out of focus or smeared by a moving hand (`[SCANTABLE] blurWeakest`, `blurRatio`) has every cell in `lowConfidenceCells`: heavy blur makes digits look alike without the model doubting them. A number written with dots for thousands (`1.000`, `12.400/-`, `Rs. 1.25.000`) is always in `lowConfidenceCells`, since stored it would be 1 or 12.4. The reading prompt leaves out total rows and rows crossed out end to end, and copies only the kept value of a crossed-out entry, marked doubtful. Confirm treats `""`, `—`, `–` and `-` as empty, copies the value above into a ditto mark (`"`, `""`, `''`, `,,`, `〃`, `″`, `do`, `do.`, `-do-`), stores a column as numbers when every value is a number (thousands commas, `₹`, `Rs`, a trailing `/-` and `½ ¼ ¾` allowed; whole numbers as integers; a value written with leading zeros such as `007` keeps the column text), stores a column as dates read day first when every value is a d/m/y date (`03/11/2026` is 3 November; one value that is not, such as `12/31/26`, keeps the column text), keeps every other column as text exactly as written (`10:30`, `12/03` without a year), writes the table through the same path as the other loads, generates its metadata, and queues KPI generation (`preserveCharted`, skipped without `insight_generation` credits) on the scans worker.

While the Redis key `scan:review` is `on`, a ready batch's readable pages are compared with their photos once more, in a worker of its own (queue `scan-reviews`). The draft never changes and `ready` and confirm never wait for it. `status` then has `reviewState`: `running`, `done` or `incomplete` (at least one page could not be checked, at the latest 5 minutes after `ready`). `result` has `review`: `{"state", "findings": [{"rowIndex", "colIndex", "problem", "reason"}], "pagesNotChecked": [{"pageIndex", "why"}]}`. `colIndex` is `null` for a whole row. `problem` is `misread`, `missing_value`, `wrong_column`, `does_not_add_up`, `impossible_value`, `spelling`, `repeated_row` or `missing_row`. `reason` is one short sentence; a row it names is written `{row:N}`, N being the `rowIndex`. It never says what the AI read on the photo: such a finding only asks to check the cell or the row against the photo. `missing_row` means that the photo seems to have one or more rows that the table lacks. Its `rowIndex` is the row above the gap, or the page's first row when the gap is above it; `reason` says "below" or "above". `why` is `failed`, or `blurred` or `other_register` for pages that are not checked because every cell is in `lowConfidenceCells` already. Both fields are missing when the switch is off, when no page has a review, and for a moment when Redis or the database does not answer.

A watchdog on the default worker runs every 2 minutes: a batch whose reader recorded no progress for 3 minutes is queued again (failed with a reason after three tries), a queued batch still waiting is sent again, and a confirm that stopped for 15 minutes is marked confirmed if its table was saved, else its draft is offered again.

---

## 4. Table Viewer

### 4.1 `GET /api/latest/projects/viewTable/{projectId}/{tableName}`

Read a parquet table and return paginated rows. Only the parquet footer and the row groups holding the page are fetched, and rows are decoded only up to the end of the page, so a large table costs one row group per page, not the whole file.

**Auth:** Required (`verifyToken`)

**Path Params:**
| Param | Type | Required |
|---|---|---|
| `projectId` | str | Yes |
| `tableName` | str | Yes (without `.parquet` extension) |

**Query Params:**
| Param | Type | Default | Constraints |
|---|---|---|---|
| `page` | int | 1 | ≥ 1 |
| `pageSize` | int | 100 | 1–500 |

**Response (200):**
```json
{
  "status": "SUCCESS",
  "rows": [
    { "column1": "value1", "column2": 123 },
    { "column1": "value2", "column2": 456 }
  ],
  "pagination": {
    "page": 1,
    "pageSize": 100,
    "totalRows": 100000,
    "totalPages": 1000
  }
}
```

**Errors:** 401 (no auth), 403 (wrong owner), 404 (table not found), 500 (read failure)

---

## 5. Metadata & Insights

All routes under `/api/latest/projects/`.

### 5.1 `POST /api/latest/projects/generateMetadata/{projectId}`

Generate or refresh metadata for all tables in a project.

**Auth:** Required + `requireCredits("metadata_generation")`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "metadata": {
    "users": {
      "description": "User demographics",
      "shape": [100000, 12],
      "columns": [...],
      "isActive": true
    },
    "orders": { "...isActive": true }
  }
}
```

---

### 5.2 `POST /api/latest/projects/generateKpis/{projectId}`

Generate insights/KPIs from project metadata.

**Auth:** Required + `requireCredits("insight_generation")`

**Query Params:** `preserveCharted` (bool, default `false`)

**Response (200):**
```json
{
  "status": "SUCCESS",
  "insights": [
    { "id": 1, "query": "Total revenue by month", "isCharted": false },
    { "id": 2, "query": "Top 10 customers by spend", "isCharted": false }
  ]
}
```

---

### 5.3 `GET /api/latest/projects/getInsights/{projectId}`

Retrieve saved insights for a project.

**Response (200):**
```json
{
  "insights": [
    { "id": 1, "query": "...", "isCharted": true }
  ]
}
```

---

### 5.4 `GET /api/latest/projects/getMetadata/{projectId}`

Retrieve all table metadata (active + inactive) for a project.

**Response (200):**
```json
{
  "tables": [
    {
      "tableName": "users",
      "tableDesc": "User demographics",
      "shape": [100000, 12],
      "columns": [...],
      "isActive": true
    }
  ]
}
```

---

### 5.5 `PUT /api/latest/projects/editMetadata`

Edit table or column description.

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "tableName": "users",
  "tableDescription": "Updated description",  // optional
  "columnName": "email",                       // optional
  "columnDescription": "User email address"    // optional
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "metadata": { ... }
}
```

---

### 5.6 `PATCH /api/latest/projects/toggleTableActive/{projectId}/{tableName}`

Toggle the `isActive` flag for a table. Inactive tables are hidden from all LLM-facing services.

**Auth:** Required (`verifyToken`)

**Response (200):**
```json
{
  "status": "SUCCESS",
  "tableName": "old_data",
  "isActive": false
}
```

**Errors:**
- `404` — Table not found in metadata

---

### 5.7 `POST /api/latest/projects/generateReport/{projectId}`

Generate a profiling report (ydata-profiling) for all tables in a project.

**Auth:** Required + `requireTrialOrAbove` (`403 FEATURE_BLOCKED` when the account has no access)

**Response (200):**
```json
{
  "status": "SUCCESS",
  "reportHtmlContent": "<html>...</html>"
}
```

---

### 5.8 `GET /api/latest/projects/getReport/{projectId}/{tableName}`

Get the HTML profiling report for a specific table.

**Response (200):** `text/html` — full HTML report.

---

## 6. Reporting & Charts

All routes under `/api/latest/reportingTool/`.

### 6.1 `POST /api/latest/reportingTool/generateChart`

Generate a single chart via the LLM workflow.

**Auth:** Required + `requireCredits("reporting_query")`

**Request Body:**
```json
{
  "inputQuery": "Show total revenue by month for 2025",
  "projectId": "effeaef7-..."
}
```

**Response (200):**
```json
{
  "projectId": "effeaef7-...",
  "inputQuery": "Show total revenue by month for 2025",
  "generatedCode": "{\"nubrixChart\":1,...}",
  "finalOutput": {
    "chartType": "bar",
    "title": "Total revenue by month",
    "xLabels": "Month",
    "yLabels": "Revenue",
    "data": {
      "labels": ["Jan", "Feb", "Mar"],
      "datasets": [{ "label": "Revenue", "data": [10000, 12000, 15000] }]
    }
  }
}
```

When no chart could be made, `finalOutput` is `{ "response": "..." }` or `{ "error": "..." }`, and `generatedCode` may be missing.

---

### 6.2 `POST /api/latest/reportingTool/generatePanelChart`

Generate a panel chart (multiple charts in one view) without LLM.

**Auth:** Required + `requireTrialOrAbove` (`403 FEATURE_BLOCKED` when the account has no access)

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "chartType": "bar",
  "xAxis": "month",
  "yAxis": "revenue",
  "dataSource": "users",
  "aggregationMetric": "sum",
  "index": ["month"],
  "columns": ["revenue"],
  "values": ["revenue"],
  "isFilterApplied": false,
  "filters": [],
  "mapType": null,
  "selectedColumns": null,
  "zipCodeColumn": null
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "chartData": { ... }
}
```

---

### 6.3 `POST /api/latest/reportingTool/generateAndExportChartsInParallel`

Generate and export multiple charts in parallel.

**Auth:** Required + `requireCredits("reporting_query")`

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "inputQueries": [
    "Show revenue by month",
    "Show top customers by spend"
  ]
}
```

**Response (200):**
```json
{
  "message": "Charts generated successfully",
  "pageData": [ ... ]
}
```

---

### 6.4 `POST /api/latest/reportingTool/saveQuery`

Save a favourite query.

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "query": "SELECT * FROM users WHERE age > 30"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Query saved successfully.",
  "queryId": "query-uuid"
}
```

---

### 6.5 `GET /api/latest/reportingTool/getQueries/{projectId}`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "queries": {
    "query-uuid": "SELECT * FROM users..."
  }
}
```

---

### 6.6 `DELETE /api/latest/reportingTool/deleteQuery`

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "queryId": "query-uuid"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Query deleted successfully."
}
```

---

## 7. Data Blends

All routes under `/api/latest/blends/`.

### 7.1 `POST /api/latest/blends/createDataBlend`

**Auth:** Required + `requireTrialOrAbove` (`403 FEATURE_BLOCKED` when the account has no access)

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "blendOn": ["user_id"],
  "blendName": "users_orders",
  "tables": ["users", "orders"],
  "joinTypes": ["inner"]
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Blend created successfully."
}
```

---

### 7.2 `GET /api/latest/blends/getDataSources?projectId={projectId}`

**Response (200):**
```json
{
  "blends": [
    { "blendName": "users_orders", "tables": ["users", "orders"], "joinTypes": ["inner"] }
  ],
  "rawTables": ["users", "orders", "products"],
  "blendedTables": ["users_orders"]
}
```

> Only **active** tables are included in `rawTables`.
>
> A project with no tables yet answers `200` with all three lists empty.

---

### 7.3 `POST /api/latest/blends/getFieldsFromSources`

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "tableName": "users"
}
```

**Response (200):**
```json
{
  "numerical": ["age", "family_size"],
  "categorical": ["gender", "occupation"],
  "datetime": ["created_at"]
}
```

> Returns `403` if the table is inactive, and `404` if the project has no table or blend of that name or a table of the blend was deleted.

---

## 8. Dashboard

All routes under `/api/latest/dashboard/`.

### 8.1 `POST /api/latest/dashboard/createPage`

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "pageName": "Sales Overview"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "pageId": "page-uuid"
}
```

---

### 8.2 `GET /api/latest/dashboard/getAllPages?projectId={projectId}`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "pages": [
    { "pageId": "uuid", "pageName": "Sales Overview", "widgets": [...] }
  ]
}
```

---

### 8.3 `POST /api/latest/dashboard/exportToDashboard`

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "page": "page-uuid",
  "chartType": "bar",
  "title": "Revenue 2025",
  "label": "Revenue",
  "xLabels": ["Q1", "Q2"],
  "yLabels": ["10000", "12000"],
  "data": { "Revenue": [10000, 12000] },
  "map": null,
  "layout": { "x": 0, "y": 0, "w": 6, "h": 4 },
  "generatedCode": "import polars as pl..."
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "widgetId": "widget-uuid"
}
```

---

### 8.4 `POST /api/latest/dashboard/getData`

**Auth:** Required. Non-empty `filters` or `refresh: true` also needs `requireTrialOrAbove` (`403 FEATURE_BLOCKED` when the account has no access); a plain read does not.

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "page": "page-uuid",
  "filters": [],
  "refresh": false
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "pageData": {
    "pageId": "uuid",
    "pageName": "Sales Overview",
    "widgets": [...]
  }
}
```

---

### 8.5 `PUT /api/latest/dashboard/editWidgetPosition`

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "pageId": "page-uuid",
  "pageName": "Sales Overview",
  "widgets": [
    { "widgetId": "uuid", "x": 0, "y": 0, "w": 6, "h": 4 }
  ]
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "pageData": { ... }
}
```

---

### 8.6 `DELETE /api/latest/dashboard/deleteDashboardElement`

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "deletionObject": "widget",
  "id": "widget-uuid"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "element deleted successfully."
}
```

---

### 8.7 `GET /api/latest/dashboard/getAllColumns/{projectId}`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "details": [
    { "tableName": "users", "columns": [...] }
  ]
}
```

---

### 8.8 `GET /api/latest/dashboard/dashboardRefresh/{projectId}`

Answers success and re-reads nothing: the client then reloads the widgets through `getData`. (It used to re-read the database connections an old loader saved in `connections.json`; nothing has written that file since January 2026, ISS-058.) A project the account does not own answers `404 PROJECT_NOT_FOUND`.

**Auth:** Required + `requireTrialOrAbove` (`403 FEATURE_BLOCKED` when the account has no access)

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Data refreshed successfully."
}
```

---

### 8.9 `POST /api/latest/dashboard/copyWidget`

Copy a saved widget onto another dashboard page of the same project. The copy is the stored widget exactly (chart, data, generated code) with a new id, placed at `x: 0` below the target page's lowest widget, keeping its width and height.

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "sourcePage": "page-uuid",
  "widgetId": "widget-uuid",
  "targetPage": "other-page-uuid"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "widgetId": "new-widget-uuid"
}
```

**Errors:** `400` when `targetPage` is the widget's own page; `404` when either page or the widget does not exist, including a project with no dashboard yet.

---

## 9. Transformations

All routes under `/api/latest/transformations/`.

### 9.1 `POST /api/latest/transformations?projectId={projectId}`

Create a new transformation workspace.

**Auth:** Required + `requireActiveSubscription`

**Request Body:**
```json
{
  "transformation_name": "Cleaned Users",
  "description": "Remove nulls and standardize names"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "transformationId": "trans-uuid"
}
```

---

### 9.2 `GET /api/latest/transformations?projectId={projectId}`

List all transformations for a project. The artifact's stored `table_file`, the server's record of the table's file, is not returned.

**Response (200):**
```json
{
  "data": [
    {
      "transformationId": "uuid",
      "transformationName": "Cleaned Users",
      "description": "...",
      "latestApprovedArtifact": { "mermaid_code": "...", "message_id": "...", "table_name": "cleaned_users" },
      "createdAt": "2025-01-15T...",
      "updatedAt": "2025-01-15T..."
    }
  ]
}
```

---

### 9.3 `GET /api/latest/transformations/{transformationId}/messages?projectId={projectId}`

Get chat history for a transformation.

**Response (200):**
```json
{
  "messages": [
    {
      "messageId": "msg-uuid",
      "transformationId": "trans-uuid",
      "role": "user",
      "content": "Clean the users table",
      "artifact": null,
      "createdAt": "2025-01-15T..."
    },
    {
      "messageId": "msg-uuid-2",
      "transformationId": "trans-uuid",
      "role": "assistant",
      "content": "Here's a transformation...",
      "artifact": {
        "type": "mermaid",
        "code": "graph LR\n  A[users] --> B[cleaned_users]",
        "isApproved": false
      },
      "createdAt": "2025-01-15T..."
    }
  ]
}
```

---

### 9.4 `POST /api/latest/transformations/{transformationId}/messages?projectId={projectId}`

Send a user message and stream the assistant response via SSE.

**Auth:** Required + `requireCredits("transformation_message")`

**Request Body:**
```json
{
  "content": "Also remove duplicate emails"
}
```

**Response:** `text/event-stream` — SSE events with assistant response chunks.

---

### 9.5 `POST /api/latest/transformations/{transformationId}/messages/{messageId}?projectId={projectId}`

Approve a Mermaid artifact and return a 100-row preview of the transformed table. Returns `409` if the table name belongs to another transformation or to a table this transformation did not write, and `503` if that cannot be checked. Apply checks the name again.

**Auth:** Required + `requireActiveSubscription`

**Response (200):**
```json
{
  "data": [
    { "user_id": 1, "name": "Alice", "email": "alice@example.com" }
  ]
}
```

---

### 9.6 `POST /api/latest/transformations/{transformationId}/messages/{messageId}/apply?projectId={projectId}`

Persist the approved transformation as a project table. Uploads parquet to Supabase storage and updates metadata. The name is checked straight before the table is written: `409` if a table this transformation did not write has it, or a load takes it during the apply; `503` if that cannot be checked. A first apply of a name never replaces a stored file, so an upload that lands during the apply is kept and the apply answers `409`. The one exception is a re-apply over this transformation's own table while that table has no metadata key: a load that lands in the moment before the write can be overwritten, and the apply then answers `409`.

**Auth:** Required + `requireActiveSubscription`

**Response (200):**
```json
{
  "status": "200",
  "message": "Transformation applied successfully. Table 'cleaned_users' is now available."
}
```

---

### 9.7 `POST /api/latest/transformations/{transformationId}/rollback?projectId={projectId}`

Rollback workspace state and messages to a specific message ID. Rolling back to an approved checkpoint rewrites its table under the same checks as apply (`409`, `503`). Rolling back to the start removes the table this transformation wrote; if a storage or cache step fails it answers `503`, keeps the messages, and can be retried. The table is kept when a load has taken its name, or when the file has changed since this transformation recorded it; only its caches are cleared then.

**Auth:** Required + `requireActiveSubscription`

**Request Body:**
```json
{
  "messageId": "msg-uuid"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Rolled back successfully."
}
```

---

### 9.8 `PATCH /api/latest/transformations/{transformationId}/rename?projectId={projectId}`

**Request Body:**
```json
{
  "newTransformationName": "Cleaned Users v2"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Transformation renamed successfully."
}
```

---

### 9.9 `DELETE /api/latest/transformations/{transformationId}?projectId={projectId}`

Delete a transformation workspace and, if it was applied, its parquet file. A transformation that was never applied, was rolled back to the start, or lost its table through `deleteTable` owns no file, so a table of the same name stays. Answers 503 and keeps the transformation if a storage, cache or database step fails; the delete can be retried. A table loaded under that name between the attempts is not removed. The table is also kept when a load has taken its name, or when the file has changed since this transformation recorded it; only its caches are cleared then. A transformation applied before files were recorded has its table removed as before.

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Transformation deleted successfully."
}
```

---

## 10. Utility Endpoints

All routes under `/api/latest/utils/`.

### 10.1 `POST /api/latest/utils/getSpeechTranscript`

Transcribe a base64-encoded audio file.

**Auth:** Required + `requireCredits("speech_to_text")`

**Request Body:**
```json
{
  "b64String": "data:audio/wav;base64,UklGRi..."
}
```

**Response (200):**
```json
{
  "transcriptionText": "Hello, this is a test recording."
}
```

---

### 10.2 `POST /api/latest/utils/getInsightsFromImage`

Extract structured insights from a dashboard page's **data** — widget data,
provenance, per-widget statistical signals, and schema — not a screenshot. The
endpoint keeps its historical name for backward compatibility.

**Auth:** Required + `requireCredits("image_to_insights")`

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "pageId": "page-uuid",  // optional: dashboard page to analyse
  "refresh": false,       // optional: false uses cache, true regenerates
  "mode": "data",         // optional: "data" (default) or "hybrid"
  "b64String": null       // optional: only used when mode is "hybrid"
}
```

`mode: "data"` (default, recommended) sends only the structured dashboard data.
`mode: "hybrid"` additionally attaches a base64 screenshot in `b64String` as
supplementary layout context; the data payload stays authoritative. Send
`refresh: false` on a normal dashboard open (serves the cached insight when the
page's data is unchanged) and `refresh: true` to force regeneration.

**Response (200):**
```json
{
  "insights": {
    "diagnostic_insights": [
      {
        "finding": "Conversion rate dropped by 12% in the last 7 days.",
        "evidence": "Conversion rate: 3.2% -> 2.8% — period change -12.4% (W2 signals).",
        "widget_ref": "W2",
        "business_impact": "Direct revenue loss of approximately $5,000 per day.",
        "confidence": 0.95
      }
    ],
    "prescriptive_actions": [
      {
        "recommended_action": "Audit the checkout page for layout changes or errors.",
        "expected_impact": "Stabilization of conversion rates to baseline (3.2%).",
        "owner": "UX Design Team",
        "priority": "high"
      }
    ],
    "missing_data": ["Attribution data for paid traffic is missing."]
  },
  "source": "cache",
  "cacheHit": true,
  "insightId": "7eb09ae7-a801-40f0-b9f9-fbd97c52dc16",
  "generatedAt": "2026-06-09T00:00:00+00:00"
}
```

---

### 10.3 `GET /api/latest/utils/getDashboardInsights/{projectId}`

**Response (200):**
```json
{
  "insights": [
    {
      "insightId": "insight-uuid",
      "projectId": "effeaef7-...",
      "status": "new",
      "content": { "diagnostic_insights": [...] },
      "createdAt": "2025-01-15T..."
    }
  ]
}
```

An empty list means the project has no stored insights. If the stored file cannot be read the route returns 500, never an empty list.

---

### 10.4 `PATCH /api/latest/utils/updateDashboardInsightStatus`

**Request Body:**
```json
{
  "projectId": "effeaef7-...",
  "insightId": "insight-uuid",
  "status": "accepted"  // or "rejected", "implemented"
}
```

**Response (200):**
```json
{
  "insight": { ... }
}
```

---

### 10.5 `GET /api/latest/utils/sendForecasts`

Trigger a forecasts Celery task.

**Auth:** Required + `requireTrialOrAbove` (`403 FEATURE_BLOCKED` when the account has no access). The account must also own a project whose `triggers` value contains `forecast`, ignoring case (`403 TRIGGER_NOT_ASSIGNED` otherwise).

**Response (200):**
```json
{
  "taskId": "celery-task-uuid",
  "triggerName": "forecast",
  "taskStatus": "PENDING"
}
```

The task reads `emptykegsdata` and replaces `forecasts` in an external PostgreSQL database, so the login needs both
rights. Its connection comes from `FORECAST_DB_USER`, `FORECAST_DB_PASSWORD`, `FORECAST_DB_HOST`, `FORECAST_DB_PORT`
and `FORECAST_DB_NAME`, all required. If any is missing or the port is not a number, this route still returns 200 and
the task then fails with an error naming the variable, before it connects.

---

### 10.6 `WS /api/latest/utils/ws/getTaskStatus?token={jwt}&taskId={taskId}`

WebSocket for watching a Celery task. Sends `RUNNING` once, checks the task every 5 seconds, then sends one last message and closes. A watch ends after 30 minutes, or as soon as the client leaves. The session is re-checked on each poll: a refused session closes with 1008, while a failed check keeps watching and holds any result until a check succeeds.

Only the user who started the task can read it. Any other `taskId`, including a scheduled job's, closes with 1008 before a message is sent. Treat the ID as opaque: it comes from `sendForecasts` and is not a plain UUID.

**Connection:**
```
ws://api.example.com/api/latest/utils/ws/getTaskStatus?token=eyJ...&taskId=celery-uuid
```

**Messages received:**
```json
{ "status": "RUNNING" }
{ "taskId": "uuid", "status": "SUCCESS", "taskResponseCode": { ... } }
{ "taskId": "uuid", "status": "FAILURE", "taskResponseCode": 500 }
{ "taskId": "uuid", "status": "FAILURE", "taskResponseCode": null }
{ "taskId": "uuid", "status": "UNKNOWN", "taskResponseCode": null }
{ "status": "ERROR", "errorDetail": "Task status is unavailable." }
```

- `FAILURE`: the task failed or was revoked (`taskResponseCode` is null), or it finished with a code of 400 or above.
- `UNKNOWN`: the watch limit was reached. The task may still be running, so open a new socket to keep watching.
- `ERROR`: polling itself failed. The task's outcome is unknown.

---

## 11. Subscriptions

All routes under `/api/latest/subscriptions/`. Auth via `verifyToken`.

### Checkout outcomes (every Pay route)

Applies to `createSubscription`, `purchase-draft/checkout`, `addDomains`, `createRenewalPaymentSession`,
`createAnnualRenewalPaymentSession` and `POST /api/latest/credits/topup/order`. The server decides whether
Pay opens a new checkout, reuses the open one, or replaces it. One open checkout exists per purchase:
the next Pro term (initial purchase and renewal share it), the expert addition for the current term, or the
credit top-up. A changed selection, an expired checkout or a revised renewal invoice replaces an unpaid
checkout automatically. Nothing needs to be cancelled first.

**Earlier payment still confirming (200).** Returned when a payment on an earlier checkout of the same
purchase may still capture. No new order is created. The client waits and polls status.
```json
{
  "state": "confirming_earlier_payment",
  "attemptId": "uuid-of-the-earlier-checkout",
  "earlierPayment": { "selectionLabel": "Pro monthly with Banking", "amount": 11800, "currency": "INR" }
}
```
`purchase-draft/checkout` returns this object as `checkout`; the other routes return it as `data`.

**Payment service busy (503).** The payment provider could not be read, or the checkout changed during
the check. Nothing was closed or opened. Retry the same request. Match on `errorCode`; the copy is the same
on every route. `purchase-draft/checkout` returns:
```json
{ "message": "Payment service is busy. Please try again in a moment.", "errorCode": "PAYMENT_SERVICE_BUSY" }
```
The other routes return the standard error body, which also carries `status`:
```json
{ "status": 503, "message": "Payment service is busy. Please try again in a moment.",
  "errorCode": "PAYMENT_SERVICE_BUSY" }
```

**Payment status (`GET /api/latest/subscriptions/payment-status`, 200, `Cache-Control: private, no-store`).**
The signed-in owner's payment status for every purpose; the client polls it while a payment confirms.
Reading it may ask the provider about the shown checkout's order and finalize money that already captured.
```json
{
  "checkout": { "state": "confirming_earlier_payment", "attemptId": "uuid", "amount": 11800, "currency": "INR",
                "selectionLabel": "Pro monthly with Banking" },
  "refunds": [ { "attemptId": "uuid", "amount": 11800, "currency": "INR", "reason": "duplicate",
                 "state": "on_its_way", "startedAt": "2026-10-21T09:30:00+00:00" } ],
  "paymentAttention": null
}
```
- `checkout` is the newest checkout an earlier payment holds, else the newest checkout, or `null`. `state` is
  `ready`, `confirming_earlier_payment` (an authorized payment inside its capture window) or `completed`
  (granted). `attemptId` binds API calls only; it is never displayed.
- `refunds` lists the owner's automatic full refunds, newest first. Each `attemptId` names the checkout the
  money is returned for; it binds API calls only (a poller finds the refund for its own checkout) and is never
  displayed. `reason` is `duplicate`,
  `paid_after_close`, `not_deliverable` or `account_closed`; `state` is `on_its_way`, `returned`, or
  `delayed` (more than 10 working days, Monday to Friday, without being processed).
- `paymentAttention` is `{"reference": "NBX-7K2Q"}` only when a person must resolve a payment or refund;
  it is the only place a support reference appears. No invoice, order, payment or refund identity is returned.
- The provider is read at most once per 5 seconds per checkout; a failed provider read still returns the
  committed status.
- `503 PURCHASE_STATUS_UNAVAILABLE` when status cannot be read; retry later.

**Release note: refund emails.** `payment_refund_started` and `payment_refund_completed` are rendered by the
backend (`api/services/notifications/emailTemplates.py`) and sent to Brevo by `BrevoEmailSender`. They need
`BREVO_API_KEY`, `BREVO_SENDER_EMAIL`, `BREVO_SENDER_NAME` and `DASHBOARD_BASE_URL` to be configured on the
backend.

Removed from the contract: `POST /purchase-checkouts/{attemptId}/status` (use `payment-status`),
`POST /purchase-checkouts/{attemptId}/cancel`, `POST /cancelPendingAddition`,
`LIVE_INITIAL_CHECKOUT_CONFLICT`, `LIVE_RENEWAL_CHECKOUT_CONFLICT` and `EXPERT_SELECTION_CONFLICT`.
Adding an expert that is already subscribed, or going past 4 experts, returns `422 INVALID_EXPERT_SELECTION`.

---

### 11.1 `GET /api/latest/subscriptions/activateFreeTrial`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Free trial activated successfully.",
  "data": { "trialEndsAt": "2025-01-30T..." }
}
```

---

### 11.2 `POST /api/latest/subscriptions/createSubscription`

**Request Body:**
```json
{
  "domains": ["example.com", "example.org"],
  "contact": "user@example.com",
  "billingMode": "monthly_recurring"  // or "annual"
}
```

**Response (200):**
```json
{
  "orderId": "razorpay-order-id",
  "amount": 5000,
  "currency": "INR",
  "key": "razorpay_key_id"
}
```

---

### 11.3 `POST /api/latest/subscriptions/verifySubscription`

**Request Body:**
```json
{
  "razorpayOrderId": "order-id",
  "razorpayPaymentId": "payment-id",
  "razorpaySignature": "signature-hash"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Subscription verified successfully."
}
```

---

### 11.4 `POST /api/latest/subscriptions/addDomains`

**Request Body:**
```json
{
  "domains": ["newdomain.com"]
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Domain upgrade order created.",
  "data": { "orderId": "...", "amount": 1000 }
}
```

---

### 11.5 `POST /api/latest/subscriptions/verifyDomainUpgrade`

**Request Body:**
```json
{
  "domains": ["newdomain.com"],
  "razorpayOrderId": "...",
  "razorpayPaymentId": "...",
  "razorpaySignature": "..."
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Domain upgrade verified and activated."
}
```

---

### 11.6 `POST /api/latest/subscriptions/removeDomain`

**Request Body:**
```json
{
  "domains": ["example.org"]
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "1 domain(s) scheduled for removal at cycle end.",
  "data": { "currentDomains": [...], "pendingRemovals": [...] }
}
```

---

### 11.7 `POST /api/latest/subscriptions/cancelSubscription`

**Request Body:**
```json
{
  "reason": "Too expensive"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Subscription will be cancelled at the end of the current billing cycle."
}
```

---

### 11.8 `POST /api/latest/subscriptions/refund`

**Request Body:**
```json
{
  "paymentId": "razorpay-payment-id",
  "amount": 5000  // optional, in paise. Omit for full refund.
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Refund initiated successfully.",
  "data": { "refundId": "..." }
}
```

---

### 11.9 `GET /api/latest/subscriptions/invoices`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "invoices": [
    {
      "invoiceId": "inv-uuid",
      "amount": 5000,
      "currency": "INR",
      "status": "paid",
      "createdAt": "2025-01-01T..."
    }
  ]
}
```

---

### 11.10 `POST /api/latest/subscriptions/createAnnualRenewalPaymentSession`

**Request Body:**
```json
{
  "invoiceId": "inv-uuid"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Annual renewal payment session created.",
  "data": { "orderId": "...", "amount": 60000 }
}
```

---

### 11.11 `POST /api/latest/subscriptions/verifyAnnualRenewalPayment`

**Request Body:**
```json
{
  "invoiceId": "inv-uuid",
  "razorpayOrderId": "...",
  "razorpayPaymentId": "...",
  "razorpaySignature": "..."
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "message": "Annual renewal payment verified and finalized.",
  "data": { "finalized": true }
}
```

---

## 12. Billing Admin

All routes under `/api/latest/billingAdmin/`. Auth via `verifyBillingAdmin` (requires `BILLING_ADMIN_USER_IDS` env var).

### 12.1 `GET /api/latest/billingAdmin/reconciliation/report`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "data": {
    "staleAttempts": [...],
    "mismatches": [...],
    "webhookAnomalies": [...]
  }
}
```

---

### 12.2 `GET /api/latest/billingAdmin/metrics`

**Response (200):**
```json
{
  "status": "SUCCESS",
  "data": {
    "metrics": { "mrr": 50000, "activeSubscriptions": 120, ... },
    "alerts": [{ "level": "warning", "message": "..." }]
  }
}
```

---

### 12.3 `POST /api/latest/billingAdmin/reconciliation/webhooks/replay`

**Request Body:**
```json
{
  "eventId": "webhook-event-id"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "data": { "replayed": true, "result": "..." }
}
```

---

### 12.4 `POST /api/latest/billingAdmin/reconciliation/mark-investigated`

**Request Body:**
```json
{
  "entityType": "subscription",
  "entityId": "sub-uuid",
  "note": "Customer confirmed payment via email"
}
```

**Response (200):**
```json
{
  "status": "SUCCESS",
  "data": { "entityId": "sub-uuid", "investigatedAt": "2025-01-15T..." }
}
```

---

### 12.5 `POST /api/latest/billingAdmin/credits/force-reset?resetUsage={true|false}`

Recompute `monthly_token_quota` for all users from `credits.json` and flush Redis credit hashes.

**Query Params:** `resetUsage` (bool, default `false`) — when `true`, also zero `used_tokens` and restore `remaining_tokens` to the full quota for every user, giving everyone a fresh monthly bucket immediately. The billing period is left untouched.

**Response (200):**
```json
{
  "status": "SUCCESS",
  "data": {
    "updatedCount": 150,
    "redisDeletedCount": 148,
    "mode": "quotaSync"
  }
}
```

---

## 13. Webhooks

### 13.1 `POST /api/latest/webhooks/razorpay`

Razorpay webhook receiver. Verifies `X-Razorpay-Signature` HMAC SHA-256, then dispatches the event for processing.

**Auth:** None (signature-verified)

**Headers:**
| Header | Required | Description |
|---|---|---|
| `X-Razorpay-Signature` | Yes | HMAC SHA-256 of the body using webhook secret |
| `X-Razorpay-Event-Id` | No | Event ID for idempotency |

**Request Body:** Raw Razorpay event JSON

**Response (200):**
```json
{
  "status": "ok"
}
```

**Errors:**
- `400` — Invalid signature or malformed JSON
- `503` — Retryable error (Razorpay will retry)

---

## 14. Credits

All routes under `/api/latest/credits/`. Auth via `verifyUser`.

### 14.1 `GET /api/latest/credits/balance`

Get the current balance snapshot. Balances are tracked in raw LLM tokens; credit
fields are derived at 10,000 tokens per credit and returned as floats (2 dp).

**Response (200):**
```json
{
  "status": "SUCCESS",
  "data": {
    "planTier": "pro",
    "monthlyTokenQuota": 10000000,
    "usedTokens": 480000,
    "remainingTokens": 9520000,
    "monthlyCredits": 1000.0,
    "usedCredits": 48.0,
    "remainingCredits": 952.0,
    "usagePercentage": 4.8,
    "periodStart": "2026-07-01T00:00:00Z",
    "periodEnd": "2026-08-01T00:00:00Z",
    "lastResetAt": "2026-07-01T00:00:00Z",
    "initialized": true
  }
}
```

`initialized` is `false` with all counters at zero when the user has no
`credit_balances` row yet.

---

### 14.2 `GET /api/latest/credits/usage`

Get token usage summary with optional Langfuse breakdown by operation and model.

**Response (200):**
```json
{
  "status": "SUCCESS",
  "data": {
    "totalUsedTokens": 480000,
    "monthlyTokenQuota": 10000000,
    "remainingTokens": 9520000,
    "totalUsedCredits": 48.0,
    "monthlyCredits": 1000.0,
    "remainingCredits": 952.0,
    "usagePercentage": 4.8,
    "periodStart": "2026-07-01T00:00:00Z",
    "periodEnd": "2026-08-01T00:00:00Z",
    "planTier": "pro",
    "langfuseAvailable": true,
    "breakdown": {
      "byOperation": [
        { "tag": "reporting_query", "totalTokens": 260000, "callCount": 12 }
      ],
      "byModel": [
        { "model": "gemini-2.0-flash", "totalTokens": 180000, "callCount": 20 }
      ]
    }
  }
}
```

`breakdown` arrays are empty and `langfuseAvailable` is `false` when Langfuse is
unconfigured or its metrics endpoint returns an unexpected shape.

---

## 15. Admin Panel

All routes under `/api/latest/admin/` use the isolated administrator bearer
token issued by `POST /api/latest/admin/auth/login`.

### 15.1 `PATCH /api/latest/admin/users/{userId}/access`

Ban a product user or restore their access. Banning is effective immediately:
the authoritative flag is written to `Users`, all Nubrix product sessions are
revoked, and Supabase Auth is synchronized as a defense-in-depth control.

**Request:**
```json
{
  "banned": true,
  "reason": "Optional internal reason"
}
```

`reason` is optional, accepts `null` or an empty string, and is limited to
1,000 characters. It is retained for administrators and audit history but is
never returned to the banned user.

To restore access:
```json
{
  "banned": false
}
```

Restoring access does not restore any prior session. Residual sessions are
revoked before the ban flag is cleared, and the user must log in again to
receive a fresh token. If residual session cleanup fails, the user remains
banned and the endpoint returns `500`.

**Response (200):**
```json
{
  "userId": "2f5a3428-82a5-41d9-ae80-5388842953bc",
  "isBanned": true,
  "bannedAt": "2026-08-23T15:39:03+00:00",
  "bannedBy": "f1998e72-e414-4694-8873-211b2136f25f",
  "banReason": null,
  "sessionsRevoked": 2,
  "supabaseAuthSynced": true,
  "warnings": []
}
```

If Nubrix session cleanup or Supabase Auth synchronization fails, the database
ban remains authoritative. The response contains a safe warning and the audit
outcome is recorded as `side_effect_failed`.

**Errors:**
- `401` — Missing, invalid, expired, or revoked administrator session
- `404` — Product user not found
- `422` — Invalid payload or reason longer than 1,000 characters
- `500` — The authoritative state could not be written, or sessions could not
  be safely revoked before restoring access

When a banned user attempts login or uses a previously issued token, the
product API returns `403` with `errorCode: "ACCOUNT_ACCESS_REVOKED"` and tells
the user to contact NubrixAI Support.

Access changes target exactly one user per request. There is no batch
ban/restore endpoint, and clients must not emulate one with automatic request
loops.

### 15.2 `POST /api/latest/admin/users/{userId}/erasure`

Start the automatic, durable user-erasure workflow. The endpoint first applies
the authoritative access ban, freezes billing, persists all workflow steps,
and queues Celery.

**Headers:**

- `Authorization: Bearer <admin-token>`
- `Idempotency-Key: <UUID>`

**Request:**

```json
{
  "confirmation": "ERASE",
  "reason": "Optional internal reason"
}
```

`confirmation` must be the literal `ERASE`. `reason` is optional, blank values
normalize to `null`, and the maximum length is 1,000 characters.

**Response (202):**

```json
{
  "requestId": "8cfdb150-417d-47ab-acd1-fef39d2bc14e",
  "status": "PENDING",
  "userId": "2f5a3428-82a5-41d9-ae80-5388842953bc",
  "createdAt": "2026-08-24T10:00:00+00:00"
}
```

Reusing the same idempotency key for the same user returns the same request.
Reusing it for another user returns `409`. A user may have only one active
erasure request. The workflow automatically cleans owned database data,
support tickets and their files, Supabase Storage and Auth, Redis/cache state,
and local billing credentials;
retained billing/audit records are anonymized.

The returned `requestId` is for audit and log correlation. There is no erasure
status, batch-erasure, or manual-retry API. Celery and the recovery sweep retry
the durable workflow automatically. Sanitized `user.erasure.complete` and
`user.erasure.failed` outcomes are available through the existing
`GET /api/latest/admin/audit?targetType=user_erasure_request` endpoint.

**Errors:** `401`, `404`, `409`, `422`, or `500`.

### 15.3 `POST /api/latest/admin/free-trial/extensions`

Add 1–30 days to one free-trial subscription and refresh that user's included
free credits in the same operation.

**Headers:**

- `Authorization: Bearer <admin-token>`
- `Idempotency-Key: <UUID>`

**Request:**

```json
{
  "userId": "free-user",
  "days": 5,
  "reason": "Optional internal reason"
}
```

`userId` is required, trimmed, must not be blank, and is limited to 128
characters. `days` must be a JSON integer from 1 through 30. `reason` is
optional, blank normalizes to `null`, and the maximum length is 1,000
characters.

Only subscriptions with `billing_mode=none`, `plan_type=free`, and status
`trial` or `expired` are eligible. Active trials stack from their existing
expiry; expired and stale trials restart from the current UTC time. An
ineligible request returns a single `FAILED` result without modifying the
subscription.

**Response (200):**

```json
{
  "extensionId": "f53b33cd-219e-4c70-b5c2-43d956591fa5",
  "userId": "free-user",
  "outcome": "EXTENDED",
  "daysAdded": 5,
  "previousExpiry": "2026-08-25T10:00:00+00:00",
  "newExpiry": "2026-08-30T10:00:00+00:00",
  "creditsRefreshed": true,
  "creditSyncStatus": "SYNCED",
  "accessStillBanned": false,
  "errorCode": null
}
```

A successful extension fully refreshes the user's free allowance, resets used
monthly tokens to zero, and restarts the credit period while preserving purchased
top-up tokens. A temporary Redis failure leaves the durable extension successful
with `creditSyncStatus: PENDING`; Celery retries automatically. A banned user
stays banned. Generation fencing marks an older queued cache write `SUPERSEDED`,
and erasure can mark an unsafe pending write `CANCELLED`.

`outcome` is `EXTENDED` or `FAILED`. Failure codes are `USER_NOT_FOUND`,
`SUBSCRIPTION_NOT_FOUND`, `USER_ERASURE_PENDING`,
`PAID_SUBSCRIPTION_NOT_ELIGIBLE`, `FREE_TRIAL_NOT_ELIGIBLE`, and
`EXTENSION_FAILED`. The same idempotency key and canonical payload replay safely;
a different payload with the same key returns `409`.

**Errors:** `401`, `409`, `422`, or `500` when the extension operation cannot be
persisted.

### 15.4 `POST /api/latest/admin/free-trial/reductions`

Remove 1–30 days from one active free trial without changing its plan, status,
start date, entitlements, or credits. This endpoint cannot end a trial
immediately.

**Headers:**

- `Authorization: Bearer <admin-token>`
- `Idempotency-Key: <UUID>`

**Request:**

```json
{
  "userId": "free-user",
  "days": 3,
  "reason": "Abuse remediation",
  "confirmation": "REDUCE"
}
```

`userId` is required, trimmed, must not be blank, and is limited to 128
characters. `days` must be a strict JSON integer from 1 through 30. `reason`
is required, trimmed, must not be blank, and is limited to 1,000 characters.
`confirmation` must be the exact, case-sensitive string `REDUCE`.

Only subscriptions with `billing_mode=none`, `plan_type=free`, status `trial`,
and a future `current_period_end` qualify. The service subtracts exact 24-hour
periods from the existing expiry. If the resulting expiry would be at or before
the current UTC time, it returns a durable `FAILED` result and leaves the
subscription unchanged. Expired trials cannot be reduced or reactivated.

**Response (200):**

```json
{
  "reductionId": "9e3d768e-9f92-45f4-b816-2a9937ec97f8",
  "userId": "free-user",
  "outcome": "REDUCED",
  "daysRemoved": 3,
  "previousExpiry": "2026-09-20T10:00:00+00:00",
  "newExpiry": "2026-09-17T10:00:00+00:00",
  "accessStillBanned": false,
  "errorCode": null
}
```

A successful operation updates `current_period_end`, `renewal_due_at`, the
lifecycle snapshot, and the subscription version in one transaction. It does
not refresh or reduce credits, alter the trial start, or remove an access ban.
The per-user advisory lock is shared with trial extensions, so concurrent
extension, reduction, and erasure operations serialize safely.

`outcome` is `REDUCED` or `FAILED`. Failure codes are `USER_NOT_FOUND`,
`SUBSCRIPTION_NOT_FOUND`, `USER_ERASURE_PENDING`,
`PAID_SUBSCRIPTION_NOT_ELIGIBLE`, `FREE_TRIAL_NOT_ACTIVE`,
`INVALID_TRIAL_EXPIRY`, `REDUCTION_WOULD_EXPIRE_TRIAL`, and
`REDUCTION_FAILED`. The same idempotency key and canonical payload replay
safely; a different payload with the same key returns `409`.

Before a ledger row is admitted, a missing user returns `404 User not found`
and an erasure-fenced user returns `409 User erasure is in progress`. These
pre-admission rejections deliberately create neither a reduction ledger nor a
targeted reduction audit event, preventing a request from recreating an
identity-bearing record after erasure. The same conditions discovered after
admission remain durable `FAILED` outcomes.

**Errors:** `401`; `404 User not found`; `409 Idempotency key is already in
use`; `409 User erasure is in progress`; `422`; or `500` when the reduction
operation cannot be persisted.

### 15.5 `GET /api/latest/admin/overview/user-signups`

Return new-user signup counts bucketed over a trailing time period, shaped for a
line chart. Values are computed fresh on every request, so the frontend can poll
it (React Query `refetchInterval`) for a live view.

**Headers:**

- `Authorization: Bearer <admin-token>`

**Query parameters:**

- `period` — one of `7d`, `14d`, `30d`, `90d`, `6m`, `1y`. Defaults to `30d`.

Bucket granularity is derived from the period, so the client only sends a
period:

| `period` | `granularity` | Buckets | Label format |
| --- | --- | --- | --- |
| `7d`, `14d`, `30d` | `day` | 7, 14, 30 | `YYYY-MM-DD` |
| `90d` | `week` | 13 | `YYYY-MM-DD` (week start) |
| `6m` | `week` | 26 | `YYYY-MM-DD` (week start) |
| `1y` | `month` | 12 | `YYYY-MM` |

Weekly periods are rounded to whole weeks (13 and 26 seven-day buckets) so every
bucket spans the same number of days. Daily buckets are UTC calendar days ending
with the current day; monthly buckets are UTC calendar months ending with the
current month.

**Response:**

```json
{
  "period": "30d",
  "granularity": "day",
  "timezone": "UTC",
  "rangeStart": "2026-07-28T00:00:00+00:00",
  "rangeEnd": "2026-08-27T00:00:00+00:00",
  "lastUpdatedAt": "2026-08-26T14:30:00+00:00",
  "totalSignups": 128,
  "chart": {
    "labels": ["2026-07-28", "2026-07-29"],
    "datasets": [{ "label": "New users", "data": [1, 3] }]
  }
}
```

`chart` matches the Chart.js-shaped wire contract the frontend already consumes
(`ChartData` in `src/types/chartTypes.ts`), so it can be passed straight to the
line chart component with no reshaping. Buckets with no signups are zero-filled
so the line has no gaps. `rangeEnd` is exclusive. `lastUpdatedAt` is the instant
the response was computed, for a freshness indicator between polls.

**Errors:** `401`, `422` for an unsupported `period`, or a safe `500` read
failure.

### 15.6 `GET /api/latest/admin/overview/token-usage`

Return provider-reported LLM token usage from Langfuse, bucketed for the same
line-chart filters as the signup overview. Values are queried fresh on every
request so the frontend can use the same polling interval as the signup chart.
This metric does not represent non-LLM estimated charges.

**Headers:**

- `Authorization: Bearer <admin-token>`

**Query parameters:**

- `period` — one of `7d`, `14d`, `30d`, `90d`, `6m`, `1y`. Defaults to `30d`.

Period granularity, bucket counts, UTC boundaries, and label formats match
`GET /api/latest/admin/overview/user-signups`.

**Response:**

```json
{
  "period": "30d",
  "granularity": "day",
  "timezone": "UTC",
  "rangeStart": "2026-07-28T00:00:00+00:00",
  "rangeEnd": "2026-08-27T00:00:00+00:00",
  "lastUpdatedAt": "2026-08-26T14:30:00+00:00",
  "totalTokens": 750,
  "chart": {
    "labels": ["2026-07-28", "2026-07-29"],
    "datasets": [{ "label": "LLM tokens", "data": [250, 500] }]
  }
}
```

Days without usage are zero-filled. Langfuse is queried at daily granularity
and the API rolls those values into the signup chart's weekly or monthly
buckets when required.

**Errors:** `401`, `422` for an unsupported `period`, `503` when Langfuse is not
configured, or a safe `500` when the Langfuse Metrics API request fails.

---

## 16. Support

### 16.1 `POST /api/latest/support/tickets`

Save the contact form as a support ticket.

**Auth:** Required (`verifyUser`). No active plan is needed.

**Multipart form:**

| Part | Content |
|---|---|
| `ticket` | The form as JSON, see below |
| `screenshots` | Up to 3 images, repeated under the same name. PNG, JPG or WebP by their first bytes, 5 MB each |

**`ticket` JSON:**

| Field | Needed | Notes |
|---|---|---|
| `submissionId` | Always | A UUID made once when the form opens. Sending it again returns the same ticket |
| `kind` | Always | `help` or `feature_request` |
| `name` | Always | At most 80 characters |
| `description` | Always | 20 to 2,000 characters |
| `topic`, `issue` | Help | One of the lists in `api/services/support/catalog.py`. `issue` can be left out when `topic` is `Something else` |
| `blocking` | Help | `true` when the problem stops the user's work |
| `projectId` | Optional | Used for the first four topics only. Must be the user's own project |
| `importSource`, `importSourceOther` | `Importing data` | `CSV`, `Excel`, `PDF`, `PostgreSQL`, `MySQL`, `MongoDB` or `Other`. `Other` needs `importSourceOther` (at most 100 characters) |
| `chartQuestion` | Optional | `Charts and AI answers` only, at most 500 characters |
| `paymentDate`, `paymentId` | Optional | `Billing and refunds` only. `YYYY-MM-DD`, and at most 60 characters |
| `area`, `request` | Feature request | `area` is from the same file. `request` is at most 150 characters |
| `page`, `appVersion` | Optional | Added by the client. Only the path of `page` is kept |

Card numbers and passwords are replaced with `[removed]` before the text is saved. The ticket's email address is the account's own.

**Response (200):**
```json
{"status": "SUCCESS", "data": {"email": "user@example.com"}}
```

**Errors:** `{"status", "message", "errorCode"}`. `message` can be shown to the user.

| Status | `errorCode` | When |
|---|---|---|
| `404` | `PROJECT_NOT_FOUND` | The project is not the user's |
| `422` | `INVALID_FORM` | An answer or a screenshot is missing or wrong |
| `429` | `RATE_LIMITED` | Over 5 forms in an hour or 20 in a day |
| `503` | `SUPPORT_UNAVAILABLE` | The form could not be saved. Sending it again with the same `submissionId` is safe |

### 16.2 Private routes for the support service

They need the header `X-Support-Key` with the value of the optional setting `SUPPORT_SERVICE_KEY`, and answer over the private network only. Without the setting, with a wrong key or through the public address, they answer the `404` of a route that does not exist.

| Route | Does | Success | Errors |
|---|---|---|---|
| `POST /internal/support/customer` | JSON `{"userId"}` or `{"email"}` (any letter case) | `200 {"found": true, "userId", "name", "plan", "status", "credits"}` or `{"found": false}`. `plan`, `status` and `credits` are `null` when they could not be read | `422` · `503` |
| `POST /internal/support/files` | Multipart `email` and `file` (10 MB): PNG, JPG, WebP, PDF, text, CSV or XLSX without macros, by content | `200 {"path", "type", "size"}` | `422 FILE_REFUSED` · `422 BAD_REQUEST` · `503` |
| `GET /internal/support/files?path=...` | One file of the `SupportFiles` bucket | `200` the file | `404 FILE_NOT_FOUND` · `503` |

---

## Common Error Responses

All endpoints (except webhook) return errors in a flat shape:
```json
{
  "status": "FAILURE",
  "message": "Human-readable error message"
}
```

| HTTP Code | Meaning |
|---|---|
| `400` | Bad request / validation error |
| `401` | Missing or invalid token |
| `403` | Authenticated but not authorised (e.g., not project owner) |
| `404` | Resource not found |
| `409` | Conflict (e.g., duplicate table name) |
| `422` | Unprocessable entity (semantic validation) |
| `500` | Internal server error |
| `503` | Service unavailable (retry later) |

---

## Authentication

All endpoints (except `/auth/signUp`, `/auth/login`, `/auth/loginWithProvider`, `/auth/confirmMail/{userId}`, `/auth/initiatePasswordReset`, `/auth/resetPassword` (takes the reset link's token), `/webhooks/razorpay`) require a valid JWT in the `Authorization: Bearer <token>` header.

JWT requirements:
- Algorithm: HS256
- Secret: `SECRET_KEY` env var
- Required claims: `email`, `userId`
- Optional claims: `exp`, `sub_status`, `plan_type`

---

## Credit-Gated Endpoints

The following endpoints consume credits and return `402 Payment Required` when the user has insufficient balance:

| Endpoint | Operation Key |
|---|---|
| `POST /projects/generateMetadata/{projectId}` | `metadata_generation` |
| `POST /projects/generateKpis/{projectId}` | `insight_generation` |
| `POST /reportingTool/generateChart` | `reporting_query` |
| `POST /reportingTool/generateAndExportChartsInParallel` | `reporting_query` |
| `POST /transformations/.../messages` | `transformation_message` |
| `POST /utils/getSpeechTranscript` | `speech_to_text` |
| `POST /utils/getInsightsFromImage` | `image_to_insights` |
| `POST /dataLoader/loadPdfData` | `pdf_extraction_per_page` |

---

## Rate Limiting & Concurrency

- Per-tenant API concurrency cap: 50 concurrent heavy requests per project (soft limit, Redis ZSET semaphore).
- Sandbox code execution: subprocess isolation with `close_fds=True` (no fork, no inherited sockets).
- Transformation execution: subprocess + temp-file IPC, Polars head-only preview.
