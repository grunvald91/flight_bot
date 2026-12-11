"""Restart-safe flight results and minimal provider link refs (no passenger data).

The user chooses when to open a provider link; only the provider can decide if
the fare still exists. No bot-imposed age limit or automatic re-search.
"""

import json
import os
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import time
from typing import Callable

_KEY = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DB = Path(__file__).resolve().parents[2] / "private_cache" / "discovery.sqlite3"
_AVIA_REF_FIELDS = (
    "transport", "product_type", "search_results_url", "offer_hash",
    "departure_geo_city_id", "arrival_geo_city_id", "departure_avia_id",
    "arrival_avia_id", "departure_at", "service_class", "passengers_full",
    "passengers_child", "passengers_infant", "is_round_trip",
    "return_departure_at", "is_multi_pnr",
)
_PART_FIELDS = (
    "offer_hash", "departure_geo_city_id", "arrival_geo_city_id",
    "departure_at", "service_class", "from", "to", "flights",
    "passengers_full", "passengers_child", "passengers_infant",
)
_SUMMARY_FIELDS = (
    "from", "to", "departure_at", "arrival_at", "price_amount",
    "price_currency", "service_class", "fare_family", "baggage", "return_departure_at",
    "return_arrival_at", "self_transfer", "domestic_ru", "search_origin", "search_destination",
)
_SEGMENT_FIELDS = ("from", "to", "departure_at", "arrival_at", "flight", "carrier", "dep_iata", "arr_iata", "from_geo_point_id", "to_geo_point_id", "baggage", "service_class", "self_transfer")
_SENSITIVE_KEYS = frozenset(("passport", "passport_number", "document", "document_number",
                             "birth_date", "first_name", "last_name", "email", "phone",
                             "contact", "passenger_name", "passenger_data"))
_NESTED_FLIGHT_FIELDS = frozenset(("name", "city", "city_name", "terminal", "code", "iata", "airport_iata", "id", "airport",
                                   "from", "to", "flights", "flight", "number",
                                   "voyage_no", "carrier", "airline", "departure_at",
                                   "arrival_at", "offer_hash", "service_class"))


def _redact_sensitive(value):
    if isinstance(value, dict):
        return {key: _redact_sensitive(item) for key, item in value.items()
                if isinstance(key, str) and key.lower() not in _SENSITIVE_KEYS}
    if isinstance(value, list):
        return [_redact_sensitive(item) for item in value]
    return value if isinstance(value, (str, int, float, bool, type(None))) else None


def _flight_value(value):
    if isinstance(value, dict):
        return {key: _flight_value(item) for key, item in value.items()
                if key in _NESTED_FLIGHT_FIELDS}
    if isinstance(value, list):
        return [_flight_value(item) for item in value]
    return value if isinstance(value, (str, int, float, bool, type(None))) else None


def _scalar(value):
    return value if isinstance(value, (str, int, float, bool, type(None))) else None


def _link_ref(ref: dict) -> dict:
    if not isinstance(ref, dict):
        return {}
    result = {name: _redact_sensitive(ref[name]) for name in _AVIA_REF_FIELDS if name in ref}
    if isinstance(ref.get("checkout_parts"), list):
        result["checkout_parts"] = [
            {name: (_flight_value(part[name]) if name in ("from", "to", "flights")
                    else _redact_sensitive(part[name]))
             for name in _PART_FIELDS if name in part}
            for part in ref["checkout_parts"] if isinstance(part, dict)
        ]
    return result


def _offer_summary(summary: dict) -> dict:
    if not isinstance(summary, dict):
        return {}
    result = {name: _scalar(summary[name]) for name in _SUMMARY_FIELDS if name in summary}
    conditions=summary.get("fare_conditions")
    if isinstance(conditions,dict):
        result["fare_conditions"]={k:_redact_sensitive(v) for k,v in conditions.items() if k in ("fare_family","refundable","changeable","exchangeable","baggage","cabin_baggage","carry_on")}
    result["segments"] = [
        {**{name: _scalar(segment[name]) for name in _SEGMENT_FIELDS if name in segment},
         **({"fare_conditions": _redact_sensitive(segment["fare_conditions"])} if isinstance(segment.get("fare_conditions"),dict) else {})}
        for segment in summary.get("segments", []) if isinstance(segment, dict)
    ]
    return result


