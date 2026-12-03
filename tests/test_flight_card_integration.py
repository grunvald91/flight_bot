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
    assert build_view(raw).directions[0].connections[0].layover_known is False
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
