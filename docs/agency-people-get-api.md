# Agency and people GET API

Machine API at `/api/v1` for reading agencies and people, and for creating either one when it is missing. This note is the record of that change. It is not a replacement for the rest of the docs.

## What changed

Clients that already have an external API key can read every stored agency and every generated person. A person response merges the generated profile, the HiBob core profile for that email, and the linked agency. Lookup by email or display name is available when the caller does not have a user id. The core-profile list can be limited to one email domain.

OAuth token blocks on generated people are still replaced with `{"present": true}` before the response is sent. Everything else on the stored record is returned, including enrichment blobs, work profiles, network associations, knowledge-base chunks, LLM summaries, and HiBob `raw` on core profiles.

`POST /api/v1/people` and `POST /api/v1/agencies` find an existing record or create one, then run the same profile jobs the app uses after a person is added. `GET /api/me` (browser session) and the older `GET /api/v1/users` routes are unchanged.

## Authentication

Same as the rest of `/api/v1`:

- Header `X-API-Key: <key>`, or
- Header `Authorization: Bearer <key>`

Keys come from `EXTERNAL_API_KEYS` (comma-separated). A missing or unknown key returns `401`. An unknown id returns `404`.

## People

Each person object is one merged document:

- Every field from the generated profile (`UserProfile`: enrichment, work profile, network, summaries). OAuth blocks are redacted. `user_id` is null when the person exists only as a HiBob core profile.
- `core_profile`: the full HiBob core profile for that email, or `null`.
- `agency`: the full agency profile linked by `agency_id` or email domain, or `null`.

The list covers generated profiles (signed-in members and provisional profiles). Lookup also returns a core-profile-only person when that email or name is in HiBob and has no generated profile yet.

| Method | Path | Query | Body |
|--------|------|-------|------|
| GET | `/api/v1/people` | `q`, `agency_id` | `{ "people": [ merged… ], "count": N }` |
| GET | `/api/v1/people/{user_id}` | | `{ "person": merged }` |
| GET | `/api/v1/people/lookup` | `email` and/or `name` | `{ "people": [ merged… ], "count": N }` |
| POST | `/api/v1/people` | JSON `{ "email", "display_name"? }` | `{ "created": bool, "job": {…}, "person": merged }` |

`q` on the list is a case-insensitive substring of email, display name, email domain, or user id. `agency_id` keeps only people whose `agency_id` equals that value (an email domain such as `acme.com`).

Lookup is for when the caller does not have a `user_id`:

- `email` is an exact, case-insensitive address. It matches a generated profile, a core profile, or both, and returns one merged person.
- `name` is a case-insensitive substring of `display_name`. Several people can match; the response lists every match.
- Pass both to require the email and the name together.
- No `email` and no `name` returns `400`. Zero matches returns `404` with `Person not found`.

`POST /api/v1/people` finds the person by email or creates a provisional profile, then runs the full profile job in the request: source refresh (HiBob, HubSpot, knowledge base, LinkedIn, and Google, Slack, and calendar when already connected), work profile, role brief, and the linked agency’s knowledge base and brief. `display_name` is optional. The response is the merged person. The call waits for those steps, so it can take a couple of minutes. A second call with the same email reuses the profile and runs the job again.

`GET /api/v1/users` and `GET /api/v1/users/{user_id}` still return the generated profile only, under `users` / `user`. Prefer `/people` for the merged document.

## Agencies

An **agency** is `AgencyProfile`, keyed by email domain.

| Method | Path | Query | Body |
|--------|------|-------|------|
| GET | `/api/v1/agencies` | `q` | `{ "agencies": [ … ], "count": N }` |
| GET | `/api/v1/agencies/{agency_id}` | `include_members` (default `true`) | `{ "agency": { … }, "members": [ … ], "member_count_resolved": N }` |
| POST | `/api/v1/agencies` | JSON `{ "domain", "display_name"? }` | `{ "created": bool, "job": {…}, "agency": { … } }` |

`q` matches agency id, domain, or display name.

With `include_members=true`, `members` is the merged person document for each id in `member_user_ids` that still exists. Ids with no stored person are omitted, so `member_count_resolved` can be lower than `agency.member_count`. Pass `include_members=false` to return only the agency record.

`POST /api/v1/agencies` finds the agency by email domain or creates it, then refreshes membership rollups, retrieves the agency knowledge base, and writes the agency brief. Send `{ "domain": "acme.com" }`. An email address is accepted and only its domain is used. `display_name` is optional. This call does not create people. A second call reuses the agency and rebuilds the brief. Invalid domains return `400`.

