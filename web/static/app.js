(function(){
'use strict';

const PROVIDER_LABELS={resy:'Resy',opentable:'OpenTable',demo:'Demo'};
// OpenTable search opens a real page, so wait longer before asking it.
const SEARCH_DELAY={resy:300,demo:150,opentable:900};

function el(tag,cls,text){
  const node=document.createElement(tag);
  if(cls)node.className=cls;
  if(text!==undefined)node.textContent=text;
  return node;
}

/* ---------- restaurant search ---------- */
function setupVenueSearch(){
  const input=document.querySelector('[data-venue-search]');
  if(!input)return;
  const results=document.getElementById('venue-results');
  const picked=document.getElementById('venue-picked');
  const clearBtn=document.querySelector('[data-venue-clear]');
  const fields={
    provider:document.getElementById('venue-provider'),
    id:document.getElementById('provider-venue-id'),
    name:document.getElementById('restaurant-name'),
    slug:document.getElementById('venue-slug'),
    city:document.getElementById('city-slug'),
  };
  const providers=(input.dataset.providers||'resy').split(',').filter(Boolean);
  let timers={},token=0,state={};

  function clearSelection(){
    fields.id.value='';fields.name.value='';fields.slug.value='';fields.city.value='';fields.provider.value='resy';
    picked.style.display='none';
  }

  function choose(v){
    token++;
    Object.values(timers).forEach(clearTimeout);
    fields.id.value=v.id;fields.provider.value=v.provider||'resy';fields.name.value=v.name;
    fields.slug.value=v.url_slug||'';fields.city.value=v.city_slug||'';
    input.value=v.name;
    picked.textContent='';
    picked.append(el('span','',`✓ ${v.name}`),el('span','provider-tag',PROVIDER_LABELS[v.provider]||v.provider));
    picked.style.display='flex';
    results.style.display='none';
    if(clearBtn)clearBtn.hidden=false;
    clearFormError();
  }

  function render(){
    results.textContent='';
    const q=input.value.trim().toLowerCase();
    const items=[];
    providers.forEach(p=>(state[p]&&state[p].results||[]).forEach(v=>items.push(v)));
    items.sort((a,b)=>{
      const an=a.name.toLowerCase(),bn=b.name.toLowerCase();
      return (an===q?0:1)-(bn===q?0:1)||(an.startsWith(q)?0:1)-(bn.startsWith(q)?0:1)||an.localeCompare(bn);
    });
    items.slice(0,12).forEach(v=>{
      const row=el('button','search-item');
      row.type='button';
      row.setAttribute('role','option');
      const main=el('span','search-item-main');
      main.append(el('b','',v.name),el('small','',[v.neighborhood,v.cuisine].filter(Boolean).join(' · ')));
      row.append(main,el('span','provider-tag',PROVIDER_LABELS[v.provider]||v.provider));
      row.addEventListener('click',()=>choose(v));
      results.appendChild(row);
    });
    const pending=providers.filter(p=>state[p]&&state[p].loading);
    const notices=providers.map(p=>state[p]&&state[p].notice).filter(Boolean);
    if(pending.length){
      results.appendChild(el('div','search-note',`Searching ${pending.map(p=>PROVIDER_LABELS[p]||p).join(' and ')}…`));
    }else if(!items.length){
      results.appendChild(el('div','search-note','No matching restaurants. Try the full name, or paste the restaurant\'s Resy or OpenTable link.'));
    }
    notices.forEach(n=>results.appendChild(el('div','search-note warn',n)));
    results.style.display='block';
  }

  function search(provider,q,mine){
    state[provider]={loading:true,results:[]};
    render();
    fetch(`/api/venues/search?provider=${encodeURIComponent(provider)}&q=${encodeURIComponent(q)}`,{cache:'no-store'})
      .then(async r=>{
        const data=await r.json().catch(()=>({}));
        if(mine!==token)return;
        if(r.status===401){location.href='/login';return;}
        state[provider]=r.ok
          ?{loading:false,results:data.results||[],notice:data.notice}
          :{loading:false,results:[],notice:data.detail||`${PROVIDER_LABELS[provider]||provider} search failed.`};
        render();
      })
      .catch(()=>{
        if(mine!==token)return;
        state[provider]={loading:false,results:[],notice:`Could not reach the app to search ${PROVIDER_LABELS[provider]||provider}.`};
        render();
      });
  }

  input.addEventListener('input',()=>{
    const mine=++token;
    Object.values(timers).forEach(clearTimeout);
    clearSelection();
    state={};
    const q=input.value.trim();
    if(clearBtn)clearBtn.hidden=!q;
    if(q.length<2){results.style.display='none';return;}
    const isLink=/resy\.com|opentable\./i.test(q);
    providers.forEach(p=>{
      timers[p]=setTimeout(()=>{if(mine===token)search(p,q,mine);},isLink?0:(SEARCH_DELAY[p]||400));
    });
  });
  input.addEventListener('keydown',e=>{
    if(e.key==='Enter'){
      e.preventDefault();
      const first=results.querySelector('.search-item');
      if(first&&results.style.display!=='none')first.click();
    }
  });
  if(clearBtn)clearBtn.addEventListener('click',()=>{
    token++;input.value='';clearSelection();results.style.display='none';clearBtn.hidden=true;input.focus();
  });
  document.querySelectorAll('[data-saved-venue]').forEach(b=>{
    b.addEventListener('click',()=>choose({
      id:b.dataset.venueId,name:b.dataset.venueName,provider:b.dataset.venueProvider||'resy',
      url_slug:b.dataset.venueSlug||'',city_slug:b.dataset.venueCity||'',
    }));
  });
}

/* ---------- watch form ---------- */
function clearFormError(){
  const box=document.querySelector('[data-form-error]');
  if(box){box.hidden=true;box.textContent='';}
}
function showFormError(text){
  const box=document.querySelector('[data-form-error]');
  if(!box)return;
  box.textContent=text;box.hidden=false;
  box.scrollIntoView({block:'center',behavior:'smooth'});
}
function isoDate(d){
  return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
}

function setupWatchForm(){
  const form=document.querySelector('[data-watch-form]');
  if(!form)return;
  const maxDates=parseInt(form.dataset.maxDates||'14',10);
  const dateStart=document.getElementById('date-start');
  const dateEnd=document.getElementById('date-end');
  const hint=document.getElementById('date-hint');
  const start=document.getElementById('time-start');
  const end=document.getElementById('time-end');
  const baseHint=hint?hint.textContent:'';

  function nights(){
    if(!dateStart.value||!dateEnd.value)return 0;
    return Math.round((new Date(dateEnd.value+'T12:00')-new Date(dateStart.value+'T12:00'))/86400000)+1;
  }
  function syncDates(){
    if(!dateStart.value)return;
    const first=new Date(dateStart.value+'T12:00');
    const last=new Date(first);last.setDate(last.getDate()+maxDates-1);
    dateEnd.min=dateStart.value;dateEnd.max=isoDate(last);
    if(!dateEnd.value||dateEnd.value<dateStart.value||dateEnd.value>dateEnd.max)dateEnd.value=dateStart.value;
    const n=nights();
    if(hint)hint.textContent=n>1?`Watching ${n} nights. You get one table: the first that fits.`:baseHint;
  }
  dateStart.addEventListener('change',syncDates);
  dateEnd.addEventListener('change',syncDates);

  function syncQuick(){
    document.querySelectorAll('[data-range-start]').forEach(b=>{
      b.classList.toggle('selected',b.dataset.rangeStart===start.value&&b.dataset.rangeEnd===end.value);
    });
  }
  document.querySelectorAll('[data-range-start]').forEach(b=>{
    b.addEventListener('click',()=>{start.value=b.dataset.rangeStart;end.value=b.dataset.rangeEnd;syncQuick();clearFormError();});
  });
  start.addEventListener('change',syncQuick);
  end.addEventListener('change',syncQuick);

  const more=form.querySelector('[data-party-more]');
  if(more){
    more.addEventListener('change',()=>{
      let hidden=form.querySelector('input[type=hidden][name=party_size]');
      if(more.value){
        form.querySelectorAll('input[type=radio][name=party_size]').forEach(r=>{r.checked=false;});
        if(!hidden){hidden=el('input');hidden.type='hidden';hidden.name='party_size';form.appendChild(hidden);}
        hidden.value=more.value;
        more.parentElement.classList.add('active');
      }
    });
    form.querySelectorAll('input[type=radio][name=party_size]').forEach(r=>r.addEventListener('change',()=>{
      const hidden=form.querySelector('input[type=hidden][name=party_size]');
      if(hidden)hidden.remove();
      more.value='';more.parentElement.classList.remove('active');
    }));
  }

  form.addEventListener('submit',event=>{
    let problem='';
    if(!document.getElementById('provider-venue-id').value.trim())problem='Pick a restaurant from the search results first.';
    else if(!dateStart.value)problem='Choose a date.';
    else if(dateEnd.value&&dateEnd.value<dateStart.value)problem='The end date must be on or after the start date.';
    else if(nights()>maxDates)problem=`One watch can cover up to ${maxDates} nights.`;
    else if(!start.value||!end.value)problem='Choose a time window.';
    else if(end.value<start.value)problem='The latest time must be after the earliest time.';
    if(problem){event.preventDefault();showFormError(problem);return;}
    const button=form.querySelector('[data-submit]');
    button.disabled=true;
    form.querySelector('[data-submit-label]').textContent='Checking for a table…';
  });
  // Coming back with the browser's Back button must not leave the button stuck.
  window.addEventListener('pageshow',()=>{
    const button=form.querySelector('[data-submit]');
    button.disabled=false;
    form.querySelector('[data-submit-label]').textContent='Find & Watch';
  });
}

/* ---------- dashboard live feed ---------- */
function setupLiveAvailability(){
  const feeds=[...document.querySelectorAll('[data-live-group]')];
  if(!feeds.length)return;
  let reloadQueued=false;

  async function refresh(feed){
    const slotsBox=feed.querySelector('.live-feed-slots');
    const timeBox=feed.querySelector('.live-feed-time');
    try{
      const r=await fetch(`/api/watch-groups/${encodeURIComponent(feed.dataset.liveGroup)}/availability`,{cache:'no-store'});
      if(r.status===401){location.href='/login';return;}
      const data=await r.json();
      if(data.status==='booked'||data.status==='inactive'){
        // The watch finished while this page was open: show the real state.
        if(!reloadQueued){reloadQueued=true;location.replace(location.pathname);}
        return;
      }
      timeBox.textContent=data.checked_at?`Checked ${data.checked_at}`:'Checking now…';
      slotsBox.textContent='';
      if(data.errors&&data.errors.length){
        slotsBox.appendChild(el('span','live-empty warn',data.errors.join(' · ')));
        if(data.action_url){
          const link=el('a','live-action','Book it yourself');
          link.href=data.action_url;link.target='_blank';link.rel='noopener';
          slotsBox.appendChild(link);
        }
        return;
      }
      if(!data.slots||!data.slots.length){
        slotsBox.appendChild(el('span','live-empty',data.checked_at?'No tables in your window yet':'Waiting for the first check'));
        return;
      }
      data.slots.forEach(slot=>{
        const date=new Date(slot.date+'T12:00:00');
        slotsBox.appendChild(el('span','live-slot',`${date.toLocaleDateString([], {month:'short',day:'numeric'})} · ${slot.label}`));
      });
    }catch(e){
      timeBox.textContent='Offline';
    }
  }

  const tick=()=>{if(!document.hidden)feeds.forEach(refresh);};
  tick();
  setInterval(tick,15000);
  document.addEventListener('visibilitychange',tick);
}

/* ---------- confirmations and busy buttons ---------- */
function setupForms(){
  document.querySelectorAll('form[data-confirm]').forEach(form=>{
    form.addEventListener('submit',event=>{
      if(!window.confirm(form.dataset.confirm))event.preventDefault();
    });
  });
  document.querySelectorAll('form[data-busy-label]').forEach(form=>{
    form.addEventListener('submit',event=>{
      if(event.defaultPrevented)return;
      const button=form.querySelector('button[type=submit]');
      if(button){button.disabled=true;button.textContent=form.dataset.busyLabel;}
    });
  });
  // Drop one-time flash text from the address bar so a reload does not repeat it.
  if(/[?&](message|error)=/.test(location.search)&&history.replaceState){
    history.replaceState(null,'',location.pathname+location.hash);
  }
}

document.addEventListener('DOMContentLoaded',()=>{
  setupVenueSearch();
  setupWatchForm();
  setupLiveAvailability();
  setupForms();
});
})();
