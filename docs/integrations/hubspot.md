# HubSpot

Read-only CRM lookup by email. The app searches contacts and reads the associated company. It does not create or update HubSpot records.

## Configuration

```env
HUBSPOT_API_KEY=
```

Use a private app token with permission to read contacts and companies. In production the value lives in the Secrets Manager JSON as `HUBSPOT_API_KEY`, and the web task injects it.

If the key is empty, enrichment sets `hubspot.status` to `not_configured`.

## What is stored

`user.hubspot` after a successful match:

- Name, title, phone, location, lifecycle stage, lead status, LinkedIn URL
- Company name plus the associated company record (domain, industry, description, size, location)

`not_found` means HubSpot answered and has no contact for that email.

## When it runs

Every profile enrichment, including `POST /api/v1/people`, which creates a provisional profile when the email is new and then runs enrichment before responding.