## Metadata

People and agencies each store a `metadata` object for information this app does not collect itself. The same object is included on the person and agency read responses. Writes do not refresh profiles or call HubSpot, HiBob, or the knowledge base.

| Method | Path | Body |
|--------|------|------|
| GET | `/api/v1/people/{user_ref}/metadata` | `{ "user_id", "email", "metadata" }` |
| PUT | `/api/v1/people/{user_ref}/metadata` | JSON object. Response is the stored object. |
| GET | `/api/v1/agencies/{agency_id}/metadata` | `{ "agency_id", "metadata" }` |
| PUT | `/api/v1/agencies/{agency_id}/metadata` | JSON object. Response is the stored object. |

`user_ref` is a user id or an email address (URL-encode `@` as `%40`). `agency_id` is the email domain.

PUT merges top-level keys into the stored object. Send `null` for a key to remove it. Add `?replace=true` to replace the whole object and drop every key that is absent from the body. The body must be a JSON object, and the stored object must stay under 200KB. A missing person or agency returns `404`. The record must already exist; use the create endpoints first.

## Core profiles (HiBob directory)

These are source records, not generated people. The list route already existed; `agency_id` and the single-record route are new.

| Method | Path | Query | Body |
|--------|------|-------|------|
| GET | `/api/v1/core-profiles` | `q`, `agency_id` | `{ "core_profiles": [ … ] }` |
| GET | `/api/v1/core-profiles/{core_id}` | | `{ "person": merged }` |

`agency_id` filters on the core profile email domain. The single-record route returns the same merged person document, including this core profile and the agency for that email domain.

## Examples

```bash
curl -H "X-API-Key: $EXTERNAL_API_KEY" \
  http://127.0.0.1:8080/api/v1/agencies

curl -H "X-API-Key: $EXTERNAL_API_KEY" \
  "http://127.0.0.1:8080/api/v1/people?agency_id=acme.com"

curl -H "X-API-Key: $EXTERNAL_API_KEY" \
  http://127.0.0.1:8080/api/v1/agencies/acme.com

curl -H "X-API-Key: $EXTERNAL_API_KEY" \
  "http://127.0.0.1:8080/api/v1/agencies/acme.com?include_members=false"

curl -H "Authorization: Bearer $EXTERNAL_API_KEY" \
  http://127.0.0.1:8080/api/v1/people/USER_ID

curl -H "X-API-Key: $EXTERNAL_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"email":"ada@acme.com","display_name":"Ada Lovelace"}' \
  http://127.0.0.1:8080/api/v1/people

curl -H "X-API-Key: $EXTERNAL_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"domain":"acme.com","display_name":"Acme"}' \
  http://127.0.0.1:8080/api/v1/agencies

curl -H "X-API-Key: $EXTERNAL_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"client_code":"ACME-1","notes":"VIP"}' \
  "http://127.0.0.1:8080/api/v1/people/ada%40acme.com/metadata"

curl -H "X-API-Key: $EXTERNAL_API_KEY" \
  "http://127.0.0.1:8080/api/v1/agencies/acme.com/metadata"

curl -H "X-API-Key: $EXTERNAL_API_KEY" \
  "http://127.0.0.1:8080/api/v1/people/lookup?email=ada@acme.com"

curl -H "X-API-Key: $EXTERNAL_API_KEY" \
  "http://127.0.0.1:8080/api/v1/people/lookup?name=Ada"

curl -H "X-API-Key: $EXTERNAL_API_KEY" \
  http://127.0.0.1:8080/api/v1/core-profiles/CORE_ID
```

Interactive schemas are on `/docs` under the `external-api` tag.

## Decisions

- Reused `/api/v1` and `EXTERNAL_API_KEYS` instead of a second auth scheme.
- Merged generated profile, HiBob core profile, and agency into one person object. Nothing is dropped except OAuth token values.
- Left `GET /api/v1/users` as the generated profile only. `/people` is the merged read API.
- Did not add paging. List and name lookup return every match.
- `GET /api/v1/people/lookup` searches stored people by exact email or display-name substring and returns 404 when nobody matches. It does not call HiBob or the web.
- Lookup of one core profile uses the `core_id` primary key (`LocalJsonStore.get_core_profile`, `DynamoDBStore.get_core_profile`).
