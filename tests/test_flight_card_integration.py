from copy import deepcopy
from datetime import date
from types import SimpleNamespace
import pytest

from bot.services.flight_card_integration import to_flight_card, flight_card_html
from bot.services.flight_card_view import build_view
from bot.services.discovery_archive import _display_offer

DAY="2027-01-10"
RETURN="2027-01-17"
CTX=SimpleNamespace(party=(1,1,1),departure_day=date.fromisoformat(DAY))


def segment(origin,dest,start,end,flight,carrier="Победа"):
    return {"from":origin,"to":dest,"departure_at":start,"arrival_at":end,
            "voyage_no":flight,"carrier":carrier,"duration_min":120}


def offer():
    s=segment("Москва — Шереметьево (SVO), терм. D","Сочи, AER",
              DAY+"T10:00:00+03:00",DAY+"T12:00:00+03:00","DP-TEST")
    return {"price":{"amount":3689.97,"currency":"RUB"},
            "checkout_ref":{"offer_hash":"not-visible","passengers_full":1,
                            "passengers_child":1,"passengers_infant":1,
                            "service_class":"ECONOMIC"},
            "legs":[{"label":"outbound","segments":[s],"duration_min":120}],
            "variants":[{"conditions":{"baggage":{"pieces":0},
                        "cabin_baggage":{"pieces":1,"kg":10},"refundable":False}}],
            "passengers":[{"document_number":"NEVER_RENDER","email":"never@example.invalid"}]}


def round_trip():
    row=offer()
    back=segment("Сочи, AER","Москва — Шереметьево (SVO)",
                 RETURN+"T10:00:00+03:00",RETURN+"T12:00:00+03:00","DP-BACK")
    row["legs"].append({"label":"return","segments":[back],"duration_min":120})
    row["checkout_ref"].update(is_round_trip=True,return_departure_at=back["departure_at"])
    return row


def complex_offer():
    row=round_trip()
    s=row["legs"][0]["segments"][0]
    s["to"]="Казань, KZN"
    s["conditions"]={"baggage":{"pieces":0}}
    s["connection"]={"self_transfer":True,"layover_min":90}
    second=segment("Казань, KZN","Сочи, AER",DAY+"T13:30:00+03:00",
                   DAY+"T15:30:00+03:00","DP-SECOND")
    second["conditions"]={"baggage":{"pieces":1,"kg":20}}
    row["legs"][0]["segments"].append(second)
    row["legs"][0]["duration_min"]=330
    row["checkout_ref"]["is_multi_pnr"]=True
    return row


def test_direct_real_provider_shape():
    row=offer()
    raw=to_flight_card(row,CTX)
    v=build_view(raw)
    assert v.price=="3\u00a0689,97"
    assert v.pax_total=="3 пассажира"
    assert v.cabin.value=="Эконом"
    assert v.directions[0].first.iata=="SVO"
    assert v.directions[0].first.terminal=="D"
    assert v.directions[0].first.airport=="Шереметьево"
    assert v.baggage.state=="no" and v.carry_on.value=="10 кг"
    html=flight_card_html(row,CTX)
    assert "NEVER_RENDER" not in html and "never@example.invalid" not in html and "not-visible" not in html


def test_return_group_and_different_segment_conditions():
    row=complex_offer()
    raw=to_flight_card(row,CTX)
    v=build_view(raw)
    assert v.mode=="compact" and len(v.directions)==2
    assert v.directions[1].first.iata=="AER"
    assert v.has_self_transfer and v.directions[0].connections[0].layover=="1 ч 30 мин"
    assert v.baggage.state=="mixed"
    detailed=flight_card_html(row,CTX,"detailed")
    assert "DP-SECOND" in detailed and "DP-BACK" in detailed and "20 кг" in detailed
    assert "Самостоятельная пересадка" in detailed
    saved=_display_offer(row)
    assert build_view(to_flight_card(saved,CTX)).fingerprint()==v.fingerprint()