def can_open_result(payload: dict, callback) -> bool:
    """Scope private searches to their owner; legacy display-only rows remain readable."""
    meta = payload.get("meta") or {}
    owner = meta.get("owner_id")
    chat = meta.get("chat_id")
    user = getattr(getattr(callback, "from_user", None), "id", None)
    chat_now = getattr(getattr(getattr(callback, "message", None), "chat", None), "id", None)
    if owner is not None:
        return user == owner and (chat is None or chat_now == chat)
    if chat is not None:
        return chat_now == chat and not any(offer.get("checkout_ref") for offer in payload.get("offers") or [])
    return not any(offer.get("checkout_ref") for offer in payload.get("offers") or [])


def _card_segment_conditions(conditions):
    result={k:_scalar(conditions[k]) for k in ("refundable","changeable","exchangeable") if k in conditions}
    for key in ("baggage","cabin_baggage","carry_on"):
        bag=conditions.get(key)
        if isinstance(bag,dict):
            result[key]={k:_scalar(bag[k]) for k in ("included","pieces","kg","weight_kg") if k in bag}
    return result


def _display_offer(offer: dict, summary: dict | None = None) -> dict:
    """Persist visible fields and narrowly allowlisted non-PII provider link data."""
    price = offer.get("price") or {}
    discovery = offer.get("_discovery") or {}
    review = offer.get("review_summary") or {}
    result = {
        "offer_id": offer.get("offer_id"),
        "_source_index": offer.get("_source_index"),
        "price": {"amount": price.get("amount"), "currency": price.get("currency")},
        "_discovery": {"destination_code": _scalar(discovery.get("destination_code")), "city": discovery.get("city"), "country": discovery.get("country"),
                       "country_code": discovery.get("country_code")},
        "search_results_url": _scalar(offer.get("search_results_url")),
        "review_summary": {"label": review.get("label")},
        "departure_at": offer.get("departure_at"),
        "arrival_at": offer.get("arrival_at"),
        "duration_min": offer.get("duration_min"),
        "carriers": [str(value) for value in (offer.get("carriers") or [])],
        "checkout_ref": _link_ref(offer.get("checkout_ref") or {}),
        "has_self_transfer": offer.get("has_self_transfer") is True or offer.get("is_multi_pnr") is True,
        "booking_summary": _offer_summary(summary if isinstance(summary,dict) else offer.get("booking_summary") or {}),
    }
    result["legs"] = [({
        "from": _flight_value(leg.get("from")),
        "to": _flight_value(leg.get("to")),
        **{k:_scalar(leg[k]) for k in ("label","departure_at","arrival_at","duration_min") if k in leg},
        # Preserve empty/malformed positions as empty dicts: the transfer-count
        # validator must reach the same result before and after a restart.
        "segments": [({"voyage_no": _scalar(segment.get("voyage_no")),
                       "departure_at": _scalar(segment.get("departure_at")),
                       "arrival_at": _scalar(segment.get("arrival_at")),
                       **{k:_scalar(segment[k]) for k in ("carrier","airline","flight_number","duration_min","service_class","cabin","from_geo_point_id","to_geo_point_id","dep_iata","arr_iata") if k in segment},
                       **{k:_flight_value(segment[k]) for k in ("from","to") if k in segment},
                       **({"connection":{k:_scalar(segment["connection"][k]) for k in ("self_transfer","layover_min") if k in segment["connection"]}} if isinstance(segment.get("connection"),dict) else {}),
                       **({"conditions":_card_segment_conditions(segment["conditions"])} if isinstance(segment.get("conditions"),dict) else {})}
                      if isinstance(segment, dict) and segment else {})
                     for segment in (leg.get("segments") or [])]
                     if isinstance(leg.get("segments"), list) else [],
    } if isinstance(leg, dict) else {}) for leg in (offer.get("legs") or [])] if isinstance(offer.get("legs"), list) else []
    result["variants"] = []
    for variant in (offer.get("variants") or []):
        if not isinstance(variant, dict):
            continue
        conditions = variant.get("conditions")
        conditions = conditions if isinstance(conditions,dict) else {}
        visible = _card_segment_conditions(conditions)
        if "fare_family" in conditions:
            visible["fare_family"] = _scalar(conditions["fare_family"])
        for name in ("baggage","cabin_baggage","carry_on"):
            bag=conditions.get(name)
            if isinstance(bag,dict) and "dimensions" in bag:
                visible.setdefault(name,{})["dimensions"]=_scalar(bag["dimensions"])
        result["variants"].append({"conditions":visible})
    return result


