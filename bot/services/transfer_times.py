"""Node-specific reference times; estimates, not a live traffic or timetable API.

Source snapshots checked 2026-12-11. Public airport/operator references give
typical travel time between named terminals. Use only exact terminal labels
within the verified city. No reverse travel time or operating hours are
inferred from one-direction sources.
"""
import re

# (airport IATA, ground mode, exact normalized terminal) -> minutes, source
_AEROEXPRESS = {
    ("SVO","railway","белорусский вокзал"): (51,"https://sheremetyevo.aeroexpress.ru/vokzaly/belorusskiy/"),
    ("SVO","railway","казанский вокзал"): (59,"https://sheremetyevo.aeroexpress.ru/vokzaly/kazanskiy/"),
    ("SVO","railway","ленинградский вокзал"): (59,"https://sheremetyevo.aeroexpress.ru/vokzaly/leningradskiy/"),
    ("SVO","railway","курский вокзал"): (61,"https://sheremetyevo.aeroexpress.ru/vokzaly/kurskiy/"),
    ("SVO","railway","киевский вокзал"): (67,"https://sheremetyevo.aeroexpress.ru/vokzaly/kievskiy/"),
    ("SVO","railway","павелецкий вокзал"): (70,"https://sheremetyevo.aeroexpress.ru/vokzaly/paveletskiy/"),
    ("SVO","bus","северные ворота"): (54,"https://sheremetyevo.aeroexpress.ru/vokzaly/severnye-vorota/"),
    ("DME","railway","белорусский вокзал"): (67,"https://domodedovo.aeroexpress.ru/vokzaly/belorusskiy/"),
    ("DME","railway","казанский вокзал"): (69,"https://domodedovo.aeroexpress.ru/vokzaly/passazhirskaya-kazanskaya/"),
    ("DME","railway","ленинградский вокзал"): (68,"https://domodedovo.aeroexpress.ru/vokzaly/leningradskiy/"),
    ("DME","railway","киевский вокзал"): (68,"https://domodedovo.aeroexpress.ru/vokzaly/kievskiy/"),
    ("DME","railway","павелецкий вокзал"): (49,"https://domodedovo.aeroexpress.ru/vokzaly/paveletskiy/"),
    ("DME","bus","северные ворота"): (85,"https://domodedovo.aeroexpress.ru/vokzaly/severnye-vorota/"),
    ("DME","bus","котельники"): (88,"https://domodedovo.aeroexpress.ru/vokzaly/avtovokzal-kotelniki/"),
}

def _label(value):
    if isinstance(value,dict):
        value=value.get("name")
    if not isinstance(value,str):
        return ""
    return " ".join(value.casefold().replace("ё","е").split())

def _moscow_terminal(segment,mode,side):
    name=_label(segment.get(side))
    # Rail names from Tutu: "Москва — Белорусский вокзал (2000006)".
    name=re.sub(r"\s*\(\d+\)$","",name).strip()
    name=re.sub(r"^москва\s*[—–-]\s*","",name)
    if mode=="bus":
        name=re.sub(r"^(?:международный\s+)?автовокзал\s+","",name)
        name=name.strip(' «»"')
    return name

def _airport(segment,side):
    place=segment.get(side)
    if isinstance(place,dict):
        code=place.get("iata") or place.get("airport_iata")
        return code if isinstance(code,str) and re.fullmatch(r"[A-Z]{3}",code) else None
    if isinstance(place,str):
        if re.fullmatch(r"[A-Z]{3}",place):
            return place
        matches=re.findall(r"\(([A-Z]{3})\)|,\s*([A-Z]{3})(?=,|\s|$)",place)
        codes={a or b for a,b in matches}
        if len(codes)==1:
            return codes.pop()
    return None

