import asyncio
import json
import logging
import secrets
import time
from typing import Any

from jsonschema import Draft202012Validator
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

logger = logging.getLogger(__name__)

TUTU_MCP_URL = "https://mcp.tutu.ru/mcp"


class CheckoutNotSent(RuntimeError):
    """The provider registration tool was definitely not invoked."""


class TutuResponseError(RuntimeError):
    """Fixed diagnostic category, never provider text or passenger data."""


def _decode_tool_result(result: Any, *, sensitive: bool = True) -> dict:
    if getattr(result, "isError", False):
        if not sensitive:
            # Search errors may contain useful public disambiguation details.
            text = " ".join(str(getattr(item, "text", "")) for item in getattr(result, "content", [])).strip()
            raise RuntimeError(text or "Tutu MCP returned an error")
        raise TutuResponseError("tool_error")

    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict) and structured:
        payload = structured
    else:
        text = next(
            (getattr(item, "text", "") for item in getattr(result, "content", [])
             if getattr(item, "text", None)),
            "",
        )
        if not text:
            raise TutuResponseError("empty_response")
        try:
            payload = json.loads(text)
        except (ValueError, TypeError):
            raise TutuResponseError("invalid_json") from None
    if isinstance(payload, dict) and "error" in payload:
        if not sensitive:
            raise RuntimeError(str(payload["error"]))
        raise TutuResponseError("payload_error")
    if isinstance(payload, dict) and "result" in payload:
        nested = payload["result"]
        try:
            payload = json.loads(nested) if isinstance(nested, str) else nested
        except (ValueError, TypeError):
            raise TutuResponseError("invalid_nested_json") from None
        if isinstance(payload, dict) and "error" in payload:
            if not sensitive:
                raise RuntimeError(str(payload["error"]))
            raise TutuResponseError("nested_error")
    if not isinstance(payload, dict):
        raise TutuResponseError("unexpected_type")
    return payload