class DiscoveryArchive:
    def __init__(self, path: Path = _DB, *, ttl_seconds: int = 86400,
                 clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.ttl_seconds = ttl_seconds  # legacy constructor argument; not used to expire results
        self.clock = clock

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path.parent, 0o700)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        conn = sqlite3.connect(self.path, timeout=5)
        conn.execute("CREATE TABLE IF NOT EXISTS search_archive ("
                     "key TEXT PRIMARY KEY, expires_at REAL NOT NULL, payload TEXT NOT NULL)")
        return conn

    def put(self, key: str, payload: dict) -> None:
        if not _KEY.fullmatch(key):
            raise ValueError("Invalid archive key")
        summaries = payload.get("booking_summaries") or []
        display = {
            "offers": [_display_offer(offer, summaries[index] if index < len(summaries) else None)
                       for index, offer in enumerate(payload.get("offers", []))],
            "meta": {name: (payload.get("meta") or {}).get(name)
                     for name in ("origin", "destination", "departure_date", "return_date", "unverified", "owner_id", "chat_id", "kind", "compare_fares", "party", "direct_only", "long_key", "long_connections")},
        }
        nearby = (payload.get("meta") or {}).get("nearby")
        if isinstance(nearby, list):
            display["meta"]["nearby"] = [
                {"day": _scalar(row.get("day")), "price": _scalar(row.get("price"))}
                for row in nearby[:2] if isinstance(row, dict)
            ]
        encoded = json.dumps(display, ensure_ascii=False, allow_nan=False)
        with closing(self._connect()) as conn:
            with conn:
                conn.execute("INSERT OR REPLACE INTO search_archive (key, expires_at, payload) VALUES (?, ?, ?)",
                             (key, 0, encoded))

    def put_browse(self, key: str, payload: dict) -> None:
        """Store only a scoped, display-only snapshot of indicative destinations."""
        if not _KEY.fullmatch(key):
            raise ValueError("Invalid archive key")
        meta = payload.get("meta") or {}
        if type(meta.get("owner_id")) is not int or type(meta.get("chat_id")) is not int:
            raise ValueError("Browse results require owner and chat scope")
        fields = ("origin", "destination", "city", "country", "country_code", "price",
                  "departure_at", "transfers", "airline", "flight_number", "duration")
        # Keep the independently priced direct flight. The "direct only" view
        # uses it even when the cheapest itinerary has connections.
        options = []
        for row in payload.get("options", []):
            if not isinstance(row, dict):
                continue
            saved = {name: _scalar(row[name]) for name in fields if name in row}
            direct = row.get("direct")
            if isinstance(direct, dict):
                saved["direct"] = {name: _scalar(direct[name]) for name in fields if name in direct}
            options.append(saved)
        display = {
            "options": options,
            "meta": {"kind": "browse", **{name: _scalar(meta.get(name)) for name in
                     ("owner_id", "chat_id", "origin", "departure_date",
                      "country_code", "direct_checked", "unresolved", "source_rows")}},
        }
        encoded = json.dumps(display, ensure_ascii=False, allow_nan=False)
        with closing(self._connect()) as conn:
            with conn:
                conn.execute("INSERT OR REPLACE INTO search_archive (key, expires_at, payload) VALUES (?, ?, ?)",
                             (key, 0, encoded))

    def put_month(self, key: str, payload: dict) -> None:
        """Restart-safe month snapshot; no passenger data or untrusted links."""
        if not _KEY.fullmatch(key):
            raise ValueError("Invalid archive key")
        meta = payload.get("meta") or {}
        if (type(meta.get("owner_id")) is not int or
                type(meta.get("chat_id")) is not int or
                meta["owner_id"] != meta["chat_id"] or
                meta.get("kind") != "month"):
            raise ValueError("Month results require a private owner and chat")
        fields = ("origin", "destination", "price", "departure_at",
                  "transfers", "airline", "flight_number", "duration",
                  "currency", "return_at", "return_date")
        options = []
        for row in payload.get("options") or []:
            if isinstance(row, dict):
                options.append({name: _scalar(row[name]) for name in fields if name in row})
        display = {
            "options": options,
            "meta": {"kind": "month", **{name: _scalar(meta.get(name)) for name in
                     ("owner_id", "chat_id", "origin", "destination",
                      "origin_name", "target_name", "start", "days", "all_checked", "direct_checked")}},
        }
        encoded = json.dumps(display, ensure_ascii=False, allow_nan=False)
        with closing(self._connect()) as conn:
            with conn:
                conn.execute("INSERT OR REPLACE INTO search_archive (key, expires_at, payload) VALUES (?, ?, ?)",
                             (key, 0, encoded))

    def put_fares(self, key: str, payload: dict) -> None:
        """Store only fare display data, scoped to the requesting user and chat."""
        if not _KEY.fullmatch(key):
            raise ValueError("Invalid archive key")
        meta = payload.get("meta") or {}
        if meta.get("kind") != "fare" or type(meta.get("owner_id")) is not int or type(meta.get("chat_id")) is not int:
            raise ValueError("Missing fare owner")
        fields = ("origin","destination","price","departure_at","arrival_at","transfers","airline","flight_number","duration","link")
        display = {"meta": {name: _scalar(meta.get(name)) for name in
            ("kind","owner_id","chat_id","message_id","origin","destination","origin_name","target_name","departure_date")},
            "options": [{name:_scalar(row[name]) for name in fields if name in row}
                        for row in payload.get("options",[]) if isinstance(row,dict)]}
        display["meta"]["nearby"] = [{"day":_scalar(row.get("day")),"price":_scalar(row.get("price"))}
            for row in meta.get("nearby",[]) if isinstance(row,dict)]
        encoded = json.dumps(display,ensure_ascii=False,allow_nan=False)
        with closing(self._connect()) as conn:
            with conn:
                conn.execute("INSERT OR REPLACE INTO search_archive (key, expires_at, payload) VALUES (?, ?, ?)",
                             (key, 0, encoded))

    def recent_air_routes(self, owner_id: int, limit: int = 5) -> list[tuple[str, str]]:
        """Recover exact private routes from previously archived searches."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT origin, destination FROM ("
                "SELECT rowid AS seq, json_extract(payload, '$.meta.origin') AS origin, "
                "json_extract(payload, '$.meta.destination') AS destination FROM search_archive "
                "WHERE json_extract(payload, '$.meta.owner_id') = ? AND "
                "json_extract(payload, '$.meta.chat_id') = ? AND "
                "json_extract(payload, '$.meta.kind') IN ('fare','tutu')) "
                "WHERE origin GLOB '[A-Z][A-Z][A-Z]' AND destination GLOB '[A-Z][A-Z][A-Z]' "
                "AND origin != destination GROUP BY origin, destination ORDER BY max(seq) DESC LIMIT ?",
                (owner_id, owner_id, max(1, min(limit, 30)))
            ).fetchall()
        return [(origin, destination) for origin, destination in rows]

    def get(self, key: str) -> dict | None:
        if not _KEY.fullmatch(key):
            return None
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT payload FROM search_archive WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else None


discovery_archive = DiscoveryArchive()
