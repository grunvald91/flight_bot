# Assistant checkout pilot
This draft implements browser pairing and server-owned quotes, not booking. Keep ASSISTANT_PAIR_BOT_USERNAME
unset until the complete flow has been reviewed and exercised in staging.

The browser receives an HttpOnly Secure SameSite=Strict cookie. Telegram receives
a separate, five-minute approval token with a matching display code. The owner
explicitly approves in the bot's private chat. A one-time conditional update binds
the cookie to that owner, expires the approval token and prevents rebinding.
The browser's status endpoint returns a boolean only. The grant expires after
14 days and can be revoked in Telegram. It is not accepted by the profile
management or existing Telegram checkout endpoints.

The linked browser can search one-way flights for one adult. Search returns
only normalized public trip fields and an opaque quote ID, never the underlying
Tutu reference. Quotes expire in eight minutes; current grant ownership and the
exact browser are checked again on selection. A quote is not a reservation.

For the checkout increment:
- Re-fetch and verify the same itinerary, fare and price before booking. Never
  accept a provider reference or amount supplied by the browser.
- A saved document may be selected by an opaque, owner-scoped identifier, never
  by Telegram ID supplied by the caller. Do not mount or relax the existing
  profile read endpoint for the assistant cookie.
- Provide the full passenger and offer review directly to the owner in the
  protected UI when the provider requires it. Do not send full review data to
  the assistant or put identifiers in logs or URLs.
- Recheck grant validity, quote, document version and explicit booking
  confirmation before the single idempotent provider call; do not retry an
  unknown outcome. Reuse booking state and recovery safeguards.
- Return only validated payment URL and expiry. Never make a payment.
- Start with one adult on avia; do not advertise rail or bus until their
  checkout and document rules are supported and tested end to end.

Release note: the current deployments explicitly copy files. Before merge,
update both deployment manifests and their backups, test mixed-version startup
and DB table creation, and keep the default disabled until a staging run covers
both real browser roles with synthetic passengers and a mocked booking adapter.
