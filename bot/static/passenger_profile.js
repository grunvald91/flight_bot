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
  let confirmedGroup = null;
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

  // Display the local clock in the provider's timestamp, not the phone's zone.
  const fmtDate = value => {
    const m=typeof value==='string' && value.match(/^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$/);
    if (!m) return '—';
    return m[3]+'.'+m[2]+'.'+m[1]+(m[4]?' '+m[4]+':'+m[5]+(m[6]?' (UTC'+(m[6]==='Z'?'+00:00':m[6])+')':''):'');
  };
  const addLine = (box, label, value) => { const div=document.createElement('div'); const b=document.createElement('b'); b.textContent=label+': '; div.appendChild(b); div.appendChild(document.createTextNode(value ?? '—')); box.appendChild(div); };

  const documentLabel = type => ({RUSSIAN_PASSPORT:'Паспорт РФ',FOREIGN_PASSPORT:'Загранпаспорт',BIRTH_CERTIFICATE:'Свидетельство о рождении РФ'}[type] || 'Документ');
  function renderMasked(profile) {
    const box=$('maskedSummary'); box.textContent='';
    if (!profile) { $('existingCard').classList.add('hidden'); return; }
    addLine(box,'Пассажир',profile.name);
    addLine(box,'Год рождения',profile.birth_year);
    addLine(box,'Документ',documentLabel(profile.document_type)+' '+profile.document);
    if (Number.isInteger(profile.age_years)) addLine(box,'Возраст сейчас',String(profile.age_years)+' лет');
    addLine(box,'Действует до',profile.expires_at);
    addLine(box,'Email',profile.email);
    addLine(box,'Телефон',profile.phone);
    $('existingCard').classList.remove('hidden');
    $('deleteBtn').classList.remove('hidden');
    $('profileHeading').textContent=editingId?'Изменить пассажира':'Добавить пассажира';
  }

  function syncExpiry() {
    const field=$('profileForm').elements.expires_at;
    const foreign=$('profileForm').elements.document_type.value==='FOREIGN_PASSPORT';
    const form=$('profileForm');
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
    $('documentLabel').textContent=birth?'Серия и номер свидетельства о рождении РФ':foreign?'Номер загранпаспорта':'Серия и номер паспорта РФ (10 цифр)';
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
        option.textContent=profile.name+' · '+documentLabel(profile.document_type)+' · '+profile.document+(id==='bookingProfile' && profile.single_booking_supported===false?' · пока только сайт':id==='bookingProfile' && (context.booking_product || 'avia')==='avia' && profile.avia_ready===false?' · нужна латиница':'');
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
    const ground=context.booking_product && context.booking_product!=='avia';
    addLine(box,ground?'Отправление':'Вылет',fmtDate(summary.departure_at));
    addLine(box,ground?'Прибытие':'Прилёт',fmtDate(summary.arrival_at));
    if (summary.carrier) addLine(box,'Перевозчик',summary.carrier);
    if (summary.service) addLine(box,'Рейс / поезд',summary.service);
    if (summary.car_number) addLine(box,'Вагон',summary.car_number);
    if (summary.seat_number) addLine(box,'Место',summary.seat_number);
    if (summary.fare_type) addLine(box,'Тариф',summary.fare_type==='REFUNDABLE'?'Возвратный':'Невозвратный');
    if (!ground || summary.service_class) addLine(box,'Класс',summary.service_class || 'Y');
    if (summary.fare_family) addLine(box,'Тариф',summary.fare_family);
    if (summary.baggage) addLine(box,'Багаж',summary.baggage);
    addLine(box,summary.price_preliminary?'Предварительная цена (итог в корзине Туту)':isGroup()?'Цена за всю группу на момент поиска':'Цена на момент поиска',String(summary.price_amount ?? '—')+' '+(summary.price_currency || 'RUB'));
    (summary.segments || []).forEach((s,i) => addLine(box,'Сегмент '+(i+1),`${s.from || '—'} → ${s.to || '—'} · ${s.flight || 'рейс не указан'} · ${fmtDate(s.departure_at)} → ${fmtDate(s.arrival_at)}`));
  }

  function renderPassenger(profile) {
    const box=$('passengerSummary'); box.textContent='';
    if (!profile) { addLine(box,'Профиль','Не заполнен — сохраните данные в форме'); return; }
    addLine(box,'Пассажир',profile.name);
    addLine(box,'Год рождения',profile.birth_year);
    addLine(box,'Документ',documentLabel(profile.document_type)+' '+profile.document);
    addLine(box,'Действует до',profile.expires_at);
    addLine(box,'Email',profile.email);
    addLine(box,'Телефон',profile.phone);
  }

  const isGroup=()=>context?.booking_party && Object.values(context.booking_party).reduce((a,b)=>a+b,0)>1;
  const groupSelection=()=>({profile_ids:Array.from($('groupSlots').querySelectorAll('select'),el=>el.value),customer_profile_id:$('groupCustomer').value});
  const groupKey=()=>JSON.stringify(groupSelection());
  function renderGroupFields() {
    $('groupFields').classList.toggle('hidden',!isGroup());
    if (!isGroup()) return;
    $('passengerHeading').textContent='Пассажиры и получатель билетов';
    $('bookingProfileField').classList.add('hidden');
    const slots=$('groupSlots'); slots.textContent='';
    const profiles=context.profiles || [];
    const fill=(select,buyer=false)=> {
      const blank=document.createElement('option'); blank.value=''; blank.textContent='Выберите документ'; select.appendChild(blank);
      for (const p of profiles) {
        if (buyer && (p.age_years<18 || p.document_type==='BIRTH_CERTIFICATE')) continue;
        const option=document.createElement('option'); option.value=p.id;
        option.textContent=p.name+' · '+documentLabel(p.document_type)+' · '+p.document;
        select.appendChild(option);
      }
      select.addEventListener('change',invalidateConfirmation);
    };
    for (const [kind,label] of [['adults','Взрослый тариф'],['children','Детский тариф'],['infants','Младенец без места']]) {
      for(let i=0;i<context.booking_party[kind];i++) {
        const row=document.createElement('label'); row.textContent=label+' '+(i+1);
        const select=document.createElement('select'); fill(select); row.appendChild(select); slots.appendChild(row);
      }
    }
    const buyer=$('groupCustomer'); buyer.textContent=''; fill(buyer,true);
    $('groupNote').textContent=context.booking_product==='bus'?'Выберите документы по тарифам из поиска. Возрастные правила детского тарифа и допустимость документов уточняйте у перевозчика; конкретное место не выбирается.':'Выберите один документ на каждого человека. Возраст проверяется на даты поездки. Уточните правила сопровождения и допустимость документа у перевозчика.';
    $('reviewProfile').classList.remove('hidden');
    $('editBookingProfile').textContent='Изменить или добавить пассажира';
    $('bookingConsentText').textContent='Я сверил все документы, возрастные категории, получателя, маршрут, тарифы и цену. Разрешаю передать данные в Туту и подготовить оплату.';
  }

  function renderGroupReview(review) {
    const box=$('passengerSummary'); box.textContent='';
    for (const [i,p] of review.group_review.entries()) {
      const heading=document.createElement('h3'); heading.textContent='Пассажир '+(i+1); box.appendChild(heading);
      addLine(box,'Тип тарифа',({ADULT:'Взрослый',CHILD:'Детский',INFANT:'Младенец без места'})[p.voyager_type]);
      addLine(box,'ФИО в документе',[p.document_last_name,p.document_first_name,p.document_middle_name].filter(Boolean).join(' '));
      addLine(box,'ФИО для билета',[p.last_name,p.first_name,p.middle_name].filter(Boolean).join(' '));
      addLine(box,'Дата рождения',p.birthday); addLine(box,'Пол',p.sex==='MALE'?'Мужской':'Женский');
      addLine(box,'Документ',documentLabel(p.document_type)); addLine(box,'Номер документа',p.document_number);
      if (p.expires_at) addLine(box,'Действует до',p.expires_at);
    }
    const c=review.customer_review;
    addLine(box,'Получатель билетов',[c.last_name,c.first_name,c.middle_name].filter(Boolean).join(' '));
    addLine(box,'Email',c.email); addLine(box,'Телефон',c.phone);
  }

  function renderFullReview(profile) {
    const box=$('passengerSummary'); box.textContent='';
    const russian=profile.document_type==='RUSSIAN_PASSPORT' && (context.booking_product || 'avia')==='avia';
    const ticketName=[profile.last_name,profile.first_name,profile.middle_name].filter(Boolean).join(' ');
    const documentName=[profile.document_last_name,profile.document_first_name,profile.document_middle_name].filter(Boolean).join(' ') || ticketName;
    const customerName=[profile.customer_last_name,profile.customer_first_name,profile.customer_middle_name].filter(Boolean).join(' ') || ticketName;
    addLine(box,'ФИО в документе',documentName);
    if (russian) {
      addLine(box,'ФИО для авиабилета (передаётся в Туту)',ticketName);
      if (!profile.middle_name) addLine(box,'Отчество в авиабилете','Не передаётся');
    }
    addLine(box,'Дата рождения',profile.birthday);
    addLine(box,'Пол',profile.sex==='MALE'?'Мужской':'Женский');
    addLine(box,'Тип пассажира','Взрослый');
    addLine(box,'Документ',documentLabel(profile.document_type));
    addLine(box,'Номер документа',profile.document_number);
    if (profile.expires_at) addLine(box,'Действует до',profile.expires_at);
    addLine(box,'Получатель билета',customerName);
    addLine(box,'Email',profile.email);
    addLine(box,'Телефон',profile.phone);
  }

  function showPayment(result) {
    paymentUrl=result.pay_url;
    $('paymentBox').classList.remove('hidden');
    $('payLink').href=paymentUrl;
    setStatus('bookingStatus',context.booking_product && context.booking_product!=='avia'?'Корзина подготовлена. Ссылка оплаты готова.':'Бронь создана. Ссылка оплаты готова.','ok');
  }

  function invalidateConfirmation() {
    reviewRequest++; confirmationToken=''; confirmedProfileId=null; confirmedGroup=null;
    $('passengerSummary').textContent='';
    $('bookingConsent').checked=false;
    $('childFareConsent').checked=false; $('childFareConsentField').classList.add('hidden');
    $('documentEligibilityConsent').checked=false; $('documentEligibilityConsentField').classList.add('hidden');
    $('bookingConsent').disabled=true;
    $('bookingBtn').disabled=true;
    $('reviewProfile').classList.remove('hidden');
    ordinaryUrl=''; $('ordinaryLink').removeAttribute('href'); $('ordinaryLink').classList.add('hidden');
  }

  // Do not leave an opened passport review on a backgrounded Mini App.
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState==='hidden') {
      invalidateConfirmation();
      resetEditor();
      ordinaryUrl=''; $('ordinaryLink').removeAttribute('href'); $('ordinaryLink').classList.add('hidden');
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
      const box=$('partyPeople'); box.textContent='';
      for (const p of context.people || []) {
        const label=document.createElement('label'); label.className='check';
        const input=document.createElement('input'); input.type='checkbox'; input.value=p.id;
        const span=document.createElement('span'); span.textContent=p.name+' · '+p.age+' лет';
        label.append(input,span); box.appendChild(label);
        input.addEventListener('change',()=>{$('partyApply').disabled=!box.querySelector('input:checked');});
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
    if (context.booking_product && context.booking_product!=='avia') {
      $('bookingHeading').textContent='Проверка перед оформлением';
      $('bookingNotice').textContent=context.booking_product==='rail'?'После подтверждения Туту удержит выбранное место и подготовит оплату. Цена схемы предварительная; проверьте итог в корзине.':'После подтверждения Туту заполнит корзину. Конкретное место не выбирается; для выбора места откройте сайт.';
      $('bookingConsentText').textContent='Я сверил полные данные, перевозчика, маршрут, время, тариф, цену и выбранное место (если есть). Разрешаю передать данные в Туту и подготовить оплату.';
      $('bookingBtn').textContent='Подтвердить и подготовить оплату';
    }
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
    renderGroupFields();
    if (context.booking_state === 'PREVIOUS_ATTEMPT') {
      const state=context.previous_attempt.state;
      $('recoveryBox').classList.remove('hidden');
      $('recoveryAction').classList.toggle('hidden',state!=='UNKNOWN');
      const ground=context.booking_product && context.booking_product!=='avia';
      $('recoveryConsentText').textContent=ground?'Поддержка Туту подтвердила, что нет активной корзины, заказа или удерживаемого места. Понимаю риск повторного оформления.':'Я проверил в Туту (в личном кабинете или у поддержки), что прежний заказ на этот билет не создан. Понимаю риск дубля, если ошибся.';
      $('recoveryText').textContent=ground?(state==='UNKNOWN'?'Результат предыдущего оформления неизвестен. Только после подтверждения поддержки Туту об отсутствии активной корзины, удерживаемого места или заказа можно начать заново.':state==='SUCCEEDED'?'Предыдущая корзина уже подготовлена. Проверьте её в Туту.':'Предыдущий запрос ещё обрабатывается.'):(state==='UNKNOWN'?'Ранее результат бронирования не был подтверждён. Если Туту подтвердит отсутствие заказа, можно начать новое оформление.':state==='SUCCEEDED'?'Предыдущая бронь создана. Проверьте заказ в Туту, не создавайте дубль.':'Предыдущий запрос ещё обрабатывается. Проверьте заказ в Туту.');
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
      $('recoveryText').textContent=context.booking_product && context.booking_product!=='avia'?'Уточните у поддержки Туту, не создана ли корзина и не удерживается ли место. Затем вернитесь к поиску и откройте новую форму.':'Проверьте заказ в Туту. Если заказ не создан, вернитесь к результатам поиска и откройте новую форму для восстановления.';
      setStatus('bookingStatus','Результат запроса к Туту не определён. Повтор заблокирован до проверки заказа.','error');
      return;
    }
    if (context.booking_state === 'NEEDS_PROFILE') {
      renderPassenger(null);
      setStatus('bookingStatus','Сохраните профиль пассажира в форме ниже или оформите на сайте.');
      return;
    }
    if (isGroup()) { setStatus('bookingStatus','Выберите документы всех пассажиров и получателя, затем нажмите «Показать данные для сверки».'); return; }
    renderPassenger((context.profiles || []).find(p=>p.id===$('bookingProfile').value));
    if (document.visibilityState==='visible') await prepareReview();
  }

  async function prepareReview() {
    if (bookingInFlight || !context || !context.has_profile || ['SUCCEEDED','UNKNOWN','FAILED_DEFINITE','PREVIOUS_ATTEMPT'].includes(context.booking_state) || document.visibilityState==='hidden') return;
    const group=isGroup();
    const selection=group?groupSelection():null;
    const key=group?groupKey():null;
    if (group && (!selection.customer_profile_id || selection.profile_ids.some(id=>!id))) { setStatus('bookingStatus','Выберите документ каждого пассажира и получателя.','error'); return; }
    const wasBusy=profileBusy; profileBusy=true; invalidateConfirmation(); $('reviewProfile').disabled=true; $('bookingProfile').disabled=true;
    const id=$('bookingProfile').value;
    const selected=(context.profiles || []).find(p=>p.id===id);
    $('editBookingProfile').textContent=editorOpen?'Скрыть управление пассажирами':(context.booking_product || 'avia')==='avia' && selected?.single_booking_supported!==false && selected?.avia_ready===false?'Указать латиницу для авиабилета':'Изменить или добавить пассажира';
    const requestId=reviewRequest;
    try {
      const review=await api('api/booking/prepare',{method:'POST',body:JSON.stringify({...(group?selection:{profile_id:id}),review_full:true,expected_version:context.profile_version})});
      if (requestId!==reviewRequest || (group?groupKey()!==key:$('bookingProfile').value!==id)) return;
      if (group) {
        if (!review.group_review || !review.customer_review) throw new Error('Не удалось получить полную сверку группы.');
        renderGroupReview(review); confirmedGroup=key;
        $('childFareConsentField').classList.toggle('hidden',!review.require_child_fare_confirmation);
        $('documentEligibilityConsentField').classList.toggle('hidden',!review.require_document_eligibility_confirmation);
      } else { renderFullReview(review.review); confirmedProfileId=id; }
      confirmationToken=review.confirmation_token;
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
      await api('api/booking/recover',{method:'POST',body:JSON.stringify({previous_id:context.previous_attempt.id,provider_confirmed_no_order:true,provider_confirmed_no_active_cart:context.booking_product==='bus'||context.booking_product==='rail'})});
      await loadContext();
    } catch(err) { setStatus('bookingStatus',err.message,'error'); }
    finally { profileBusy=false; $('recoverBtn').disabled=!$('recoveryConsent').checked; }
  });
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
      if ((context.booking_product || 'avia')==='avia' && selected?.single_booking_supported!==false && selected?.avia_ready===false) {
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
      if (form.elements.document_type.value==='RUSSIAN_PASSPORT' && !form.elements.avia_first_name.value && editorOpen) {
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
      const next=['FOREIGN_PASSPORT','RUSSIAN_PASSPORT','BIRTH_CERTIFICATE'].find(type=>!used.has(type));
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

  const eligibilityConfirmed=()=>($('childFareConsentField').classList.contains('hidden') || $('childFareConsent').checked) && ($('documentEligibilityConsentField').classList.contains('hidden') || $('documentEligibilityConsent').checked);
  for (const id of ['bookingConsent','childFareConsent','documentEligibilityConsent']) {
    $(id).addEventListener('change',()=>{$('bookingBtn').disabled=!$('bookingConsent').checked || !eligibilityConfirmed() || !confirmationToken || bookingInFlight || profileBusy;});
  }
  $('bookingBtn').addEventListener('click', async () => {
    if (bookingInFlight || profileBusy || !$('bookingConsent').checked || !eligibilityConfirmed() || !confirmationToken) return;
    bookingInFlight=true;
    const token=confirmationToken;
    const id=confirmedProfileId;
    const group=isGroup();
    const selection=group?groupSelection():null;
    const groupConfirmed=confirmedGroup;
    const eligibility={child_fare_confirmed:$('childFareConsent').checked,document_eligibility_confirmed:$('documentEligibilityConsent').checked};
    ordinaryUrl=''; $('ordinaryLink').removeAttribute('href'); $('ordinaryLink').classList.add('hidden');
    if (group?(!groupConfirmed || groupKey()!==groupConfirmed):(!id || id!==$('bookingProfile').value)) { invalidateConfirmation(); bookingInFlight=false; return; }
    invalidateConfirmation();
    $('saveBtn').disabled=true;
    $('deleteBtn').disabled=true;
    setStatus('bookingStatus','Использую сохранённый профиль и подготавливаю оплату на Туту…');
    try {
      const result=await api('api/booking/confirm',{method:'POST',body:JSON.stringify({
        confirmed:true,reviewed_full:true,...(group?{...selection,...eligibility}:{profile_id:id}),confirmation_token:token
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
    try {
      await api('api/party/select',{method:'POST',body:JSON.stringify({person_ids:ids,expected_version:context.profile_version})});
      setStatus('partyStatus','Выбор сохранён. Вернитесь в бот и нажмите «Применить выбор».','ok');
      if (tg?.close) tg.close();
    } catch(err) { setStatus('partyStatus',err.message,'error'); }
    finally { profileBusy=false; $('partyApply').disabled=false; }
  });

  $('payLink').addEventListener('click', e => {
    if (!paymentUrl) { e.preventDefault(); return; }
    if (tg && tg.openLink) { e.preventDefault(); tg.openLink(paymentUrl); }
  });

  start();
})();
