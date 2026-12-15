"""Private, read-only rail seat selector; cart link only after explicit seat/fare choice."""
import html
import logging
from datetime import datetime
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, BufferedInputFile, InputMediaPhoto
from bot.services.tutu_mcp import tutu_mcp, SearchResultCache
from bot.services.rail_seatmap import (seat_id, available_seats, full_car, nearby_groups,
                                       common_fares, load_car_plan, seatmap_html, CAR_TYPES, SEAT_TYPES, FARES)
from bot.services.ticket_images import ticket_images
from bot.services.ticket_presentation import replace_text, retire

logger=logging.getLogger(__name__)
router=Router()
sessions=SearchResultCache(ttl_seconds=900)
_active=set()
_opening=set()


def btn(label, action):
    return InlineKeyboardButton(text=label,callback_data=action)


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _owned(cb,key):
    s=sessions.get(key)
    msg=cb.message
    if not s or not msg or msg.chat.type!="private" or cb.from_user.id!=s["owner"] or msg.chat.id!=s["owner"]:
        return None
    if s.get("message_id")!=msg.message_id or s["ground_meta"].get("rail_session_key", key)!=key:
        return None
    try:
        departure=datetime.fromisoformat(s["details"]["departure_at"])
        if departure <= datetime.now(departure.tzinfo):
            return None
    except (ValueError,TypeError,KeyError):
        return None
    markup=msg.reply_markup
    if not markup or not any(b.callback_data==cb.data for row in markup.inline_keyboard for b in row):
        return None
    return s


def _header(s):
    ref=s["details"]
    return (f"<b>Поезд {html.escape(str(ref['train_number']))}</b> · {html.escape(str(ref['departure_at'])[:16].replace('T',' '))}\n"
            f"{html.escape(s['origin'])} → {html.escape(s['destination'])}\n"
            f"Взрослых мест: {s['count']}\n")


async def _show(cb,s,text,rows,diagram=None):
    msg=cb.message
    # A new opaque key for each screen prevents old button presses from toggling a different seat.
    old_key=s.get('key')
    next_key=sessions.put(s)
    for row in rows:
        for b in row:
            if b.callback_data and b.callback_data.startswith('rs:'):
                _,_,action,arg=b.callback_data.split(':',3)
                b.callback_data=f'rs:{next_key}:{action}:{arg}'
    markup=keyboard(rows)
    new=None
    if diagram:
        try:
            png=await ticket_images.render_html(diagram)
            if png and len(text.encode("utf-16-le"))//2<=950:
                photo=BufferedInputFile(png,"carriage.png")
                try:
                    await msg.edit_media(InputMediaPhoto(media=photo,caption=text,parse_mode="HTML"),reply_markup=markup)
                    new=msg
                except TelegramBadRequest as exc:
                    if "message is not modified" in str(exc).lower():
                        new=msg
                    elif not msg.photo:
                        new=await msg.answer_photo(photo,caption=text,parse_mode="HTML",reply_markup=markup)
                        await retire(msg)
                    else:
                        raise
        except Exception:
            logger.warning("Rail diagram unavailable; retaining seat list")
    if new is None:
        try:
            new=await replace_text(msg,text,reply_markup=markup,disable_web_page_preview=True)
        except Exception:
            sessions.discard(next_key)
            raise
    s["message_id"]=new.message_id
    s["key"]=next_key
    s["ground_meta"]["rail_session_key"]=next_key
    s["ground_meta"]["message_id"]=new.message_id
    if old_key:
        sessions.discard(old_key)


