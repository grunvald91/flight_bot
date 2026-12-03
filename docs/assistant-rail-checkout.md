# Rail checkout and bedding

Draft groundwork only, not a deployed checkout path. The current assistant pilot
issues one-way airline orders only. No live reservation was attempted.

A selected railway seat must be checked against the exact route, departure, car,
seat, fare group and tariff from a fresh Tutu seat map. Seat-map totals may not
include the booking service fee; never present them as the final payable total.
Saved passenger and document still need private owner review on the exact order.

Checked the authoritative Tutu MCP contract for register_checkout_passengers:
rail_offer requires the route reference, car and seats; no parameter selects or
confirms linen. The public seat map for the representative route contained an
amenity BEDDING. That is not proof of inclusion, and selecting a tariff type is
not proof either. The draft must not submit data or hold a seat when the request
includes unconfirmed bedding. Extend only through a supported provider flow if
it can explicitly add the item and expose a verified payable total. Do not send
a checkout or seat selection URL as if it were the requested payment link.
