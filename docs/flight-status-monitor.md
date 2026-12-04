# Hourly flight status monitor (AirLabs pilot)

Default: disabled. Set AIRLABS_API_KEY in the service's secret environment, never in the repo or chat, and enable AIRLABS_STATUS_ENABLED=1 only after checking the actual free-key response, usage terms and remaining provider quota. Do not purchase a plan. The dedicated key must not be used by other jobs if relying on the local cap.

- Reads user-confirmed aviation purchases only; sends no passenger information to AirLabs.
- Groups exact flight identities by departure airport and filters the board by required airlines. One shared hourly board per airport, including up to four pages of 50 rows, with every attempted call counted; local UTC-calendar-month cap 950. The provider billing reset may differ; verify its quota in the dashboard before enabling. No requests when no eligible flights exist. The documented board horizon is 10 hours, not the entire advance purchase period.
- Requires flight number, both airport IATA codes and known time offset. Exact scheduled local date/time and route must match. A missing, conflicting, or partial response is not evidence of cancellation. Only explicit provider cancellation or delay/estimate information with a scheduled status creates notices. If the board cannot be completed within the page or request budget, it is discarded. If AirLabs changes the original scheduled time rather than reporting an estimate, the strict matching can miss the change.
- Sends only changed explicit observations, privately to current confirmed owners. The hourly board and recipient dedup state survive restarts. A Telegram timeout is ambiguous and not automatically repeated. No automatic changes to tickets or scheduled reminders.
- Board snapshots expire after two days and per-recipient dedup history after seven days. No documents, payment information or contacts in the provider request.
- API contract: https://airlabs.co/docs/schedules (50 rows per free request; pagination, fields, up to 10 hours). The documentation does not mark status and estimated times as guaranteed free fields. Test real coverage and permissions before enabling; if absent, keep disabled.