def transfer_budget(hub,mode1,mode2,arrival_segment,departure_segment):
    """Minimum gap in minutes. Reference travel time does not include delay,
    baggage or waiting for transport. Unknown routes get additional margin.
    The baseline is a product rule, never an official carrier guarantee.
    """
    base=360 if mode1=="avia" else 300 if mode2=="avia" else 180
    reference=None
    # Deliberately use only the published direction (airport -> ground).
    if hub=="Москва" and mode1=="avia" and mode2 in ("railway","bus"):
        reference=_AEROEXPRESS.get((_airport(arrival_segment,"to"),mode2,
                                    _moscow_terminal(departure_segment,mode2,"from")))
    if hub=="Минск" and {mode1,mode2}=={"avia","bus"}:
        airport=_airport(arrival_segment,"to") if mode1=="avia" else _airport(departure_segment,"from")
        ground=departure_segment if mode1=="avia" else arrival_segment
        terminal=_label(ground.get("from" if mode1=="avia" else "to"))
        terminal=terminal.replace("«","").replace("»","").replace('"',"")
        # Minsk Airport publishes the connection in both directions.
        if airport=="MSQ" and terminal in {"автовокзал центральный","минск — автовокзал центральный"}:
            reference=(60,"https://minskairport.com/transportation/")
    if hub=="Казань" and mode1=="railway" and mode2=="avia":
        # The city tourism portal identifies Kazan-1 and the station code
        # in its official timetable link; do not confuse Kazan-2 with Kazan-1.
        terminal=_label(arrival_segment.get("to"))
        if re.search(r"\(2060500\)$",terminal) and _airport(departure_segment,"from")=="KZN":
            reference=(30,"https://go.kzn.ru/reminder")
    if reference:
        minutes,source=reference
        # Four hours after a flight for delay, baggage and onward boarding,
        # or three hours before a flight for onward airport procedures, plus
        # a separate hour for local transport intervals and terminal movement.
        reserve=(240 if mode1=="avia" else 180)+60
        return {"minutes":minutes,"minimum":max(base,reserve+minutes),
                "source":source,"kind":"reference"}
    # No exact transfer estimate: reserve an extra hour and disclose the gap.
    return {"minutes":None,"minimum":base+60,"source":None,"kind":"unverified"}


# Public transport nodes, not airfield/runway centroids. Only use a known
# terminal when the provider actually specifies it. Coordinates are reference
# map points (not guaranteed entrances). Sources are kept beside the data.
# https://www.ozon.ru/travel/airports/sheremetyevo-svo/
# https://ru.wikiroutes.info/stops/8810 (linked Yandex panorama of stop B)
# https://yandex.com/maps/213/moscow/house/ploshchad_tverskaya_zastava_7/Z04Ycw9hSkAFQFtvfXt2d3RrZg==/inside/
# https://yandex.com/maps/1/moscow-and-moscow-oblast/house/aeroport_domodedovo_imeni_m_v_lomonosova_1a/Z04YfwdkSUwOQFtvfXhwd3hjZg==/
# https://ru.wikipedia.org/wiki/Киевский_вокзал
# https://ru.wikipedia.org/wiki/Павелецкий_вокзал
# https://czech-transport.com/index.php?id=198596
# https://intercars.ru/bus/avtovokzal/moscow/kotelniki
# https://en.wikipedia.org/wiki/Moscow_Kazansky_railway_station
# https://en.wikipedia.org/wiki/Moscow_Leningradsky_railway_station
# https://en.wikipedia.org/wiki/Moscow_Kursky_railway_station
# https://busget.ru/minsk-by/300e-nacionalnyj-aeroport-minsk-avtovokzal-centralnyj
_MAP_POINTS = {
    ("Москва","avia","SVO:B"): "55.9816621,37.4130607",
    ("Москва","avia","SVO:C"): "55.981317,37.410052",
    ("Москва","avia","SVO:D"): "55.962127,37.406313",
    ("Москва","avia","DME"): "55.416402,37.904099",
    ("Москва","railway","белорусский вокзал"): "55.776882,37.581352",
    ("Москва","railway","казанский вокзал"): "55.773333,37.656389",
    ("Москва","railway","ленинградский вокзал"): "55.776111,37.655278",
    ("Москва","railway","курский вокзал"): "55.757500,37.660556",
    ("Москва","railway","киевский вокзал"): "55.743333,37.567500",
    ("Москва","railway","павелецкий вокзал"): "55.729722,37.639722",
    ("Москва","bus","северные ворота"): "55.8775322,37.4813985",
    ("Москва","bus","котельники"): "55.6705,37.8599",
    ("Минск","avia","MSQ"): "53.8898,28.0321",
    ("Минск","bus","автовокзал центральный"): "53.8906,27.5547",
}
_AIRPORT_NAMES={"SVO":"Шереметьево","DME":"Домодедово","VKO":"Внуково","ZIA":"Жуковский",
                "MSQ":"Национальный аэропорт Минск","LED":"Пулково","KZN":"Аэропорт Казани"}