def test_unknown_transfer_boundary_and_unverified_party():
    row=complex_offer()
    del row["legs"][0]["segments"][0]["connection"]
    raw=to_flight_card(row,CTX)
    assert not build_view(raw).has_self_transfer
    html=flight_card_html(row,CTX)
    assert "Конкретный участок не указан поставщиком" in html
    assert build_view(raw).directions[0].connections[0].layover == "1 ч 30 мин"
    row["checkout_ref"]["passengers_child"]=0
    with pytest.raises(ValueError):
        to_flight_card(row,CTX)


@pytest.mark.parametrize("value",[True,float("nan"),float("inf"),-1,None])
def test_bad_prices_fail_closed(value):
    row=offer()
    row["price"]["amount"]=value
    with pytest.raises(ValueError):
        to_flight_card(row,CTX)


def test_missing_return_not_rendered_as_one_way():
    row=round_trip()
    row["legs"].pop()
    with pytest.raises(ValueError):
        to_flight_card(row,CTX)


def test_html_escape():
    row=offer()
    row["legs"][0]["segments"][0]["carrier"]="<script>alert(1)</script>"
    html=flight_card_html(row,CTX)
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_invalid_chronology_not_rendered():
    row=complex_offer()
    row["legs"][0]["segments"][1]["departure_at"]=DAY+"T11:00:00+03:00"
    with pytest.raises(ValueError,match="chronology"):
        to_flight_card(row,CTX)
    row=offer()
    row["legs"][0]["segments"][0]["arrival_at"]=DAY+"T09:00:00+03:00"
    with pytest.raises(ValueError,match="chronology"):
        to_flight_card(row,CTX)


def test_date_line_previous_local_day_and_signed_offset():
    row=offer()
    s=row["legs"][0]["segments"][0]
    s["departure_at"]=DAY+"T01:00:00+12:00"
    s["arrival_at"]="2027-01-09T18:00:00-10:00"
    v=build_view(to_flight_card(row,CTX))
    assert v.directions[0].last.offset==-1
    assert "<sup>-1</sup>" in flight_card_html(row,CTX,"compact")
    assert "<sup>-1</sup>" in flight_card_html(row,CTX,"detailed")
    row["legs"][0]["segments"].append(segment("Сочи, AER","Казань, KZN",
        "2027-01-09T20:00:00-10:00","2027-01-09T22:00:00-10:00","TEST-NEXT"))
    assert "-1 день" in flight_card_html(row,CTX,"detailed")


def test_unknown_segment_conditions_not_asserted_different():
    row=complex_offer()
    del row["legs"][0]["segments"][1]["conditions"]
    view=build_view(to_flight_card(row,CTX))
    assert view.baggage.value=="Данные по сегментам неполные"
    assert view.cabin.state=="unknown"
    row["legs"][0]["segments"][0]["service_class"]="BUSINESS"
    view=build_view(to_flight_card(row,CTX))
    assert view.cabin.value=="Данные по сегментам неполные"


def test_invalid_iata_and_structured_airport_roundtrip_archive():
    row=offer()
    row["legs"][0]["segments"][0]["from"]={"city_name":"Москва","name":"Шереметьево",
                                             "iata":"SVO","terminal":"D"}
    raw=to_flight_card(row,CTX)
    restored=to_flight_card(_display_offer(row),CTX)
    assert build_view(raw).fingerprint()==build_view(restored).fingerprint()
    row["legs"][0]["segments"][0]["from"]["iata"]="SVO-NOT-A-CODE"
    assert build_view(to_flight_card(row,CTX)).directions[0].first.iata==""


@pytest.mark.parametrize("price",[None,False,"invalid",float("inf"),float("nan"),-100])
def test_complex_text_fallback_bad_price(price):
    from bot.handlers.tutu import _format_complex_offer
    row=round_trip()
    row["price"]["amount"]=price
    assert "Цена не указана" in _format_complex_offer(row)