class TutuMCPClient:
    def __init__(self, url: str = TUTU_MCP_URL):
        self.url = url

    async def _call(self, tool_name: str, arguments: dict) -> dict:
        sensitive = tool_name == "register_checkout_passengers"
        phase = "connect"
        try:
            async with asyncio.timeout(90):
                async with streamable_http_client(self.url) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        phase = "initialize"
                        await session.initialize()
                        if sensitive:
                            phase = "schema_check"
                            listed = await session.list_tools()
                            tool = next((t for t in listed.tools if t.name == tool_name), None)
                            if tool is None:
                                raise CheckoutNotSent("tool_unavailable")
                            if not Draft202012Validator(tool.inputSchema).is_valid(arguments):
                                raise CheckoutNotSent("schema_mismatch")
                        phase = "invoke"
                        result = await session.call_tool(tool_name, arguments)
                        phase = "decode"
                        decoded = _decode_tool_result(result, sensitive=sensitive)
            return decoded
        except Exception as exc:
            if sensitive:
                reason = str(exc) if isinstance(exc, TutuResponseError) else "unclassified"
                logger.error("Sensitive Tutu MCP call failed; phase=%s reason=%s", phase, reason)
                if phase in {"connect", "initialize", "schema_check"}:
                    raise CheckoutNotSent("registration_not_invoked") from None
                # Never propagate provider text, which may contain passenger data.
                raise RuntimeError(f"Tutu registration outcome uncertain: {phase}") from None
            logger.exception("Tutu MCP call failed: %s", tool_name)
            raise

    async def search_avia(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        adults: int = 1,
        page_size: int = 30,
        page: int = 1,
        children: int = 0,
        infants: int = 0,
        return_date: str | None = None,
    ) -> dict:
        return await self._call(
            "search_avia",
            {
                "origin": origin,
                "destination": destination,
                "departure_date": departure_date,
                **({"return_date":return_date} if return_date else {}),
                "adults": adults,
                "children": children,
                "infants": infants,
                "service_class": "Y",
                "page": page,
                "page_size": page_size,
                "sort": "price_asc",
                "direct_only": False,
                "view": "compact",
            },
        )

    async def search_avia_all(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        adults: int = 1,
        children: int = 0,
        infants: int = 0,
        return_date: str | None = None,
    ) -> dict:
        """Load every page exposed by the provider, without a cheaper-first cutoff."""
        combined: list[dict] = []
        seen: set[str] = set()
        latest_meta: dict = {}
        exhausted = False

        for page in range(1, 11):
            payload = await self.search_avia(
                origin=origin,
                destination=destination,
                departure_date=departure_date,
                adults=adults,
                **({"children":children,"infants":infants} if children or infants else {}),
                **({"return_date":return_date} if return_date else {}),
                page_size=30,
                page=page,
            )
            latest_meta = payload.get("meta") or latest_meta
            previous_count = len(combined)
            for offer in payload.get("offers") or []:
                offer_id = str(offer.get("offer_id") or "")
                if offer_id and offer_id in seen:
                    continue
                if offer_id:
                    seen.add(offer_id)
                combined.append(offer)

            if latest_meta.get("has_more") is False:
                exhausted = True
                break
            if len(combined) == previous_count:  # Empty or repeated page: never loop blindly.
                break
        latest_meta = dict(latest_meta)
        latest_meta["loaded_offers"] = len(combined)
        latest_meta["complete"] = exhausted and latest_meta.get("total_matched_exact") is not False
        return {"offers": combined, "meta": latest_meta}

    async def search_multitransport(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        *,
        adults: int = 1,
        optimize_for: str = "price",
        page_size: int = 12,
        page: int = 1,
        modes: list[str] | None = None,
    ) -> dict:
        arguments = {
            "origin": origin,
            "destination": destination,
            "departure_date": departure_date,
            "adults": adults,
            "optimize_for": optimize_for,
            "page": page,
            "page_size": page_size,
            "view": "compact",
        }
        if modes:
            arguments["modes"] = modes
        return await self._call("search_multitransport", arguments)

    async def search_hotels(
        self,
        city_name: str,
        check_in: str,
        check_out: str,
        *,
        adults: int = 1,
        children_ages: list[int] | None = None,
        page_size: int = 10,
        page: int = 1,
    ) -> dict:
        return await self._call(
            "search_hotels",
            {
                "city_name": city_name,
                "check_in": check_in,
                "check_out": check_out,
                "adults": adults,
                "children_ages": children_ages or [],
                "page": page,
                "page_size": page_size,
                "view": "compact",
            },
        )

    async def search_rail(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        *,
        passengers: int = 1,
        page_size: int = 10,
        page: int = 1,
        sort: str = "price_asc",
        train_numbers: list[str] | None = None,
    ) -> dict:
        return await self._call(
            "search_rail",
            {
                "origin": origin,
                "destination": destination,
                "departure_date": departure_date,
                "passengers": passengers,
                "page": page,
                "page_size": page_size,
                "sort": sort,
                "view": "compact",
                **({"train_numbers": train_numbers} if train_numbers else {}),
            },
        )

    async def rail_seatmap(self, details_ref: dict, car_number: str) -> dict:
        return await self._call("get_rail_seatmap", {
            "details_ref": details_ref, "car_number": car_number,
            "max_cars": 1, "max_seats_per_car": 120,
        })

    async def search_bus(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        *,
        adults: int = 1,
        children: int = 0,
        page_size: int = 10,
        page: int = 1,
        sort: str = "price_asc",
    ) -> dict:
        return await self._call(
            "search_bus",
            {
                "origin": origin,
                "destination": destination,
                "departure_date": departure_date,
                "adults": adults,
                "children": children,
                "page": page,
                "page_size": page_size,
                "sort": sort,
                "view": "compact",
            },
        )

    async def search_etrain(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        *,
        page_size: int = 10,
        page: int = 1,
        sort: str = "price_asc",
    ) -> dict:
        return await self._call(
            "search_etrain",
            {
                "origin": origin,
                "destination": destination,
                "departure_date": departure_date,
                "page": page,
                "page_size": page_size,
                "sort": sort,
                "view": "compact",
            },
        )

    async def get_rail_details(self, details_ref: dict) -> dict:
        if not isinstance(details_ref, dict) or not details_ref:
            raise ValueError("Rail details_ref required")
        return await self._call("get_offer_details", {
            "product_type": "rail", "details_ref": dict(details_ref),
        })

    async def get_rail_seatmap(
        self, details_ref: dict, *, car_number: str | None = None,
        view: str = "compact", task: str | None = None, seats_together: int = 2,
    ) -> dict:
        required = ("departure_station_code", "arrival_station_code", "departure_at", "train_number")
        if not isinstance(details_ref, dict) or any(not details_ref.get(k) for k in required):
            raise ValueError("Incomplete rail details_ref")
        if view not in ("compact", "full") or task not in (None, "summary", "together", "far_from_wc", "female"):
            raise ValueError("Invalid rail seatmap options")
        if task == "together" and (type(seats_together) is not int or not 2 <= seats_together <= 6):
            raise ValueError("Together requires 2–6 passengers")
        args = {"details_ref": dict(details_ref), "view": view}
        if car_number is not None:
            if not isinstance(car_number, str) or not car_number.strip():
                raise ValueError("Invalid car number")
            args["car_number"] = car_number
        if task is not None:
            args["task"] = task
        if task == "together":
            args["seats_together"] = seats_together
        return await self._call("get_rail_seatmap", args)

    async def create_checkout_link(self, checkout_ref: dict) -> dict:
        return await self._call("create_checkout_link", dict(checkout_ref))

    async def register_checkout_passengers(
        self,
        *,
        passengers: list[dict],
        customer: dict,
        avia_offer: dict | None = None,
        rail_offer: dict | None = None,
        bus_offer: dict | None = None,
    ) -> dict:
        """Invoke exactly one explicitly confirmed offer; never automatically retry."""
        sources = {k:v for k,v in (("avia_offer",avia_offer),("rail_offer",rail_offer),("bus_offer",bus_offer)) if v is not None}
        if len(sources) != 1 or not all(isinstance(v,dict) and v for v in sources.values()):
            raise CheckoutNotSent("invalid_offer_source")
        return await self._call("register_checkout_passengers", {
            "passengers": passengers, "customer": customer, **sources,
        })