_CITY_FOR_AIRPORT={"SVO":"Москва","DME":"Москва","VKO":"Москва","ZIA":"Москва",
                   "MSQ":"Минск","LED":"Санкт-Петербург","KZN":"Казань"}
_HUB_CASE={"Москва":"Москве","Минск":"Минске","Санкт-Петербург":"Санкт-Петербурге","Казань":"Казани"}


def hub_heading(hub):
    return "Пересадка в "+_HUB_CASE[hub] if hub in _HUB_CASE else "Пересадка: "+str(hub)


def place_label(value):
    """Readable public label; strip only trailing numeric provider IDs."""
    if isinstance(value,dict):
        value=value.get("name") or value.get("station_name") or value.get("code") or value.get("iata")
    if not isinstance(value,str):
        return ""
    return re.sub(r"\s*\(\d+\)$","", " ".join(value.split())).strip()[:180]


def _transfer_node(hub,mode,segment,side):
    raw=place_label(segment.get(side))
    if mode=="avia":
        code=_airport(segment,side)
        if code and _CITY_FOR_AIRPORT.get(code)==hub:
            terminal_match=re.search(r"(?:терм\.?|терминал|terminal)\s*([A-ZА-Я0-9]{1,3})(?![A-ZА-Я0-9])",raw,re.I)
            terminal=terminal_match.group(1).upper().translate(str.maketrans("АВСЕ","ABCE")) if terminal_match else ""
            label=_AIRPORT_NAMES[code]+(f", терминал {terminal}" if terminal else "")
            key=code+":"+terminal if code=="SVO" and terminal else code
            return label,_MAP_POINTS.get((hub,mode,key))
    name=re.sub(r"^"+re.escape(str(hub))+r"\s*[—–-]\s*","",raw,flags=re.I)
    key=_label(name).replace("«","").replace("»","").replace('"',"")
    if hub=="Москва" and mode in ("railway","bus"):
        key=_moscow_terminal(segment,mode,side)
        if mode=="bus":
            key=re.sub(r"^автостанция\s+","",key).strip(' «»"')
    return name or raw,_MAP_POINTS.get((hub,mode,key))


def transfer_navigation(route):
    """Return labels and a public HTTPS link. No geocoder/API calls or PII.
    A full route is only prefilled when both map points are known.
    Otherwise link to the named next terminal, not a purported full route.
    """
    from urllib.parse import urlencode
    from bot.services.connection_planner import segments
    first,second=route["legs"]
    a,b=segments(first["offer"]),segments(second["offer"])
    if len(a)!=1 or len(b)!=1:
        return None
    hub=route["hub"]
    left,origin=_transfer_node(hub,first["mode"],a[0],"to")
    right,destination=_transfer_node(hub,second["mode"],b[0],"from")
    if not left or not right:
        return None
    if _label(right)==_label(hub):
        return {"from":left,"to":right,"url":None,"label":None,"full_route":False}
    if origin and destination:
        link="https://yandex.ru/maps/?"+urlencode({"mode":"routes","rtext":origin+"~"+destination,"rtt":"mt"})
        label="Как добраться · Яндекс Карты"
    else:
        # Keep search explicit rather than using a wrong airport/station pin.
        link="https://yandex.ru/maps/?"+urlencode({"text":str(hub)+", "+right})
        label="Следующий пункт на Яндекс Картах"
    return {"from":left,"to":right,"url":link,"label":label,"full_route":bool(origin and destination)}