def test_invalid_baggage_conflict_and_huge_price():
    row=offer()
    row["variants"][0]["conditions"]["baggage"]={"included":True,"pieces":0}
    assert build_view(to_flight_card(row,CTX)).baggage.state=="unknown"
    row["price"]["amount"]=10**500
    with pytest.raises(ValueError):
        to_flight_card(row,CTX)


def test_split_ticket_legs_have_correct_stop_count_and_detail_toggle():
    from bot.handlers import tutu
    row=complex_offer()
    segments=row["legs"][0]["segments"]
    row["legs"]=[{"segments":[seg]} for seg in segments]+[row["legs"][1]]
    assert tutu._transfer_count(row)==1
    kb=tutu._carousel_keyboard("testkey",[row],0,"price")
    view_buttons=[b for line in kb.inline_keyboard for b in line if (b.callback_data or "").startswith("tutuview:")]
    assert len(view_buttons)==1 and view_buttons[0].text=="Подробнее"
    kb=tutu._carousel_keyboard("testkey",[row],0,"price",flight_mode="detailed")
    assert any(b.text=="Свернуть" for line in kb.inline_keyboard for b in line)
    row["checkout_ref"].pop("return_departure_at")
    row["checkout_ref"].pop("is_round_trip")
    row["legs"]=row["legs"][:2]
    assert tutu._transfer_count(row)==1
    row["checkout_ref"]["is_multi_pnr"]=False
    assert "Самостоятельная пересадка" in tutu._format_carousel_card(row,0,1,"price")
    row["legs"][0]["segments"][0].pop("connection")
    assert "Рейс с пересадкой" in tutu._format_carousel_card(row,0,1,"price")


def test_provider_decimal_string_and_checkout_departure_match():
    row=offer()
    row["price"]["amount"]="3689.97"
    assert build_view(to_flight_card(row,CTX)).price=="3\u00a0689,97"
    row["checkout_ref"]["departure_at"]=DAY+"T11:00:00+03:00"
    with pytest.raises(ValueError,match="Departure reference mismatch"):
        to_flight_card(row,CTX)
    row["checkout_ref"]["departure_at"]=DAY+"T10:00:00+03:00"
    assert to_flight_card(row,CTX)["price"]["amount"]==3689.97


def test_return_label_without_checkout_return_cannot_be_shown_as_one_way():
    from bot.handlers import tutu
    row=round_trip()
    row["checkout_ref"].pop("return_departure_at")
    row["checkout_ref"].pop("is_round_trip")
    with pytest.raises(ValueError,match="Missing return"):
        to_flight_card(row,CTX)
    assert tutu._transfer_count(row)==10**9


