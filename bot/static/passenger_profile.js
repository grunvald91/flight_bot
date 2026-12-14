(() => {
  'use strict';
  let csrf = '';
  let context = null;
  let confirmationToken = '';
  let paymentUrl = '';
  let bookingInFlight = false;
  let profileBusy = false;
  let editingId = null;
  let documentFor = null;
  let confirmedProfileId = null;
  let confirmedProfileIds = null;
  let confirmedRailInfant = false;
  let confirmedBirthCitizenship = false;
  let confirmedBusChildFare = false;
  let editorRequest = 0;
  let reviewRequest = 0;
  let ordinaryUrl = '';
  let editorOpen = false;
  const tg = window.Telegram && window.Telegram.WebApp;
  const $ = id => document.getElementById(id);
  const setStatus = (id, text, kind='') => { const el=$(id); el.textContent=text; el.className='status '+kind; };

  const api = async (url, options={}) => {
    options.headers = Object.assign({'Content-Type':'application/json'}, options.headers || {});
    if (options.method && options.method !== 'GET' && url !== 'api/session/exchange') options.headers['X-CSRF-Token'] = csrf;
    const response = await fetch(url, options);
    let data = {};
    try { data = await response.json(); } catch (_) {}
    if (!response.ok) {
      const detail=data.detail;
      const error=new Error(typeof detail==='string'?detail:detail?.message || 'Ошибка защищённого сервиса');
      error.code=detail?.code;
      throw error;
    }
    return data;
  };

  // Keep the provider's local departure/arrival clock, not the phone's timezone.
  const fmtDate = value => {
    if (typeof value !== 'string') return '—';
    const match=value.match(/^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?(Z|[+-]\d{2}:\d{2})?)?$/);
    if (!match) return '—';
    const [,year,month,day,hour,minute,offset]=match;
    return day+'.'+month+'.'+year+(hour!==undefined?' '+hour+':'+minute+(offset?' UTC'+(offset==='Z'?'+00:00':offset):''):'');
  };
  const addLine = (box, label, value) => { const div=document.createElement('div'); const b=document.createElement('b'); b.textContent=label+': '; div.appendChild(b); div.appendChild(document.createTextNode(value ?? '—')); box.appendChild(div); };

  const documentLabel = type => ({RUSSIAN_PASSPORT:'Паспорт РФ',FOREIGN_PASSPORT:'Загранпаспорт',BELARUSIAN_PASSPORT:'Паспорт Беларуси',BIRTH_CERTIFICATE:'Свидетельство о рождении РФ'}[type] || 'Документ');
  function renderMasked(profile) {
    const box=$('maskedSummary'); box.textContent='';
    if (!profile) { $('existingCard').classList.add('hidden'); return; }
    addLine(box,'Пассажир',profile.name);
    addLine(box,'Год рождения',profile.birth_year);
    addLine(box,'Документ',documentLabel(profile.document_type)+' '+profile.document);
    if (Number.isInteger(profile.age_years)) addLine(box,'Возраст сейчас',String(profile.age_years)+' лет');
    addLine(box,'Действует до',profile.expires_at);
    addLine(box,'Email получателя билета',profile.email);
    addLine(box,'Телефон',profile.phone);
    $('existingCard').classList.remove('hidden');
    $('deleteBtn').classList.remove('hidden');
    $('profileHeading').textContent=editingId?'Изменить пассажира':'Добавить пассажира';
  }

  function syncExpiry() {
    const field=$('profileForm').elements.expires_at;
    const form=$('profileForm');
    const belarusian=form.elements.document_type.value==='BELARUSIAN_PASSPORT';
    const foreign=belarusian || form.elements.document_type.value==='FOREIGN_PASSPORT';
    const birth=form.elements.document_type.value==='BIRTH_CERTIFICATE';
    const alphabet=foreign?'латиницей':'на русском';
    $('firstNameLabel').textContent='Имя '+alphabet;
    $('lastNameLabel').textContent='Фамилия '+alphabet;
    $('middleNameLabel').textContent='Отчество '+alphabet+', если есть';
    const letters=foreign?'A-Za-z':'А-Яа-яЁё';
    for (const key of ['first_name','last_name','middle_name']) {
      const input=form.elements[key];
      input.pattern="["+letters+"]+(?:[ '\\-]["+letters+"]+)*";
      input.title='Укажите '+alphabet+' точно как в выбранном документе';
    }
    $('aviaNameFields').classList.toggle('hidden',foreign);
    for (const key of ['avia_first_name','avia_last_name','avia_middle_name']) {
      const input=form.elements[key];
      input.disabled=foreign;
      input.pattern="[A-Za-z]+(?:[ '\\-][A-Za-z]+)*";
    }
    field.required=foreign; field.disabled=!foreign;
    $('documentLabel').textContent=birth?'Серия и номер свидетельства о рождении РФ':belarusian?'Номер паспорта Беларуси':foreign?'Номер загранпаспорта':'Серия и номер паспорта РФ (10 цифр)';
    const number=$('profileForm').elements.document_number;
    number.inputMode=foreign||birth?'text':'numeric';
    number.placeholder=birth?'II-МЮ-123456':foreign?'':'10 цифр';
    $('birthCertificateHint').classList.toggle('hidden',!birth);
    $('expiryField').classList.toggle('hidden',!foreign);
    if (!foreign) field.value='';
  }

  function resetEditor() {
    editorRequest++; editingId=null; documentFor=null; $('profileForm').reset(); syncExpiry();
    $('profileHeading').textContent='Добавить пассажира';
  }

  function birthCitizenship() { return context?.offer_summary?.product==='avia' && context.offer_summary.domestic_ru===true && $('birthCitizenship').checked; }
  function familyBus() { return context?.offer_summary?.product==='bus' && context.offer_summary.child_fare_requires_confirmation===true; }
  function busChildFare() { return familyBus() && $('busChildFare').checked; }
  function railInfant() { return context?.offer_summary?.product==='rail' && $('railInfant').checked; }
  function groupCount() {
    const summary=context?.offer_summary;
    return summary?.product==='rail'?((summary.seat_numbers?.length||1)+(railInfant()?1:0)):
      ['bus','avia'].includes(summary?.product)?(summary.passenger_count||1):1;
  }
  function selectedBookingIds() {
    return groupCount()>1?Array.from($('groupPassengers').querySelectorAll('select'),s=>s.value):[$('bookingProfile').value];
  }
  function renderGroupSelectors() {
    const box=$('groupPassengers');
    const supported=context?.purpose==='booking' && context?.offer_summary?.product==='rail' && (context.offer_summary.seat_numbers?.length||0)<9;
    $('railInfantField').classList.toggle('hidden',!supported);
    $('birthCitizenshipField').classList.toggle('hidden',!(context?.purpose==='booking' && context?.offer_summary?.product==='avia' && context.offer_summary.domestic_ru===true));
    if (!supported) $('railInfant').checked=false;
    $('busChildFareField').classList.toggle('hidden',!(context?.purpose==='booking' && familyBus()));
    $('busChildFare').checked=false;
    const count=groupCount();
    const previous=Array.from(box.querySelectorAll('select'),s=>s.value);
    box.textContent='';
    box.classList.toggle('hidden',count<=1);
    if (count<=1) {
      if (previous[0] && Array.from($('bookingProfile').options).some(o=>o.value===previous[0])) $('bookingProfile').value=previous[0];
      $('bookingProfileField').classList.toggle('hidden',(context?.profiles||[]).length<=1); return;
    }
    $('bookingProfileField').classList.add('hidden');
    const note=document.createElement('p'); note.className='muted';
    note.textContent=familyBus()?'Выберите документы по категориям тарифа. Первый взрослый — получатель билетов. Каждому ребёнку требуется отдельное место.':'Выберите отдельный документ каждого пассажира. Первый пассажир — взрослый получатель билетов.';
    box.appendChild(note);
    for(let i=0;i<count;i++) {
      const label=document.createElement('label');
      label.textContent=context.offer_summary.product==='rail'?(i<context.offer_summary.seat_numbers.length?'Место '+context.offer_summary.seat_numbers[i]:'Ребёнок без отдельного места'):familyBus()?(i<context.offer_summary.passengers_adult?'Взрослый '+(i+1):'Ребёнок '+(i+1-context.offer_summary.passengers_adult)):'Пассажир '+(i+1);
      const select=$('bookingProfile').cloneNode(true);
      select.removeAttribute('id');
      select.disabled=false;
      const placeholder=document.createElement('option');
      placeholder.value=''; placeholder.textContent='Выберите документ';
      select.prepend(placeholder);
      const candidate=previous[i]||(i===0 && context.offer_summary.product==='rail' && context.offer_summary.seat_numbers.length===1?$('bookingProfile').value:'');
      select.value=Array.from(select.options).some(o=>o.value===candidate)?candidate:'';
      select.addEventListener('change',()=>{if(familyBus()) $('busChildFare').checked=false; invalidateConfirmation();});
      label.appendChild(select); box.appendChild(label);
    }
  }

  function renderProfiles(preferred) {
    const profiles=context.profiles || [];
    for (const id of ['profileSelect','bookingProfile']) {
      const select=$(id); const old=select.value;
      select.textContent='';
      const groups=new Map();
      for (const profile of profiles) {
        const person=profile.person_id || profile.id;
        if (!groups.has(person)) {
          const group=document.createElement('optgroup');
          group.label=profile.name+' · '+profile.birth_year;
          groups.set(person,group); select.appendChild(group);
        }
        const option=document.createElement('option');
        option.value=profile.id;
        option.textContent=profile.name+' · '+documentLabel(profile.document_type)+' · '+profile.document+(id==='bookingProfile' && profile.document_type==='BELARUSIAN_PASSPORT'?' · пока только сайт':id==='bookingProfile' && profile.single_booking_supported===false && context?.offer_summary?.product!=='rail' && !familyBus() && !(context?.offer_summary?.product==='avia' && groupCount()>1 && (profile.document_type!=='BIRTH_CERTIFICATE'||context.offer_summary.domestic_ru===true))?' · пока только сайт':id==='bookingProfile' && !['rail','bus'].includes(context?.offer_summary?.product) && profile.avia_ready===false?' · нужна латиница':'');
        groups.get(person).appendChild(option);
      }
      if (profiles.some(p=>p.id===preferred)) select.value=preferred;
      else if (profiles.some(p=>p.id===old)) select.value=old;
    }
    const selected=profiles.find(p=>p.id===$('profileSelect').value);
    renderMasked(selected);
    const count=new Set(profiles.map(p=>p.person_id||p.id)).size;
    $('peopleCount').textContent=String(count)+' / 9 пассажиров';
    $('addProfile').disabled=count>=9;
    $('removeProfile').disabled=profiles.length<2;
    $('reviewProfile').disabled=!profiles.length;
    $('bookingProfileField').classList.toggle('hidden',profiles.length<=1);
    $('deleteBtn').classList.toggle('hidden',!profiles.length);
    renderGroupSelectors();
  }

  function formData() {
    const form=$('profileForm');
    return {
      first_name:form.elements.first_name.value,
      last_name:form.elements.last_name.value,
      middle_name:form.elements.middle_name.value || null,
      ...(!form.elements.avia_first_name.disabled ? {
        avia_first_name:form.elements.avia_first_name.value || null,
        avia_last_name:form.elements.avia_last_name.value || null,
        avia_middle_name:form.elements.avia_middle_name.value || null
      } : {}),
      birthday:form.elements.birthday.value,
      sex:form.elements.sex.value,
      document_type:form.elements.document_type.value,
      document_number:form.elements.document_number.value,
      expires_at:form.elements.expires_at.value,
      email:form.elements.email.value,
      phone:form.elements.phone.value,
      storage_consent:form.elements.storage_consent.checked
    };
  }

  function renderTrip(summary) {
    const box=$('tripSummary'); box.textContent='';
    addLine(box,'Маршрут',(summary.from || '—')+' → '+(summary.to || '—'));
    const ground=summary.product==='rail'||summary.product==='bus';
    addLine(box,ground?'Отправление':'Вылет',fmtDate(summary.departure_at));
    addLine(box,ground?'Прибытие':'Прилёт',fmtDate(summary.arrival_at));
    if (!ground) addLine(box,'Класс',summary.service_class || 'Y');
    if (summary.return_departure_at) { addLine(box,'Обратный вылет',fmtDate(summary.return_departure_at)); addLine(box,'Обратное прибытие',fmtDate(summary.return_arrival_at)); }
    if (summary.self_transfer) addLine(box,'Важно','Самостоятельная пересадка: отдельные билеты, стыковка не защищена. Уточните повторную регистрацию и багаж.');
    if (summary.product==='avia' && summary.passenger_count>1) addLine(box,'Состав тарифа',`${summary.passengers_full} взрослых тарифов · ${summary.passengers_child} детских · ${summary.passengers_infant} младенцев`);
    if (ground) {
      addLine(box,summary.product==='rail'?'Поезд':'Рейс автобуса',summary.service);
      if (summary.carrier) addLine(box,'Перевозчик',summary.carrier);
      if (summary.car_number) addLine(box,'Вагон',summary.car_number);
      if (summary.seat_numbers) addLine(box,'Выбранные места',summary.seat_numbers.join(', '));
      if (summary.product==='bus') {
        addLine(box,'Место','Не выбирается при автооформлении');
        if (summary.child_fare_requires_confirmation===true) {
          addLine(box,'Состав тарифа',`${summary.passengers_adult} взрослых · ${summary.passengers_child} детских с местом`);
          addLine(box,'Детский тариф','Возрастные ограничения зависят от перевозчика; проверьте условия и итоговую стоимость перед оплатой.');
        }
      }
    }
    if (summary.fare_family) addLine(box,'Тариф',summary.fare_family);
    if (summary.baggage) addLine(box,'Багаж',summary.baggage);
    addLine(box,summary.product==='rail' && summary.price_basis!=='selected_passengers'?'Ориентир по взрослым местам (детский тариф после выбора)':summary.product==='avia' && summary.passenger_count>1?'Цена всей группы (на момент проверки)':summary.price_preliminary?'Ориентировочная цена (итог на Туту)':'Полная цена',String(summary.price_amount ?? '—')+' '+(summary.price_currency || 'RUB'));
    (summary.segments || []).forEach((s,i) => {
      addLine(box,'Сегмент '+(i+1),`${s.from || '—'} → ${s.to || '—'} · ${s.flight || 'рейс не указан'} · ${fmtDate(s.departure_at)} → ${fmtDate(s.arrival_at)}`);
      if (s.service_class) addLine(box,'Класс сегмента',s.service_class);
      if (s.baggage) addLine(box,'Багаж сегмента',s.baggage);
      else if (summary.segments.some(seg=>seg.fare_conditions)) addLine(box,'Багаж сегмента','Не указано');
      const terms=s.fare_conditions || {};
      if (typeof terms.refundable==='boolean') addLine(box,'Возврат сегмента',terms.refundable?'Разрешён':'Запрещён');
      const change=terms.changeable ?? terms.exchangeable;
      if (typeof change==='boolean') addLine(box,'Обмен сегмента',change?'Разрешён':'Запрещён');
      if (s.self_transfer===true) addLine(box,'Далее','Самостоятельная пересадка');
    });
  }

  function renderPassenger(profile) {
    const box=$('passengerSummary'); box.textContent='';
    if (!profile) { addLine(box,'Профиль','Не заполнен — сохраните данные в форме'); return; }
    addLine(box,'Пассажир',profile.name);
    addLine(box,'Год рождения',profile.birth_year);
    addLine(box,'Документ',documentLabel(profile.document_type)+' '+profile.document);
    addLine(box,'Действует до',profile.expires_at);
    addLine(box,'Email получателя билета',profile.email);
    addLine(box,'Телефон',profile.phone);
  }

  function renderFullReview(profile, target=null) {
    const box=target||$('passengerSummary'); if (!target) box.textContent='';
    if (profile.seat_number) addLine(box,'Место этого пассажира',profile.seat_number);
    const russian=['RUSSIAN_PASSPORT','BIRTH_CERTIFICATE'].includes(profile.document_type);
    const ticketName=[profile.last_name,profile.first_name,profile.middle_name].filter(Boolean).join(' ');
    const documentName=[profile.document_last_name,profile.document_first_name,profile.document_middle_name].filter(Boolean).join(' ') || ticketName;
    const customerName=[profile.customer_last_name,profile.customer_first_name,profile.customer_middle_name].filter(Boolean).join(' ') || ticketName;
    addLine(box,'ФИО в документе',documentName);
    if (russian && !['rail','bus'].includes(context?.offer_summary?.product)) {
      addLine(box,'ФИО для авиабилета (передаётся в Туту)',ticketName);
      if (!profile.middle_name) addLine(box,'Отчество в авиабилете','Не передаётся');
    }
    addLine(box,'Дата рождения',profile.birthday);
    if (profile.age_on_departure!==undefined) addLine(box,'Возраст на дату поездки',String(profile.age_on_departure));
    addLine(box,'Пол',profile.sex==='MALE'?'Мужской':'Женский');
    addLine(box,'Тип тарифа',profile.voyager_type==='INFANT'?(context?.offer_summary?.product==='rail'?'Бесплатный билет без отдельного места':'Младенец (без отдельного места)'):profile.voyager_type==='CHILD'?'Детский с местом':'Взрослый');
    if (profile.seat_price!==undefined) addLine(box,'Цена билета (до корзины)',String(profile.seat_price)+' ₽');
    addLine(box,'Документ',documentLabel(profile.document_type));
    addLine(box,'Номер документа',profile.document_number);
    if (profile.expires_at) addLine(box,'Действует до',profile.expires_at);
    addLine(box,'Получатель билета',customerName);
    addLine(box,'Email получателя билета',profile.email);
    addLine(box,'Телефон',profile.phone);
  }

  function showPayment(result) {
    paymentUrl=result.pay_url;
    $('paymentBox').classList.remove('hidden');
    $('payLink').href=paymentUrl;
    setStatus('bookingStatus','Ссылка оплаты готова. Проверьте итог на Туту.','ok');
  }

  function invalidateConfirmation() {
    reviewRequest++; confirmationToken=''; confirmedProfileId=null; confirmedProfileIds=null; confirmedRailInfant=false; confirmedBirthCitizenship=false; confirmedBusChildFare=false;
    $('passengerSummary').textContent='';
    if (context?.purpose==='booking') renderTrip(context.offer_summary || {});
    $('bookingConsent').checked=false;
    $('bookingConsent').disabled=true;
    $('bookingBtn').disabled=true;
    $('reviewProfile').classList.remove('hidden');
    ordinaryUrl=''; $('ordinaryLink').removeAttribute('href'); $('ordinaryLink').classList.add('hidden'); $('ordinaryParts').textContent=''; $('ordinaryParts').classList.add('hidden');
  }

  // Do not leave an opened passport review on a backgrounded Mini App.
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState==='hidden') {
      invalidateConfirmation();
      resetEditor();
      ordinaryUrl=''; $('ordinaryLink').removeAttribute('href'); $('ordinaryLink').classList.add('hidden'); $('ordinaryParts').textContent=''; $('ordinaryParts').classList.add('hidden');
    }
  });

  async function loadContext(preferred) {
    invalidateConfirmation();
    csrf=(await api('api/session/csrf',{method:'POST',body:'{}'})).csrf;
    context=await api('api/context',{method:'GET'});
    if (context.purpose==='party') {
      $('loading').classList.add('hidden');
      $('profileCard').classList.add('hidden');
      $('existingCard').classList.add('hidden');
      $('bookingCard').classList.add('hidden');
      $('pageTitle').textContent='Выбор пассажиров';
      $('pageLead').textContent='Документы остаются в защищённом хранилище. В бот передаётся только количество пассажиров.';
      $('partyCard').classList.remove('hidden');
      $('partyTrip').textContent='Возраст на дату поездки: '+fmtDate(context.day);
      $('partyNote').textContent=context.mode==='avia'?'Категория определяется на дату вылета. Условия сопровождения уточняйте у перевозчика.':context.mode==='bus'?'Детский тариф зависит от перевозчика. После возврата в бот уточните количество детских тарифов вручную.':context.mode==='railway'?'Каждый выбранный пассажир учитывается как место. Детский тариф и поездку без отдельного места уточните при оформлении.':'Поиск показывает тариф одного билета.';
      const box=$('partyPeople'); box.textContent=''; $('partyApply').disabled=true;
      for (const p of context.people || []) {
        const label=document.createElement('label'); label.className='check';
        const input=document.createElement('input'); input.type='checkbox'; input.value=p.id;
        const span=document.createElement('span'); span.textContent=p.name+' · '+p.age+' лет';
        label.append(input,span); box.appendChild(label);
        input.addEventListener('change',()=>{$('partyApply').disabled=profileBusy||!box.querySelector('input:checked');});
      }
      if (!context.people?.length) setStatus('partyStatus','Нет сохранённых пассажиров. Вернитесь в бот и задайте количество вручную.');
      return;
    }
    $('partyCard').classList.add('hidden');
    renderProfiles(preferred);
    $('loading').classList.add('hidden');
    $('profileCard').classList.remove('hidden');
    if (context.purpose !== 'booking') return;
    $('pageTitle').textContent='Покупка билета';
    $('pageLead').textContent='Проверьте выбранный билет. Данные передаются в Туту только после вашего подтверждения.';
    $('profileCard').classList.toggle('hidden',context.has_profile && !editorOpen);
    $('existingCard').classList.toggle('hidden',!context.has_profile || !editorOpen);
    $('editBookingProfile').classList.toggle('hidden',!context.has_profile);
    $('recoveryBox').classList.add('hidden');
    $('recoveryAction').classList.add('hidden');
    $('recoveryConsent').checked=false;
    $('recoverBtn').disabled=true;
    $('ordinaryCheckout').disabled=false;
    $('ordinaryCheckout').classList.remove('hidden');
    $('reviewProfile').disabled=false;
    $('bookingProfile').disabled=false;
    if (['SUCCEEDED','UNKNOWN','FAILED_DEFINITE','PREVIOUS_ATTEMPT'].includes(context.booking_state)) {
      $('profileCard').classList.add('hidden'); $('existingCard').classList.add('hidden');
      $('reviewProfile').disabled=true; $('bookingProfile').disabled=true;
      $('editBookingProfile').classList.add('hidden'); $('ordinaryCheckout').classList.add('hidden');
    }
    $('bookingCard').classList.remove('hidden');
    $('bookingDetails').classList.toggle('hidden',!context.has_profile || ['SUCCEEDED','UNKNOWN','FAILED_DEFINITE','PREVIOUS_ATTEMPT'].includes(context.booking_state));
    renderTrip(context.offer_summary || {});
    if (context.booking_state === 'PREVIOUS_ATTEMPT') {
      const state=context.previous_attempt.state;
      $('recoveryBox').classList.remove('hidden');
      $('recoveryAction').classList.toggle('hidden',state!=='UNKNOWN');
      $('recoveryText').textContent=state==='UNKNOWN'?'Ранее результат бронирования не был подтверждён. Если Туту подтвердит отсутствие заказа, можно начать новое оформление.':state==='SUCCEEDED'?'Предыдущая бронь создана. Проверьте заказ в Туту, не создавайте дубль.':'Предыдущий запрос ещё обрабатывается. Проверьте заказ в Туту.';
      setStatus('bookingStatus','Найдена предыдущая попытка оформления.','error');
      return;
    }
    if (context.booking_state === 'SUCCEEDED') { showPayment(context.booking_result); return; }
    if (context.booking_state === 'FAILED_DEFINITE') {
      renderPassenger(null);
      $('bookingConsent').disabled=true;
      setStatus('bookingStatus','Запрос на создание брони не отправлен в Туту. Вернитесь к поиску и откройте новое оформление.','error');
      return;
    }
    if (context.booking_state === 'UNKNOWN') {
      renderPassenger(null);
      $('bookingConsent').disabled=true;
      $('recoveryBox').classList.remove('hidden');
      $('recoveryText').textContent='Проверьте заказ в Туту. Если заказ не создан, вернитесь к результатам поиска и откройте новую форму для восстановления.';
      setStatus('bookingStatus','Результат запроса к Туту не определён. Повтор заблокирован до проверки заказа.','error');
      return;
    }
    if (context.booking_state === 'NEEDS_PROFILE') {
      renderPassenger(null);
      setStatus('bookingStatus','Сохраните профиль пассажира в форме ниже или оформите на сайте.');
      return;
    }
    renderPassenger((context.profiles || []).find(p=>p.id===$('bookingProfile').value));
    if (document.visibilityState==='visible' && groupCount()===1) await prepareReview();
  }

  async function prepareReview() {
    if (bookingInFlight || !context || !context.has_profile || ['SUCCEEDED','UNKNOWN','FAILED_DEFINITE','PREVIOUS_ATTEMPT'].includes(context.booking_state) || document.visibilityState==='hidden') return;
    const wasBusy=profileBusy; profileBusy=true; invalidateConfirmation(); $('reviewProfile').disabled=true; $('bookingProfile').disabled=true;
    const ids=selectedBookingIds();
    const infant=railInfant();
    const citizenship=birthCitizenship();
    const childFare=busChildFare();
    const id=ids[0];
    if (ids.length!==groupCount() || ids.some(v=>!v) || new Set(ids).size!==ids.length) {
      setStatus('bookingStatus','Выберите отдельный документ для каждого пассажира.','error');
      profileBusy=wasBusy; $('reviewProfile').disabled=false; $('bookingProfile').disabled=false; return;
    }
    if (familyBus() && !childFare) {
      setStatus('bookingStatus','Проверьте и подтвердите условия детского тарифа у перевозчика.','error');
      profileBusy=wasBusy; $('reviewProfile').disabled=false; $('bookingProfile').disabled=false; return;
    }
    const selected=(context.profiles || []).find(p=>p.id===id);
    $('editBookingProfile').textContent=editorOpen?'Скрыть управление пассажирами':!['rail','bus'].includes(context?.offer_summary?.product) && selected?.single_booking_supported!==false && selected?.avia_ready===false?'Указать латиницу для авиабилета':'Изменить или добавить пассажира';
    const requestId=reviewRequest;
    try {
      const review=await api('api/booking/prepare',{method:'POST',body:JSON.stringify({profile_id:id,profile_ids:ids,family_review:true,bus_child_fare_confirmed:childFare,birth_citizenship_confirmed:citizenship,rail_infant:infant,review_full:true,expected_version:context.profile_version})});
      if (requestId!==reviewRequest || railInfant()!==infant || birthCitizenship()!==citizenship || busChildFare()!==childFare || JSON.stringify(selectedBookingIds())!==JSON.stringify(ids)) return;
      if (groupCount()>1 && (!Array.isArray(review.reviews) || review.reviews.length!==ids.length)) throw new Error('Не получены данные всех пассажиров для сверки.');
      renderTrip(review.offer_summary || context.offer_summary || {});
      confirmationToken=review.confirmation_token; confirmedProfileId=id; confirmedProfileIds=ids.slice(); confirmedRailInfant=infant; confirmedBirthCitizenship=citizenship; confirmedBusChildFare=childFare;
      if(groupCount()>1) {
        const box=$('passengerSummary'); box.textContent='';
        for(const [i,p] of (review.reviews||[]).entries()) {
          const heading=document.createElement('h3');
          heading.textContent='Пассажир '+(i+1)+(p.buyer?' · получатель билетов':'');
          box.appendChild(heading); renderFullReview(p,box);
        }
      } else renderFullReview(review.review);
      $('bookingConsent').disabled=false;
      $('reviewProfile').classList.add('hidden');
      setStatus('bookingStatus','Сверьте полные данные и подтвердите оформление.');
    } catch(err) { setStatus('bookingStatus',err.message,'error'); }
    finally { profileBusy=wasBusy; $('reviewProfile').disabled=false; $('bookingProfile').disabled=false; }
  }
  $('recoveryConsent').addEventListener('change',e=>{ $('recoverBtn').disabled=!e.target.checked || profileBusy || bookingInFlight; });
  $('recoverBtn').addEventListener('click',async()=>{
    if (profileBusy || bookingInFlight || context?.booking_state!=='PREVIOUS_ATTEMPT' || context.previous_attempt.state!=='UNKNOWN' || !$('recoveryConsent').checked) return;
    profileBusy=true; $('recoverBtn').disabled=true;
    try {
      await api('api/booking/recover',{method:'POST',body:JSON.stringify({previous_id:context.previous_attempt.id,provider_confirmed_no_order:true})});
      await loadContext();
    } catch(err) { setStatus('bookingStatus',err.message,'error'); }
    finally { profileBusy=false; $('recoverBtn').disabled=!$('recoveryConsent').checked; }
  });
  $('birthCitizenship').addEventListener('change',()=>invalidateConfirmation());
  $('busChildFare').addEventListener('change',()=>invalidateConfirmation());
  $('railInfant').addEventListener('change',()=>{ invalidateConfirmation(); renderGroupSelectors(); });
  $('reviewProfile').addEventListener('click', () => { if (!profileBusy) prepareReview(); });
  $('bookingProfile').addEventListener('change', () => {
    invalidateConfirmation();
    renderPassenger((context.profiles || []).find(p=>p.id===$('bookingProfile').value));
    if (!profileBusy) prepareReview();
  });
  $('editBookingProfile').addEventListener('click', () => {
    if (bookingInFlight || profileBusy || !context) return;
    editorOpen=!editorOpen;
    $('profileCard').classList.toggle('hidden',!editorOpen);
    $('existingCard').classList.toggle('hidden',!editorOpen || !context.has_profile);
    $('editBookingProfile').textContent=editorOpen?'Скрыть управление пассажирами':'Изменить или добавить пассажира';
    invalidateConfirmation(); resetEditor();
    if (editorOpen) {
      $('profileSelect').value=$('bookingProfile').value;
      renderMasked((context.profiles || []).find(p=>p.id===$('profileSelect').value));
      const selected=(context.profiles || []).find(p=>p.id===$('profileSelect').value);
      if (selected?.single_booking_supported!==false && selected?.avia_ready===false) {
        $('editProfile').click();
        $('profileCard').scrollIntoView({block:'start'});
      } else {
        $('existingCard').scrollIntoView({block:'start'});
      }
    }
    else prepareReview();
  });
  $('ordinaryCheckout').addEventListener('click', async () => {
    if (bookingInFlight || profileBusy || !context || ['SUCCEEDED','UNKNOWN','FAILED_DEFINITE','PREVIOUS_ATTEMPT'].includes(context.booking_state)) return;
    profileBusy=true; invalidateConfirmation(); $('ordinaryCheckout').disabled=true;
    try {
      const result=await api('api/booking/site-link',{method:'POST',body:'{}'});
      const parts=$('ordinaryParts'); parts.textContent=''; parts.classList.add('hidden');
      if (result.self_transfer && Array.isArray(result.parts) && result.parts.length>1) {
        $('ordinaryLink').classList.add('hidden'); $('ordinaryLink').removeAttribute('href');
        for (const part of result.parts) {
          const link=document.createElement('a'); link.className='pay'; link.rel='noreferrer noopener';
          link.href=part.url; link.textContent=part.label; parts.appendChild(link);
        }
        parts.classList.remove('hidden');
        setStatus('bookingStatus','Отдельные билеты и платежи. Оформите все участки. Стыковка не защищена. Данные не отправлялись.');
        return;
      }
      ordinaryUrl=result.url;
      $('ordinaryLink').href=ordinaryUrl;
      $('ordinaryLink').textContent=result.search_redirect?'Открыть результаты на Туту':'Открыть оформление на Туту';
      $('ordinaryLink').classList.remove('hidden');
      setStatus('bookingStatus','Продолжите на сайте. Сохранённые данные не отправлялись.');
    } catch(err) { setStatus('bookingStatus',err.message,'error'); }
    finally { profileBusy=false; $('ordinaryCheckout').disabled=false; }
  });
  $('ordinaryLink').addEventListener('click', e => {
    if (!ordinaryUrl || bookingInFlight || profileBusy) { e.preventDefault(); return; }
    if (tg && tg.openLink) { e.preventDefault(); tg.openLink(ordinaryUrl); }
  });
  $('profileSelect').addEventListener('change', () => {
    renderMasked((context.profiles || []).find(p=>p.id===$('profileSelect').value));
    resetEditor();
  });
  $('addProfile').addEventListener('click', () => {
    if (!profileBusy && !bookingInFlight) resetEditor();
  });
  $('editProfile').addEventListener('click', async () => {
    if (bookingInFlight || profileBusy) return;
    profileBusy=true; invalidateConfirmation();
    const id=$('profileSelect').value;
    const requestId=++editorRequest;
    try {
      const result=await api('api/profile/read',{method:'POST',body:JSON.stringify({profile_id:id})});
      if (requestId!==editorRequest || id!==$('profileSelect').value) return;
      if (result.profile_version!==context.profile_version) throw new Error('Список изменился. Откройте форму заново.');
      resetEditor(); editingId=id;
      const form=$('profileForm');
      for (const [key,value] of Object.entries(result.profile)) if (form.elements[key]) form.elements[key].value=value ?? '';
      syncExpiry();
      $('profileHeading').textContent='Изменить пассажира';
      if (['RUSSIAN_PASSPORT','BIRTH_CERTIFICATE'].includes(form.elements.document_type.value) && !form.elements.avia_first_name.value && editorOpen) {
        form.elements.avia_first_name.focus();
      }
    } catch(err) { setStatus('profileStatus',err.message,'error'); }
    finally { profileBusy=false; }
  });
  $('addDocument').addEventListener('click', async () => {
    if (bookingInFlight || profileBusy || !context) return;
    profileBusy=true; invalidateConfirmation();
    const id=$('profileSelect').value;
    const requestId=++editorRequest;
    try {
      const result=await api('api/profile/read',{method:'POST',body:JSON.stringify({profile_id:id})});
      if (requestId!==editorRequest || id!==$('profileSelect').value) return;
      if (result.profile_version!==context.profile_version) throw new Error('Список изменился. Откройте форму заново.');
      resetEditor();
      const form=$('profileForm');
      for (const [key,value] of Object.entries(result.profile)) {
        if (form.elements[key] && !['document_type','document_number','expires_at','first_name','last_name','middle_name','avia_first_name','avia_last_name','avia_middle_name'].includes(key)) form.elements[key].value=value ?? '';
      }
      documentFor=id;
      const selected=(context.profiles || []).find(p=>p.id===id);
      const used=new Set((context.profiles || []).filter(p=>(p.person_id||p.id)===(selected.person_id||selected.id)).map(p=>p.document_type));
      const next=Array.from(form.elements.document_type.options, option=>option.value).find(type=>!used.has(type));
      if (!next) { resetEditor(); throw new Error('Все поддерживаемые документы уже добавлены. Измените существующий документ.'); }
      form.elements.document_type.value=next;
      syncExpiry();
      $('profileHeading').textContent='Добавить документ пассажира';
      setStatus('profileStatus','Введите ФИО точно как в новом документе и его номер. Дата рождения, пол и контакты уже заполнены.');
      form.elements.first_name.focus();
    } catch(err) { setStatus('profileStatus',err.message,'error'); }
    finally { profileBusy=false; }
  });
  $('removeProfile').addEventListener('click', async () => {
    if (bookingInFlight || profileBusy || !confirm('Удалить выбранный документ пассажира?')) return;
    profileBusy=true; invalidateConfirmation();
    try {
      await api('api/profile/remove',{method:'POST',body:JSON.stringify({profile_id:$('profileSelect').value,expected_version:context.profile_version})});
      resetEditor(); await loadContext();
      setStatus('profileStatus','Документ удалён. Ранее созданные резервные копии могут сохраняться до истечения срока хранения.','ok');
    } catch(err) { setStatus('profileStatus',err.message,'error'); }
    finally { profileBusy=false; }
  });
  $('profileForm').elements.document_type.addEventListener('change',syncExpiry);
  syncExpiry();

  async function start() {
    try {
      if (tg) { tg.ready(); tg.expand(); }
      const token=new URLSearchParams(location.hash.slice(1)).get('token');
      if (token) {
        history.replaceState(null,'',location.pathname);
        if (!tg || !tg.initData) throw new Error('Защищённая форма открывается только кнопкой внутри Telegram.');
        const exchanged=await api('api/session/exchange',{method:'POST',body:JSON.stringify({token,init_data:tg.initData})});
        csrf=exchanged.csrf || '';
      }
      await loadContext();
    } catch (e) {
      $('loading').classList.add('hidden');
      $('profileCard').classList.remove('hidden');
      setStatus('profileStatus',e.message,'error');
    }
  }

  $('profileForm').addEventListener('submit', async e => {
    e.preventDefault();
    if (bookingInFlight || profileBusy || !context) return;
    profileBusy=true; invalidateConfirmation(); $('saveBtn').disabled=true; setStatus('profileStatus','Шифрую и сохраняю…');
    try {
      const saved=await api('api/profile',{method:'POST',body:JSON.stringify({...formData(),profile_id:editingId,document_for:documentFor,expected_version:context.profile_version})});
      resetEditor(); editorOpen=false;
      $('editBookingProfile').textContent='Изменить или добавить пассажира';
      setStatus('profileStatus','Профиль сохранён и зашифрован.','ok');
      await loadContext(saved.id);
    } catch(err) { setStatus('profileStatus',err.message,'error'); }
    finally { profileBusy=false; $('saveBtn').disabled=false; }
  });

  $('deleteBtn').addEventListener('click', async () => {
    if (bookingInFlight || profileBusy || !context) return;
    if (!confirm('Удалить ВСЕ сохранённые профили из рабочей базы? Восстановить их из интерфейса будет невозможно.')) return;
    profileBusy=true; invalidateConfirmation();
    try {
      const result=await api('api/profile',{method:'DELETE',body:JSON.stringify({expected_version:context.profile_version})});
      resetEditor(); $('existingCard').classList.add('hidden'); $('deleteBtn').classList.add('hidden');
      $('saveBtn').disabled=true; $('profileSelect').textContent=''; $('bookingProfile').textContent='';
      context=null;
      $('bookingCard').classList.add('hidden');
      setStatus('profileStatus','Профиль удалён. '+result.backup_notice,'ok');
    } catch(err) { setStatus('profileStatus',err.message,'error'); }
    finally { profileBusy=false; }
  });

  $('bookingConsent').addEventListener('change', e => { $('bookingBtn').disabled=!e.target.checked || !confirmationToken || bookingInFlight || profileBusy; });
  $('bookingBtn').addEventListener('click', async () => {
    if (bookingInFlight || profileBusy || !$('bookingConsent').checked || !confirmationToken) return;
    bookingInFlight=true;
    const token=confirmationToken;
    const id=confirmedProfileId;
    const ids=confirmedProfileIds;
    const infant=confirmedRailInfant;
    const citizenship=confirmedBirthCitizenship;
    const childFare=confirmedBusChildFare;
    ordinaryUrl=''; $('ordinaryLink').removeAttribute('href'); $('ordinaryLink').classList.add('hidden'); $('ordinaryParts').textContent=''; $('ordinaryParts').classList.add('hidden');
    if (!id || !ids || infant!==railInfant() || citizenship!==birthCitizenship() || childFare!==busChildFare() || JSON.stringify(ids)!==JSON.stringify(selectedBookingIds())) { invalidateConfirmation(); bookingInFlight=false; return; }
    invalidateConfirmation();
    $('saveBtn').disabled=true;
    $('deleteBtn').disabled=true;
    setStatus('bookingStatus','Передаю подтверждённые данные в Туту, без оплаты…');
    try {
      const result=await api('api/booking/confirm',{method:'POST',body:JSON.stringify({
        confirmed:true,reviewed_full:true,profile_id:id,profile_ids:ids,family_review:true,bus_child_fare_confirmed:childFare,birth_citizenship_confirmed:citizenship,rail_infant:infant,confirmation_token:token
      })});
      $('profileForm').reset();
      $('profileCard').classList.add('hidden'); $('existingCard').classList.add('hidden');
      $('reviewProfile').disabled=true; $('bookingProfile').disabled=true;
      $('editBookingProfile').classList.add('hidden'); $('ordinaryCheckout').classList.add('hidden');
      context.booking_state='SUCCEEDED'; $('bookingDetails').classList.add('hidden'); showPayment(result);
    } catch(err) {
      $('reviewProfile').disabled=true; $('bookingProfile').disabled=true;
      // Read the authoritative state; a lost HTTP response may conceal a successful booking.
      // No automatic repeat of the registration call.
      context.booking_state=err.code==='BOOKING_NOT_SENT'?'FAILED_DEFINITE':'UNKNOWN';
      $('ordinaryCheckout').classList.add('hidden'); $('bookingDetails').classList.add('hidden');
      try {
        bookingInFlight=false;
        await loadContext(id);
        if (['DRAFT','NEEDS_PROFILE'].includes(context.booking_state)) {
          setStatus('bookingStatus',err.message+' Проверьте данные перед новым подтверждением.','error');
        }
      } catch (_) {
        context.booking_state='UNKNOWN';
        $('ordinaryCheckout').classList.add('hidden'); $('bookingDetails').classList.add('hidden');
        $('reviewProfile').disabled=true; $('bookingProfile').disabled=true;
        invalidateConfirmation();
        setStatus('bookingStatus',err.message+' Не удалось проверить состояние брони. Не повторяйте покупку до проверки email.','error');
      }
    }
    finally { bookingInFlight=false; $('saveBtn').disabled=false; $('deleteBtn').disabled=false; }
  });

  $('partyApply').addEventListener('click', async () => {
    if (profileBusy || context?.purpose!=='party') return;
    const ids=Array.from($('partyPeople').querySelectorAll('input:checked'),el=>el.value);
    if (!ids.length) return;
    profileBusy=true; $('partyApply').disabled=true;
    const inputs=Array.from($('partyPeople').querySelectorAll('input'));
    inputs.forEach(el=>{el.disabled=true;});
    let saved=false;
    try {
      await api('api/party/select',{method:'POST',body:JSON.stringify({person_ids:ids,expected_version:context.profile_version})});
      saved=true;
      setStatus('partyStatus','Выбор сохранён. Вернитесь в бот и нажмите «Применить выбор».','ok');
      if (tg?.close) tg.close();
    } catch(err) { setStatus('partyStatus',err.message,'error'); }
    finally {
      profileBusy=false;
      if (!saved) {
        inputs.forEach(el=>{el.disabled=false;});
        $('partyApply').disabled=!$('partyPeople').querySelector('input:checked');
      }
    }
  });

  $('payLink').addEventListener('click', e => {
    if (!paymentUrl) { e.preventDefault(); return; }
    if (tg && tg.openLink) { e.preventDefault(); tg.openLink(paymentUrl); }
  });

  start();
})();