class CheckoutRefCache:
    def __init__(self, ttl_seconds: int = 1800):
        self.ttl_seconds = ttl_seconds
        self._items: dict[str, tuple[float, dict]] = {}

    def put(self, checkout_ref: dict) -> str:
        self.cleanup()
        key = secrets.token_urlsafe(7)
        self._items[key] = (time.monotonic() + self.ttl_seconds, checkout_ref)
        return key

    def get(self, key: str) -> dict | None:
        item = self._items.get(key)
        if not item:
            return None
        expires_at, checkout_ref = item
        if expires_at <= time.monotonic():
            self._items.pop(key, None)
            return None
        return checkout_ref

    def cleanup(self) -> None:
        now = time.monotonic()
        expired = [key for key, (expires_at, _) in self._items.items() if expires_at <= now]
        for key in expired:
            self._items.pop(key, None)


class SearchResultCache:
    def __init__(self, ttl_seconds: int = 1800):
        self.ttl_seconds = ttl_seconds
        self._items: dict[str, tuple[float, dict]] = {}

    def put(self, payload: dict) -> str:
        self.cleanup()
        key = secrets.token_urlsafe(7)
        self._items[key] = (time.monotonic() + self.ttl_seconds, payload)
        return key

    def get(self, key: str) -> dict | None:
        item = self._items.get(key)
        if not item:
            return None
        expires_at, payload = item
        if expires_at <= time.monotonic():
            self._items.pop(key, None)
            return None
        return payload

    def discard(self, key: str) -> None:
        self._items.pop(key, None)

    def cleanup(self) -> None:
        now = time.monotonic()
        expired = [key for key, (expires_at, _) in self._items.items() if expires_at <= now]
        for key in expired:
            self._items.pop(key, None)


tutu_mcp = TutuMCPClient()
tutu_checkout_cache = CheckoutRefCache()
tutu_search_cache = SearchResultCache()
passenger_booking_cache = SearchResultCache(ttl_seconds=1800)


def avia_party_counts(ref):
    """Provider-priced passenger slots, never coerce booleans or strings."""
    if not isinstance(ref,dict):
        raise ValueError("Invalid avia reference")
    counts=tuple(ref.get(k,default) for k,default in (
        ("passengers_full",1),("passengers_child",0),("passengers_infant",0)))
    a,c,i=counts
    if any(type(n) is not int or n<0 for n in counts) or a<1 or i>a or sum(counts)>9:
        raise ValueError("Invalid avia passenger composition")
    return counts