@pytest.mark.asyncio
async def test_carousel_prevents_overlapping_updates_and_releases_lock(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from bot.handlers import tutu
    message=SimpleNamespace(chat=SimpleNamespace(id=42),message_id=123)
    first=SimpleNamespace(message=message,answer=AsyncMock())
    second=SimpleNamespace(message=message,answer=AsyncMock())
    started,release=asyncio.Event(),asyncio.Event()
    calls=[]
    async def render(callback,key,index,sort,flight_mode=None):
        calls.append(index)
        started.set()
        await release.wait()
    monkeypatch.setattr(tutu,"_show_carousel_page_locked",render)
    task=asyncio.create_task(tutu._show_carousel_page(first,"testkey",0,"price"))
    await started.wait()
    try:
        await tutu._show_carousel_page(second,"testkey",1,"price")
        assert calls==[0]
        second.answer.assert_awaited_once()
    finally:
        release.set()
        await task
    await tutu._show_carousel_page(second,"testkey",1,"price")
    assert calls==[0,1]
    async def fail(*args,**kwargs):
        raise RuntimeError("synthetic render failure")
    monkeypatch.setattr(tutu,"_show_carousel_page_locked",fail)
    with pytest.raises(RuntimeError):
        await tutu._show_carousel_page(first,"testkey",0,"price")
    assert (42,123) not in tutu._active_carousel_updates


def test_split_leg_confirmation_summary_uses_full_outbound_destination():
    from bot.handlers import tutu
    row=complex_offer()
    segments=row["legs"][0]["segments"]
    row["legs"]=[{"segments":[seg]} for seg in segments]+[row["legs"][1]]
    row["checkout_ref"]["is_multi_pnr"]=False
    summary=tutu._booking_summary(row)
    assert summary["from"]=="Москва — Шереметьево (SVO), терм. D"
    assert summary["to"]=="Сочи, AER"
    assert summary["return_arrival_at"]==RETURN+"T12:00:00+03:00"
    assert summary["self_transfer"] is True


def test_archive_keeps_bag_flags_weight_and_original_booking_summary():
    from bot.handlers import tutu
    row=offer()
    row["variants"][0]["conditions"]={"baggage":{"included":True,"weight_kg":23},
        "carry_on":{"included":False},"exchangeable":True}
    row["booking_summary"]={**tutu._booking_summary(row),"search_origin":"MOW","search_destination":"AER"}
    saved=_display_offer(row)
    assert saved["booking_summary"]["search_origin"]=="MOW"
    assert saved["booking_summary"]["segments"]==row["booking_summary"]["segments"]
    assert build_view(to_flight_card(saved,CTX)).fingerprint()==build_view(to_flight_card(row,CTX)).fingerprint()
    text=tutu._format_baggage(row["variants"][0]["conditions"])
    assert "23 кг" in text and "1 мест." not in text and "без ручной клади" in text
    assert "без ручной клади" in tutu._format_baggage({"cabin_baggage":{"pieces":0}})
    assert "багаж не указан" in tutu._format_baggage({"baggage":{"pieces":0,"included":True}})


def test_wrong_day_and_return_offers_do_not_mix_with_requested_scope():
    from bot.handlers import tutu
    row=offer()
    assert tutu._matches_requested_dates(row,DAY)
    row["checkout_ref"]["departure_at"]=RETURN+"T10:00:00+03:00"
    assert not tutu._matches_requested_dates(row,DAY)
    row=round_trip()
    assert not tutu._matches_requested_dates(row,DAY)
    assert not tutu._matches_requested_dates(row,DAY,DAY)
    assert tutu._matches_requested_dates(row,DAY,RETURN)
    row["legs"][0]["segments"].extend(row["legs"][1]["segments"])
    row["legs"].pop()
    assert tutu._matches_requested_dates(row,DAY,RETURN)
    row["legs"][0]["segments"].pop()
    assert not tutu._matches_requested_dates(row,DAY,RETURN)
    assert not tutu._nearby_rows({"party":{"adults":1,"children":0,"infants":0},
        "departure_date":DAY,"return_date":RETURN,"nearby":[{"day":"2027-01-11","price":1500}]})


def test_malformed_return_fallback_does_not_invent_self_transfer():
    from bot.handlers import tutu
    row=round_trip()
    row["legs"][1]["segments"]=[None]
    assert not tutu._supports_saved_checkout(row)
    text=tutu._format_complex_offer(row)
    assert "Туда и обратно" in text and "неполные" in text
    assert "стыковка не защищена" not in text


def test_sort_does_not_crash_on_mixed_provider_date_types():
    from bot.handlers import tutu
    first=offer()
    second=deepcopy(first)
    first["departure_at"]=123
    second["departure_at"]=DAY+"T10:00:00+03:00"
    assert len(tutu._sort_offers([first,second],"price"))==2
    assert not tutu._matches_requested_dates(first,DAY)


@pytest.mark.asyncio
async def test_return_search_to_card_and_restored_checkout_keep_same_offer(monkeypatch,tmp_path):
    """Exercise the actual handler, persisted result and carousel, not just helpers."""
    from unittest.mock import AsyncMock
    from bot.handlers import tutu
    from bot.services import search_orchestrator,ticket_presentation
    from bot.services.discovery_archive import DiscoveryArchive
    from bot.services.tutu_mcp import SearchResultCache
    valid=round_trip()
    valid["offer_id"]="correct-return"
    wrong=deepcopy(valid)
    wrong["offer_id"]="wrong-party"
    wrong["checkout_ref"]["passengers_child"]=0
    wrong["price"]["amount"]=500
    one_way=offer()
    one_way["offer_id"]="wrong-direction"
    one_way["price"]["amount"]=200
    other_day=deepcopy(valid)
    other_day["offer_id"]="wrong-day"
    other_day["checkout_ref"]["departure_at"]=RETURN+"T10:00:00+03:00"
    other_day["price"]["amount"]=100
    archive=DiscoveryArchive(tmp_path/"results.sqlite3")
    cache=SearchResultCache()
    provider=AsyncMock(return_value={"offers":[wrong,one_way,other_day,valid],"meta":{"complete":True}})
    render=AsyncMock()
    checkout=AsyncMock(return_value=None)
    monkeypatch.setattr(search_orchestrator,"live_tickets",provider)
    monkeypatch.setattr(ticket_presentation,"show_ticket",render)
    monkeypatch.setattr(tutu,"_direct_booking_url",checkout)
    monkeypatch.setattr(tutu,"save_air_route_search",AsyncMock())
    monkeypatch.setattr(tutu,"discovery_archive",archive)
    monkeypatch.setattr(tutu,"tutu_search_cache",cache)
    message=SimpleNamespace(chat=SimpleNamespace(id=42,type="private"),
        from_user=SimpleNamespace(id=42),message_id=123,edit_text=AsyncMock())
    party={"adults":1,"children":1,"infants":1}
    assert await tutu._run_tutu_search(message,"MOW","AER",DAY,owner_id=42,
        progress_message=message,party=party,return_date=RETURN)
    provider.assert_awaited_once()
    assert provider.await_args.args[0].party==(1,1,1)
    assert provider.await_args.kwargs["return_date"]==RETURN
    selected=render.await_args.kwargs
    assert selected["row"]["offer_id"]=="correct-return"
    assert selected["ctx"].party==(1,1,1)
    assert selected["row"]["booking_summary"]["to"]=="Сочи, AER"
    assert selected["row"]["booking_summary"]["return_departure_at"]==RETURN+"T10:00:00+03:00"
    kb=selected["keyboard"]
    assert not any((b.callback_data or "").startswith("tutulist:") for line in kb.inline_keyboard for b in line)
    button=next(b for line in kb.inline_keyboard for b in line if (b.callback_data or "").startswith("tutubuychoice:"))
    key=button.callback_data.split(":")[1]
    cache.discard(key)
    saved=archive.get(key)
    assert saved["meta"]["party"]==party and saved["meta"]["return_date"]==RETURN
    assert len(saved["offers"])==1
    assert build_view(to_flight_card(saved["offers"][0],selected["ctx"])).fingerprint()==build_view(to_flight_card(valid,selected["ctx"])).fingerprint()
    message.reply_markup=tutu._tutu_list_card(key,saved,"price",0)[1]
    callback=SimpleNamespace(message=message,from_user=SimpleNamespace(id=42),
        data=f"tutupage:{key}:0:price",answer=AsyncMock())
    await tutu.cb_tutu_page(callback)
    assert render.await_count==2
    restored=render.await_args.kwargs
    assert restored["row"]["offer_id"]=="correct-return"
    assert restored["ctx"].party==(1,1,1)
    assert checkout.await_args.args[0]["checkout_ref"]==saved["offers"][0]["checkout_ref"]
    assert checkout.await_args.args[0]["booking_summary"]["return_departure_at"]==RETURN+"T10:00:00+03:00"

def test_connection_duration_includes_overnight_wait_and_defaults_to_compact():
    row=offer()
    group=row["legs"][0]["segments"]
    group[0]["to"]="Казань, KZN"
    group.append(segment("Казань, KZN","Сочи, AER",
                         "2027-01-11T09:00:00+03:00","2027-01-11T11:00:00+03:00","DP-NEXT"))
    row["legs"][0]["duration_min"]=240
    view=build_view(to_flight_card(row,CTX))
    assert view.mode=="compact"
    assert view.directions[0].duration=="25 ч"
    assert view.directions[0].connections[0].layover=="21 ч"


def test_departure_sort_and_three_short_sort_buttons():
    from bot.handlers import tutu
    first=offer()
    later=deepcopy(first)
    later["legs"][0]["segments"][0]["departure_at"]=DAY+"T18:00:00+03:00"
    later["price"]["amount"]=1000
    assert tutu._sort_offers([later,first],"time")==[first,later]
    markup=tutu._carousel_keyboard("testkey",[first,later],0,"time")
    row=next(row for row in markup.inline_keyboard if any((b.callback_data or "").startswith("tutusort:") for b in row))
    assert [b.text for b in row]==["Цена","Время","Пересадки"]
    assert row[1].style=="primary"

def test_preview_aspect_ratio_and_native_table():
    import struct
    from bot.services.ticket_presentation import preview_fits
    from bot.handlers import tutu
    def header(w,h):
        return b"\x89PNG\r\n\x1a\n" + struct.pack(">I",13) + b"IHDR" + struct.pack(">II",w,h)
    assert preview_fits(header(1200,1500))
    assert not preview_fits(header(1200,1501))
    assert not preview_fits(b"not png")
    rich=tutu._tutu_rich_list({"offers":[offer()],"meta":{"departure_date":DAY}},"time",0)
    blocks=rich.model_dump(exclude_none=True)["blocks"]
    assert blocks[1]["type"]=="table" and blocks[1]["is_compact"] is True
    assert blocks[1]["cells"][1][1]["text"]=="10:00"
    assert blocks[1]["cells"][1][2]["text"]=="12:00"
    kb=tutu._carousel_keyboard("testkey",[offer()],0,"price")
    assert not any(b.disabled is not None for row in kb.inline_keyboard for b in row)
    assert not any((b.callback_data or "").startswith("tutupage:") for row in kb.inline_keyboard for b in row)
    two=tutu._carousel_keyboard("testkey",[offer(),offer()],0,"price")
    assert two.inline_keyboard[1][0].disabled is not None and two.inline_keyboard[1][1].disabled is not None

def test_native_rich_details_keep_connections_and_fare():
    from bot.services.flight_card_integration import flight_card_rich
    rich=flight_card_rich(complex_offer(),CTX,detailed=True)
    blocks=rich.model_dump(exclude_none=True)["blocks"]
    details=[block for block in blocks if block["type"]=="details"]
    assert len(details)==3 and all(block["is_open"] is True for block in details)
    serialized=rich.model_dump_json()
    assert "DP-SECOND" in serialized and "DP-BACK" in serialized and "1 ч 30 мин" in serialized
    assert "NEVER_RENDER" not in serialized and "not-visible" not in serialized

@pytest.mark.asyncio
async def test_rich_edit_does_not_inherit_html_and_requires_confirmed_response():
    from unittest.mock import AsyncMock
    from bot.services.ticket_presentation import replace_rich
    from bot.services.flight_card_integration import flight_card_rich
    rich=flight_card_rich(offer(),CTX)
    msg=SimpleNamespace(photo=None,edit_text=AsyncMock(return_value=SimpleNamespace(rich_message=None)))
    assert not await replace_rich(msg,rich,None)
    assert msg.edit_text.await_args.kwargs["parse_mode"] is None
    msg.edit_text.return_value=SimpleNamespace(rich_message=rich)
    assert await replace_rich(msg,rich,None)


def test_native_table_preserves_exact_price_and_roundtrip_scope():
    from bot.handlers import tutu
    rich=tutu._tutu_rich_list({"offers":[round_trip()],"meta":{"departure_date":DAY,"return_date":RETURN}},"time",0)
    blocks=rich.model_dump(exclude_none=True)["blocks"]
    assert blocks[1]["cells"][1][4]["text"]=="3\u00a0689,97"
    assert "обратно" in blocks[0]["text"]
    assert any("за весь маршрут" in b.get("text","") for b in blocks if b["type"]=="paragraph")
    from bot.utils.formatters import format_time
    assert format_time(123)==""

@pytest.mark.asyncio
async def test_photo_to_rich_returns_new_message_only_after_confirmation():
    from unittest.mock import AsyncMock
    from bot.services.ticket_presentation import replace_rich
    from bot.services.flight_card_integration import flight_card_rich
    rich=flight_card_rich(offer(),CTX,context_note="Соседние даты — ориентировочные цены Aviasales.")
    new=SimpleNamespace(message_id=7,rich_message=rich)
    old=SimpleNamespace(message_id=3,photo=[object()],answer_rich_message=AsyncMock(return_value=new),delete=AsyncMock())
    assert await replace_rich(old,rich,None) is new
    old.delete.assert_awaited_once()
    assert "Соседние даты" in rich.model_dump_json()


def test_fallback_datetime_is_safe_and_table_does_not_round_price():
    from bot.handlers import tutu
    assert tutu._format_datetime("<b>invalid</b>")=="—"
    assert tutu._format_datetime(123)=="—"
    text,_=tutu._tutu_list_card("testkey",{"offers":[offer()],"meta":{"departure_date":DAY}},"time",0)
    assert "3\u00a0689,97 ₽" in text

@pytest.mark.asyncio
async def test_tutu_direct_search_never_shows_connecting_offer(monkeypatch):
    from unittest.mock import AsyncMock
    from bot.handlers import tutu
    from bot.services import search_orchestrator
    row=offer()
    row["legs"][0]["segments"].append(segment("Сочи, AER","Казань, KZN",DAY+"T13:00:00+03:00",DAY+"T14:00:00+03:00","DP-NEXT"))
    provider=AsyncMock(return_value={"offers":[row],"meta":{"complete":True}})
    monkeypatch.setattr(search_orchestrator,"live_tickets",provider)
    message=SimpleNamespace(chat=SimpleNamespace(id=42,type="private"),from_user=SimpleNamespace(id=42),edit_text=AsyncMock())
    assert not await tutu._run_tutu_search(message,"MOW","AER",DAY,owner_id=42,progress_message=message,
                                          party={"adults":1,"children":1,"infants":1},direct_only=True)
    provider.assert_awaited_once()


@pytest.mark.asyncio
async def test_empty_avia_search_offers_combined_only_to_single_adult(monkeypatch):
    from unittest.mock import AsyncMock
    from bot.handlers import tutu
    from bot.services import search_orchestrator
    monkeypatch.setattr(search_orchestrator,"live_tickets",AsyncMock(return_value={"offers":[],"meta":{"complete":True}}))
    message=SimpleNamespace(chat=SimpleNamespace(id=42,type="private"),from_user=SimpleNamespace(id=42),edit_text=AsyncMock())
    assert await tutu._run_tutu_search(message,"MOW","AER",DAY,owner_id=42,progress_message=message)
    keyboard=message.edit_text.await_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][0].callback_data.startswith("mixfind:")
    assert not await tutu._run_tutu_search(message,"MOW","AER",DAY,owner_id=42,progress_message=message,direct_only=True)
    assert not await tutu._run_tutu_search(message,"MOW","AER",DAY,owner_id=42,progress_message=message,party={"adults":2,"children":0,"infants":0})