async def _cars(cb,key,s,page=0):
    cars=s["cars"]
    pages=max(1,(len(cars)+7)//8)
    page=max(0,min(page,pages-1))
    rows=[]
    for i,c in enumerate(cars[page*8:(page+1)*8],page*8):
        rows.append([btn(f"Вагон {c['number']} · {c['type']} · {c['free']} мест",f"rs:{key}:car:{i}")])
    if pages>1:
        rows.append([btn("‹",f"rs:{key}:cars:{page-1}" if page else "calnoop"),
                     btn(f"{page+1}/{pages}","calnoop"),
                     btn("›",f"rs:{key}:cars:{page+1}" if page+1<pages else "calnoop")])
    if 2<=s["count"]<=6:
        rows.append([btn("Найти места рядом",f"rs:{key}:near:0")])
    rows.append([btn("К выбранному поезду" if s["ground_meta"].get("selected_rail") else "К списку поездов",f"groundlist:{s['ground_key']}")])
    await _show(cb,s,_header(s)+"Выберите вагон. Данные на момент запроса.",rows)
    s["ground_meta"]["message_id"]=s["message_id"]


def rail_selection_refs(item):
    """Use only the provider references for this specific train, never synthesize them."""
    if not isinstance(item, dict):
        return None
    details, checkout = item.get("details_ref"), item.get("checkout_ref")
    declared = item.get("transport") or item.get("product_type")
    if declared and declared not in ("rail", "railway"):
        return None
    legs = item.get("legs") or []
    # A single car selection cannot cover a connecting itinerary.
    if legs and (not isinstance(legs, list) or len(legs)!=1 or not isinstance(legs[0],dict)
                 or not isinstance(legs[0].get("segments"),list) or len(legs[0]["segments"])!=1
                 or not isinstance(legs[0]["segments"][0],dict)):
        return None
    required = ("departure_station_code", "arrival_station_code", "departure_at", "train_number")
    if not isinstance(details, dict) or any(not details.get(k) for k in required):
        return None
    try:
        departure = datetime.fromisoformat(details["departure_at"])
        if departure <= datetime.now(departure.tzinfo):
            return None
        if item.get("departure_at") and datetime.fromisoformat(item["departure_at"]) != departure:
            return None
        if legs:
            segment = legs[0]["segments"][0]
            if segment.get("departure_at") and datetime.fromisoformat(segment["departure_at"]) != departure:
                return None
            for side, field in (("from","departure_geo_point_id"),("to","arrival_geo_point_id")):
                if segment.get(side+"_geo_point_id") and details.get(field) and str(segment[side+"_geo_point_id"])!=str(details[field]):
                    return None
        if isinstance(checkout, dict):
            if any(k in checkout and str(checkout[k]) != str(details[k]) for k in required):
                return None
            if any(checkout.get(k) and checkout[k] not in ("rail", "railway") for k in ("product_type","transport")):
                return None
            for k in ("departure_geo_point_id","arrival_geo_point_id","segment_hash"):
                if k in checkout and k in details and str(checkout[k]) != str(details[k]):
                    return None
        return details, checkout if isinstance(checkout, dict) else {}
    except (ValueError, TypeError, KeyError):
        return None


async def start_rail_selection(cb,ground_key,ground,index):
    scope=(cb.from_user.id,cb.message.chat.id,cb.message.message_id)
    meta=ground["meta"]
    if scope in _opening:
        await cb.answer("Получаю вагоны…")
        return
    if meta.get("rail_session_key") and sessions.get(meta["rail_session_key"]):
        await cb.answer("Выбор мест уже открыт.",show_alert=True)
        return
    _opening.add(scope)
    try:
        await _start_rail_selection(cb,ground_key,ground,index)
    finally:
        _opening.discard(scope)


async def _start_rail_selection(cb,ground_key,ground,index):
    item=ground["offers"][index]
    refs=rail_selection_refs(item)
    if not refs:
        await cb.answer("Для выбранного поезда нет подтверждённых данных мест. Оформите на сайте.",show_alert=True)
        return
    details, checkout = refs
    await cb.answer("Получаю вагоны…")
    raw=await tutu_mcp.get_rail_seatmap(details,task="summary")
    if raw.get("seatmap_status")!="ok":
        raise ValueError("Seat map unavailable")
    cars=[]
    for c in raw.get("cars") or []:
        if not isinstance(c,dict):
            continue
        n=seat_id(c.get("car_number"))
        free=c.get("available_seats")
        if n and type(free) is int and free>0:
            cars.append({"number":n,"type":CAR_TYPES.get(c.get("car_type"),"Другой тип"),"free":free})
    if not cars:
        await cb.message.answer("Туту не вернул доступные места. Проверьте поезд на сайте.")
        return
    meta=ground["meta"]
    party=meta.get("party") or {"adults":1,"children":0,"infants":0}
    s={"owner":cb.from_user.id,"ground_key":ground_key,"ground_meta":meta,"details":details,
       "checkout":checkout if isinstance(checkout,dict) else {},"cars":cars,"count":party["adults"],
       "origin":meta["origin"],"destination":meta["destination"],"message_id":cb.message.message_id,
       "selected":[],"car":None,"groups":[]}
    key=sessions.put(s)
    s["key"]=key
    try:
        await _cars(cb,key,s)
    except Exception:
        sessions.discard(key)
        raise


async def _load_car(s,number):
    raw=await tutu_mcp.get_rail_seatmap(s["details"],car_number=number,view="full")
    return full_car(raw,number)


async def _seats(cb,key,s,page=0):
    car=s["car"]
    seats=available_seats(car)
    # Stable order, with all available seats reachable via pages.
    nums=sorted(seats,key=lambda n:(not n.isdecimal(),int(n) if n.isdecimal() else n))
    pages=max(1,(len(nums)+11)//12)
    page=max(0,min(page,pages-1))
    selected=s["selected"]
    text=_header(s)+f"<b>Вагон {html.escape(str(car['car_number']))} · {CAR_TYPES.get(car.get('car_type'),'Тип уточняется')}</b>\n"
    text+=f"Выбрано {len(selected)}/{s['count']}: {html.escape(', '.join(selected) or '—')}\n"
    fares=common_fares(car,selected) if len(selected)==s["count"] else {}
    if fares:
        text+="Сумма до корзины; окончательная цена на Туту.\n"
    elif len(selected)==s["count"]:
        text+="Для этих мест тариф или гендерные условия требуют уточнения на сайте.\n"
    buttons=[btn(("✓ " if n in selected else "")+n+" · "+SEAT_TYPES.get(seats[n].get("type"),"место"),f"rs:{key}:seat:{nums.index(n)}") for n in nums[page*12:(page+1)*12]]
    rows=[buttons[i:i+2] for i in range(0,len(buttons),2)]
    if pages>1:
        rows.append([btn("‹",f"rs:{key}:page:{page-1}" if page else "calnoop"),btn(f"{page+1}/{pages}","calnoop"),btn("›",f"rs:{key}:page:{page+1}" if page+1<pages else "calnoop")])
    for fare,total in fares.items():
        rows.append([btn(f"{FARES[fare]} · ≈ {total:.2f} ₽",f"rs:{key}:fare:{fare}")])
    rows.append([btn("Другой вагон",f"rs:{key}:cars:0"),btn("Обновить места",f"rs:{key}:refresh:0")])
    try:
        diagram=seatmap_html(car,selected,plan_svg=await load_car_plan(car))
    except (ValueError,TypeError,KeyError):
        diagram=None
        text+="Геометрия недоступна; выберите номер в списке.\n"
    await _show(cb,s,text,rows,diagram)
    s["ground_meta"]["message_id"]=s["message_id"]


async def _groups(cb,key,s):
    raw=await tutu_mcp.get_rail_seatmap(s["details"],task="together",seats_together=s["count"])
    s["groups"]=nearby_groups(raw,s["count"])
    rows=[]
    for i,g in enumerate(s["groups"]):
        rows.append([btn(f"Вагон {g['car']} · {', '.join(g['seats'])}",f"rs:{key}:group:{i}")])
    rows.append([btn("Выбрать вагон",f"rs:{key}:cars:0")])
    text=_header(s)+("Места в одном отделении или блоке. Для сидячих вагонов возможен проход между местами." if s["groups"] else "Туту не вернул группу нужного размера в одном отделении. Выберите места отдельно.")
    await _show(cb,s,text,rows)
    s["ground_meta"]["message_id"]=s["message_id"]


async def _confirm(cb,key,s,fare):
    car=s["car"]
    selected=s["selected"]
    totals=common_fares(car,selected)
    if len(selected)!=s["count"] or fare not in totals:
        raise ValueError("Fare unavailable")
    s["fare"]=fare
    s["confirmed_price"]=totals[fare]
    text=_header(s)+f"<b>Проверьте выбор</b>\nВагон {html.escape(str(car['car_number']))}\nМеста: {html.escape(', '.join(selected))}\n{FARES[fare]}\nОриентировочно {totals[fare]:.2f} ₽ за выбранные взрослые места.\nИтоговая цена в корзине. Бронь и оплата ещё не выполнены."
    rows=[]
    launch_failed=False
    if 1<=s["count"]<=9:
        try:
            from bot.services.ground_booking import rail_payload
            from bot.services.passenger_profile_store import create_web_launch
            from bot.config import PASSENGER_WEBAPP_URL
            from aiogram.types import WebAppInfo
            from urllib.parse import quote
            payload=rail_payload(s)
        except (ValueError,TypeError,KeyError,AttributeError):
            text+="\nОформление с профилем для этого предложения недоступно."
        else:
            try:
                token=await create_web_launch(s["owner"],"booking",payload=payload)
                rows.append([InlineKeyboardButton(text="Оформить с профилем",web_app=WebAppInfo(url=f"{PASSENGER_WEBAPP_URL}/#token={quote(token,safe='')}"))])
            except Exception:
                launch_failed=True
                logger.warning("Rail profile launch unavailable; details suppressed")
                text+="\nНе удалось открыть защищённую форму. Проверьте предыдущий заказ или повторите попытку."
    if not launch_failed:
        rows.append([btn("Подтвердить места и открыть Туту",f"rs:{key}:confirm:0")])
    rows.append([btn("Изменить места",f"rs:{key}:page:0")])
    await _show(cb,s,text,rows)
    s["ground_meta"]["message_id"]=s["message_id"]


async def _checkout(cb,key,s):
    from bot.handlers.travel import _ground_url
    car=await _load_car(s,str(s["car"]["car_number"]))
    selected=s["selected"]
    fare=s.get("fare")
    totals=common_fares(car,selected)
    if len(selected)!=s["count"] or fare not in totals or totals[fare]!=s.get("confirmed_price"):
        s["car"]=car
        s["selected"]=[n for n in selected if n in available_seats(car)]
        await _seats(cb,key,s)
        await cb.message.answer("Доступность, цена или тариф изменились. Проверьте выбор заново.")
        return
    ref=s["checkout"]
    if not all(ref.get(k) for k in ("segment_hash","offer_hash")):
        await cb.message.answer("Туту не вернул данные для передачи выбранных мест. Вернитесь к списку поездов и откройте оформление на сайте.")
        return
    result=await tutu_mcp.create_checkout_link({**ref,"car_number":str(car["car_number"]),
                                               "seat_numbers":selected,"fare_type":fare})
    url=_ground_url(result.get("checkout_url"))
    search=_ground_url(result.get("search_results_url"))
    if result.get("kind")=="search_redirect" or (url and url==search):
        search=search or url
        if search:
            await cb.message.answer("Туту вернул только результаты поиска. Места не подтверждены.",
                reply_markup=keyboard([[InlineKeyboardButton(text="Открыть результаты поиска",url=search)]]))
        else:
            await cb.message.answer("Не удалось получить ссылку оформления. Места не подтверждены.")
        return
    if not url:
        await cb.message.answer("Не удалось получить ссылку. Выбранные места не забронированы.")
        return
    await _show(cb,s,_header(s)+f"Запрошены вагон {html.escape(str(car['car_number']))}, места {html.escape(', '.join(selected))}.\nПроверьте, что Туту сохранил выбор и тариф. Оплата и ввод пассажиров — на сайте.",
                [[InlineKeyboardButton(text="Открыть оформление на Туту",url=url)],[btn("К выбору мест",f"rs:{key}:page:0")]])
    s["ground_meta"]["message_id"]=s["message_id"]
    from bot.services.purchase_followup import from_callback
    await from_callback(cb,"rail",{"from":s["origin"],"to":s["destination"],"departure_at":ref["departure_at"],
        "arrival_at":s["details"].get("arrival_at"),"service":ref["train_number"],"car_number":str(car["car_number"]),"seat_numbers":selected})


@router.callback_query(F.data.startswith("rs:"))
async def rail_action(cb):
    parts=(cb.data or "").split(":")
    if len(parts)!=4:
        await cb.answer("Кнопка устарела.",show_alert=True)
        return
    _,key,action,arg=parts
    s=_owned(cb,key)
    if not s:
        await cb.answer("Поиск недоступен. Повторите поиск.",show_alert=True)
        return
    if key in _active:
        await cb.answer("Обновляю места…")
        return
    _active.add(key)
    # Work on an independent selection until the replacement screen is published.
    s={**s,"selected":list(s["selected"])}
    try:
        await cb.answer()
        if action=="cars":
            await _cars(cb,key,s,int(arg))
        elif action=="car" and arg.isascii() and arg.isdecimal() and int(arg)<len(s["cars"]):
            s["car"]=await _load_car(s,s["cars"][int(arg)]["number"])
            s["selected"]=[]
            await _seats(cb,key,s)
        elif action=="near" and 2<=s["count"]<=6:
            await _groups(cb,key,s)
        elif action=="group" and arg.isascii() and arg.isdecimal() and int(arg)<len(s["groups"]):
            g=s["groups"][int(arg)]
            car=await _load_car(s,g["car"])
            s["car"]=car
            s["selected"]=[n for n in g["seats"] if n in available_seats(car)]
            await _seats(cb,key,s)
        elif action=="seat":
            nums=sorted(available_seats(s["car"]),key=lambda n:(not n.isdecimal(),int(n) if n.isdecimal() else n))
            i=int(arg)
            if not 0<=i<len(nums):
                raise ValueError("Seat unavailable")
            n=nums[i]
            if n in s["selected"]:
                s["selected"].remove(n)
            elif len(s["selected"])<s["count"]:
                s["selected"].append(n)
            await _seats(cb,key,s,i//12)
        elif action=="refresh":
            s["car"]=await _load_car(s,str(s["car"]["car_number"]))
            s["selected"]=[n for n in s["selected"] if n in available_seats(s["car"])]
            await _seats(cb,key,s)
        elif action=="page":
            await _seats(cb,key,s,int(arg))
        elif action=="fare":
            await _confirm(cb,key,s,arg)
        elif action=="confirm":
            await _checkout(cb,key,s)
    except Exception:
        logger.warning("Rail selection action unavailable")
        await cb.message.answer("Не удалось обновить места. Повторите действие или начните новый поиск.")
    finally:
        _active.discard(key)
