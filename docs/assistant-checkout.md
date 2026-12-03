# Assistant checkout pilot

Disabled by default (unset ASSISTANT_PAIR_BOT_USERNAME). Telegram pairing is limited to the bot's configured administrators during the pilot. This pilot is one adult,
one-way flight on Tutu. It does not pay, expose passport data to the assistant,
or accept a price or provider reference from the browser.

## Two browsers, different permissions

1. Open /assistant in the assistant's browser. The browser receives a Secure,
   HttpOnly, SameSite=Strict cookie. Compare the code in Telegram and explicitly
   authorize in the bot’s private chat. A conditional update consumes this code
   and binds the grant to the consenting Telegram account.
2. Open the subsequent private Telegram link once **in your own browser**.
   Use the same browser later for personal review. The invitation expires after
   ten minutes and is single-use. The resulting owner review cookie is separate
   from the assistant's cookie. A browser containing the assistant cookie
   cannot open or redeem a private review. Neither cookie authenticates to the
   existing passport management endpoints.
3. The assistant searches and selects a server-owned quote. Its public quote ID
   expires after eight minutes, is scoped to the exact assistant browser, and is
   not an authorization credential. Share the review URL, not a document.
4. Only the authenticated personal browser displays full details from the
   vault, bound to the exact quote. The owner selects the saved document,
   verifies passenger, contacts, itinerary, fare and price, then confirms
   creation of an unpaid booking. The server verifies the quote again and
   reuses the passenger version check and the one-invocation provider lock.
   Tutu rotates its internal offer references; match exact segments and fare
   conditions, and require a new confirmation when the actual amount changes.
5. The assistant may retrieve only status, validated Tutu pay URL and expiry.
   Unknown results do not authorize a retry. The user pays independently.

The two grants last up to 14 days. /disconnect_assistant invalidates both and
blocks a queued but not yet initiated checkout. It does not cancel an already
submitted order. Expired quote/grant data is periodically removed. This feature
must not surface pass numbers or one-time invitation links in logs or in chat.

## Release gate

- Run tests with a synthetic traveler and mocked booking service only. The
  read-only search may use public Tutu inventory.
- Merged code is not an enabled pilot. Production deployment must ship the
  shared model and pairing module in both existing upload lists. The profile
  deployment additionally ships web routes, checkout modules and pages.
- Keep ASSISTANT_PAIR_BOT_USERNAME unset until after staging and a narrow
  operator-reviewed production configuration. Confirm health and both browser
  roles with synthetic data before asking an owner to link a real profile.
- Concrete payment prices can change on Tutu; the portal does not pay. Make no
  real reservations until the owner confirms a specific trip in the private UI.

Staging exercise: two independent Chromium contexts at 390 px and 1280 px,
real browser pairing and personal review UI on loopback HTTPS, a mocked private
Telegram callback, and a synthetic profile/provider. The assistant never sees
the passport; the checkout step produces a synthetic payment URL once.
