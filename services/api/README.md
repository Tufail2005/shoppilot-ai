# ShopPilot AI API

Phase 8 uses the existing order and ticket routes. Customer-facing GETs add
`customer_view=true`, which requires a current customer role and applies
ownership to rows and counts. The omitted flag retains the existing
administrator and customer behavior.

`POST /tickets` accepts optional `client_request_id` (UUID). Reuse the key
with the original validated details after an uncertain result. An identical
request returns `201` with the existing ticket; different details under the
same customer/key return `409`. Legacy callers may omit the key. The ticket
and `ticket.created` audit event commit atomically. No ticket processing
worker is started by the creation call.

The forward migration is
`supabase/migrations/20261128100000_phase_8_ticket_creation_idempotency.sql`.
Verify fresh and populated upgrades against a disposable database from the
repository root:

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Fresh
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Verify
```

For an approved release, apply the migration before deploying the API, then
deploy the web app. On application rollback, roll back the web app before
the API and leave the additive schema in place.
