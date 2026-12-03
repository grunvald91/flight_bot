# Rail checkout and bedding

The assistant can prepare an unpaid Tutu reservation for one adult on a direct
one-way train, with one explicitly selected wagon and seat. Never assumes a
seat, selects a gender-restricted compartment, or pays for the reservation.

The exact train, wagon, seat, seat-map fare and adult document are bound to an
isolated owner review. Re-read the train and seat map before both review and
reservation. A sold seat, changed fare, expired departure or revoked connection
must never result in a hold. The provider may rotate its internal quote; the
user still reviews the same exact train, seat and fare. Keep the existing
booking lock and segregated browser cookies. Rail uses the passenger name as
written in the document (do not substitute the aviation transliteration for a
Russian internal passport).

Seat-map prices are estimates; the exact amount is on the Tutu payment page.
The current rail registration contract does not expose a bedding selection
field. The rolling stock's BEDDING amenity is not proof of inclusion. No linen
is added separately by this feature; no promise that an already included item
can be removed. Do not enter this flow if the user requires guaranteed linen.

Validation uses public read-only search/seat map and synthetic booking
fixtures. Nothing calls a real reservation until an independently
authenticated owner explicitly confirms the exact review.
