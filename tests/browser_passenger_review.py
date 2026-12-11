"""Exercise the actual passenger Mini App with synthetic responses; no provider calls."""
from pathlib import Path
import json

from playwright.sync_api import sync_playwright, expect

ROOT=Path(__file__).resolve().parents[1]
DEPARTURE="2027-01-10T10:00:00+03:00"
ARRIVAL="2027-01-10T13:00:00+03:00"


def main():
    summary={"product":"rail","from":"Москва","to":"Тверь","service":"TEST",
             "departure_at":DEPARTURE,"arrival_at":ARRIVAL,"car_number":"5",
             "seat_numbers":["12"],"fare_family":"REFUNDABLE","price_amount":"1000",
             "price_currency":"RUB","price_preliminary":True}
    profiles=[{"id":key,"person_id":key,"name":name,"birth_year":year,
               "document": "••••0001","document_type":doc,
               "single_booking_supported":key!="baby","avia_ready":False,
               "email":"t•••@example.invalid","phone":"••••0001"}
              for key,name,year,doc in [
                  ("primary","Первый","1990","RUSSIAN_PASSPORT"),
                  ("second","Второй","1992","RUSSIAN_PASSPORT"),
                  ("baby","Малыш","2024","BIRTH_CERTIFICATE")]]
    ctx={"purpose":"booking","booking_state":"DRAFT","has_profile":True,
         "profiles":profiles,"profile_version":1,"offer_summary":summary}
    requests=[]
    errors=[]
    def route_handler(route):
        path=route.request.url.split("https://miniapp.test",1)[-1]
        if path=="/":
            return route.fulfill(status=200,content_type="text/html",body=(ROOT/"bot/templates/passenger_profile.html").read_text())
        if path=="/assets/app.js":
            return route.fulfill(status=200,content_type="application/javascript",body=(ROOT/"bot/static/passenger_profile.js").read_text())
        if path=="/assets/app.css":
            return route.fulfill(status=200,content_type="text/css",body=(ROOT/"bot/static/passenger_profile.css").read_text())
        if path=="/assets/telegram-web-app.js":
            return route.fulfill(status=200,content_type="application/javascript",body="")
        if path=="/api/session/csrf":
            data={"csrf":"synthetic"}
        elif path=="/api/context":
            data=ctx
        elif path=="/api/booking/site-link":
            data={"self_transfer":True,"parts":[{"url":"https://www.tutu.ru/synthetic-1","label":"Билет 1 из 2"},
                {"url":"https://www.tutu.ru/synthetic-2","label":"Билет 2 из 2"}]}
        elif path=="/api/booking/prepare":
            body=route.request.post_data_json
            requests.append(("prepare",body))
            reviews=[]
            for i,key in enumerate(body["profile_ids"]):
                profile=next(p for p in profiles if p["id"]==key)
                reviews.append({"first_name":profile["name"],"last_name":"ТЕСТ",
                    "birthday":profile["birth_year"]+"-01-01","sex":"MALE",
                    "document_type":profile["document_type"],"document_number":"SYNTHETIC",
                    "email":"synthetic@example.invalid","phone":"+70000000000",
                    "buyer":i==0,"seat_number":"12" if i==0 else None,
                    "voyager_type":"ADULT" if i==0 else "CHILD" if summary["product"] in ("bus","avia") else "INFANT",
                    **({"age_on_departure":3 if key=="baby" else 36} if summary["product"]=="bus" else
                       {"seat_price":"1000" if i==0 else "0"})})
            data={"confirmation_token":"synthetic-token","review":reviews[0],"reviews":reviews,
                  "offer_summary":{**summary,"price_basis":"selected_passengers"}}
        elif path=="/api/booking/confirm":
            body=route.request.post_data_json
            requests.append(("confirm",body))
            data={"ok":True,"pay_url":"https://www.tutu.ru/synthetic"}
        else:
            return route.abort()
        route.fulfill(status=200,content_type="application/json",body=json.dumps(data,ensure_ascii=False))
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            page=browser.new_page(viewport={"width":390,"height":844},timezone_id="Europe/Berlin")
            page.on("pageerror",lambda e: errors.append(str(e)))
            page.route("**/*",route_handler)
            page.goto("https://miniapp.test/")
            expect(page.locator("#bookingConsent")).to_be_enabled()
            expect(page.locator("#tripSummary")).to_contain_text("10:00 UTC+03:00")
            page.locator("#railInfant").check()
            selectors=page.locator("#groupPassengers select")
            expect(selectors).to_have_count(2)
            selectors.nth(0).select_option("second")
            selectors.nth(1).select_option("baby")
            page.locator("#railInfant").uncheck()
            expect(page.locator("#bookingProfile")).to_have_value("second")
            expect(page.locator("#bookingBtn")).to_be_disabled()
            page.locator("#railInfant").check()
            expect(selectors.nth(0)).to_have_value("second")
            selectors.nth(1).select_option("baby")
            page.locator("#reviewProfile").click()
            expect(page.locator("#passengerSummary")).to_contain_text("Бесплатный билет без отдельного места")
            expect(page.locator("#bookingConsent")).to_be_enabled()
            page.locator("#bookingConsent").check()
            page.locator("#bookingBtn").click()
            expect(page.locator("#payLink")).to_be_visible()
            prepare=[b for kind,b in requests if kind=="prepare"][-1]
            confirm=[b for kind,b in requests if kind=="confirm"]
            assert len(confirm)==1
            assert prepare["rail_infant"] is True and confirm[0]["rail_infant"] is True
            assert prepare["profile_ids"]==confirm[0]["profile_ids"]==["second","baby"]
            assert confirm[0]["confirmation_token"]=="synthetic-token"
            assert not errors,errors
            print("PASS: actual Mini App infant selection, document persistence, local time and confirmation payload")
            summary.clear()
            summary.update({"product":"avia","from":"Москва (SVO)","to":"Сочи, AER",
                "departure_at":DEPARTURE,"arrival_at":ARRIVAL,
                "return_departure_at":"2027-01-17T10:00:00+03:00",
                "return_arrival_at":"2027-01-17T13:00:00+03:00",
                "self_transfer":True,"domestic_ru":True,"passenger_count":2,
                "passengers_full":1,"passengers_child":1,"passengers_infant":0,
                "service_class":"Y","price_amount":"7000","price_currency":"RUB",
                "segments":[{"from":"Москва (SVO)","to":"Сочи, AER","flight":"TEST-1",
                    "departure_at":DEPARTURE,"arrival_at":ARRIVAL,"baggage":"багаж: до 23 кг","fare_conditions":{"refundable":False,"changeable":True}},
                    {"from":"Сочи, AER","to":"Москва (SVO)","flight":"TEST-2",
                    "departure_at":"2027-01-17T10:00:00+03:00","arrival_at":"2027-01-17T13:00:00+03:00"}]})
            page.reload()
            expect(page.locator("#birthCitizenshipField")).to_be_visible()
            expect(page.locator("#tripSummary")).to_contain_text("Самостоятельная пересадка")
            expect(page.locator("#tripSummary")).to_contain_text("TEST-2")
            expect(page.locator("#tripSummary")).to_contain_text("23 кг")
            expect(page.locator("#tripSummary")).to_contain_text("Возврат сегмента")
            expect(page.locator("#tripSummary")).to_contain_text("Запрещён")
            expect(page.locator("#tripSummary")).to_contain_text("17.01.2027 13:00 UTC+03:00")
            page.locator("#ordinaryCheckout").click()
            expect(page.locator("#ordinaryParts a")).to_have_count(2)
            expect(page.locator("#ordinaryLink")).to_be_hidden()
            expect(page.locator("#bookingStatus")).to_contain_text("Стыковка не защищена")

            selectors=page.locator("#groupPassengers select")
            expect(selectors).to_have_count(2)
            selectors.nth(0).select_option("primary")
            selectors.nth(1).select_option("baby")
            page.locator("#birthCitizenship").check()
            page.locator("#reviewProfile").click()
            expect(page.locator("#bookingConsent")).to_be_enabled()
            page.locator("#birthCitizenship").uncheck()
            expect(page.locator("#bookingBtn")).to_be_disabled()
            page.locator("#birthCitizenship").check()
            page.locator("#reviewProfile").click()
            expect(page.locator("#bookingConsent")).to_be_enabled()
            page.locator("#bookingConsent").check()
            page.locator("#bookingBtn").click()
            expect(page.locator("#payLink")).to_be_visible()
            prepare=[b for kind,b in requests if kind=="prepare"][-1]
            confirm=[b for kind,b in requests if kind=="confirm"][-1]
            assert prepare["birth_citizenship_confirmed"] is True and confirm["birth_citizenship_confirmed"] is True
            assert prepare["profile_ids"]==confirm["profile_ids"]==["primary","baby"]
            assert not confirm["rail_infant"]
            assert not errors,errors
            print("PASS: aviation family document confirmation, return and self-transfer review")
            summary.clear()
            summary.update({"product":"bus","from":"Москва","to":"Тула","service":"TEST",
                "carrier":"TEST","departure_at":DEPARTURE,"arrival_at":ARRIVAL,
                "passenger_count":2,"passengers_adult":1,"passengers_child":1,
                "child_fare_requires_confirmation":True,"price_amount":"2400",
                "price_currency":"RUB","price_preliminary":True})
            page.reload()
            expect(page.locator("#busChildFareField")).to_be_visible()
            expect(page.locator("#railInfantField")).to_be_hidden()
            expect(page.locator("#tripSummary")).to_contain_text("1 взрослых · 1 детских с местом")
            selectors=page.locator("#groupPassengers select")
            expect(selectors).to_have_count(2)
            expect(page.locator("#groupPassengers")).to_contain_text("Взрослый 1")
            expect(page.locator("#groupPassengers")).to_contain_text("Ребёнок 1")
            selectors.nth(0).select_option("primary")
            selectors.nth(1).select_option("baby")
            previous_count=len(requests)
            page.locator("#reviewProfile").click()
            expect(page.locator("#bookingStatus")).to_contain_text("условия детского тарифа")
            assert len(requests)==previous_count
            page.locator("#busChildFare").check()
            page.locator("#reviewProfile").click()
            expect(page.locator("#passengerSummary")).to_contain_text("Детский с местом")
            expect(page.locator("#passengerSummary")).to_contain_text("Возраст на дату поездки")
            expect(page.locator("#bookingConsent")).to_be_enabled()
            page.locator("#busChildFare").uncheck()
            expect(page.locator("#bookingBtn")).to_be_disabled()
            page.locator("#busChildFare").check()
            selectors.nth(0).select_option("second")
            expect(page.locator("#busChildFare")).not_to_be_checked()
            page.locator("#busChildFare").check()
            page.locator("#reviewProfile").click()
            expect(page.locator("#bookingConsent")).to_be_enabled()
            page.locator("#bookingConsent").check()
            page.locator("#bookingBtn").click()
            expect(page.locator("#payLink")).to_be_visible()
            prepare=[b for kind,b in requests if kind=="prepare"][-1]
            confirm=[b for kind,b in requests if kind=="confirm"][-1]
            assert prepare["bus_child_fare_confirmed"] is True and confirm["bus_child_fare_confirmed"] is True
            assert prepare["profile_ids"]==confirm["profile_ids"]==["second","baby"]
            assert not confirm["rail_infant"] and not confirm["birth_citizenship_confirmed"]
            assert not errors,errors
            print("PASS: bus family tariff slots, age display, consent invalidation and payment handoff")
        finally:
            browser.close()


if __name__=="__main__":
    main()
