from copy import deepcopy

import pytest

from bot.services.assistant_rail import RailBeddingUnverified, RailSeatUnavailable, rail_seat_payload


def fixture():
    at = "2090-12-04T01:45:00+03:00"
    offer = {
        "checkout_ref": {
            "offer_hash": "example", "segment_hash": "example-segment", "train_number": "143Я",
            "departure_at": at, "departure_geo_point_id": 1, "arrival_geo_point_id": 2,
            "departure_station_code": "2000006", "arrival_station_code": "2000170",
            "ignore_me": "not a checkout parameter",
        },
        "legs": [{"from": "Москва", "to": "Смоленск", "departure_at": at,
                  "arrival_at": "2090-12-04T07:23:00+03:00", "segments": [{}]}],
    }
    car = {
        "car_number": "07", "amenities": [{"code": "BEDDING", "label": "Постельное бельё"}],
        "seats": [{"number": "14", "type": "UPPER", "gender": "NO_GENDER", "group_index": 2}],
        "seat_groups": [
            {"group_index": 2, "is_gender": False, "service_class": "3Б",
             "fares": [{"fare_type": "REFUNDABLE", "price": {"amount": 2112.98, "currency": "RUB"}}]},
        ],
    }
    return offer, {"seatmap_status": "ok", "cars": [car]}


def test_exact_wagon_and_seat_not_client_price_or_unverified_bedding():
    offer, chart = fixture()
    payload = rail_seat_payload(offer, chart, 7, 14, includes_bedding=False)
    assert payload["rail_offer"]["car_number"] == "07"
    assert payload["rail_offer"]["seat_numbers"] == ["14"]
    assert payload["rail_offer"]["fare_type"] == "REFUNDABLE"
    assert "ignore_me" not in payload["rail_offer"]
    assert payload["review"]["seat_price_amount"] == "2112.98"
    assert payload["review"]["bedding_status"] == "available_not_confirmed"


def test_amenity_does_not_confirm_paid_bedding():
    offer, chart = fixture()
    with pytest.raises(RailBeddingUnverified):
        rail_seat_payload(offer, chart, 7, 14, includes_bedding=True)


@pytest.mark.parametrize("change", ["sold", "wrong_car", "no_layout", "duplicate_seat", "missing_group",
                                    "gender", "discounted", "bad_price", "mismatching_date", "missing_ref"])
def test_unbookable_inputs_never_yield_a_checkout_reference(change):
    offer, chart = fixture()
    car = chart["cars"][0]
    group = car["seat_groups"][0]
    if change == "sold":
        car["seats"].clear()
    elif change == "wrong_car":
        car["car_number"] = "8"
    elif change == "no_layout":
        chart["seatmap_status"] = "no_layout_for_carrier"
    elif change == "duplicate_seat":
        car["seats"].append(deepcopy(car["seats"][0]))
    elif change == "missing_group":
        group["group_index"] = 7
    elif change == "gender":
        car["seats"][0]["gender"] = "FEMALE"
    elif change == "discounted":
        group["fares"][0]["discounted"] = True
    elif change == "bad_price":
        group["fares"][0]["price"]["amount"] = "NaN"
    elif change == "mismatching_date":
        offer["legs"][0]["departure_at"] = "2090-12-05T01:45:00+03:00"
    elif change == "missing_ref":
        del offer["checkout_ref"]["segment_hash"]
    with pytest.raises(RailSeatUnavailable):
        rail_seat_payload(offer, chart, 7, 14, includes_bedding=False)
