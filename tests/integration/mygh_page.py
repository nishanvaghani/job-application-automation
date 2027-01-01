"""A stand-in for the MyGreenhouse search page that keeps what made the real one hard:
a hidden phone-country list that also says "United States", a place list that arrives
late and still shows the previous answer, no date chosen at first, and results that
depend on what was really selected (in the address, once a date or Search is clicked)."""
import json

PLACES = {"united states": ["United States Air Force Academy, Colorado, United States", "United States"],
          "dallas, texas": ["Dallas, Texas, United States", "Lake Dallas, Texas, United States"],
          "dallas": ["Dallas, Texas, United States", "Dallas, Georgia, United States"],
          "georgia": ["Georgia", "Georgia, United States"], "london": ["London, England, United Kingdom"],
          "texas": ["Texas City, Texas, United States", "Texas, United States"],
          "remote": ["Remote, Oregon, United States"]}


def search_page(cards, delay=300, location_box=True, stale=True, ignores_location=False, date_button=True, load_ms=20,
                limit_after=0, limit_ms=1000, first_refused=False, says="Too many requests. Please wait 1 minute to scroll more."):
    """cards: (href, tags, US?, posted within a day?)
    limit_after: after this many loads, scrolling gives nothing for limit_ms. `says` is shown on
    the page; with says="" the only sign is a 429 answer from /limited."""
    data = json.dumps([list(c) for c in cards])
    return f"""<!doctype html><body>
<input placeholder='Search for a job title'>
{"<div class=select__control><div class=select__placeholder>Location</div><input id=react-select-2-input role=combobox aria-autocomplete=list></div><div id=menu class=select__menu></div>" if location_box else ""}
<button id=go>Search</button>{"<button id=dp>Date posted</button>" if date_button else ""}<div id=pop></div>
<ul style='display:none'><li role=option>Afghanistan+93</li><li role=option>United States+1</li></ul>
<div id=toast></div>
<div id=res style='height:300px;overflow:auto'></div>
<input id=react-select-10-input role=combobox aria-autocomplete=list>
<button type=submit onclick="fetch('/SUBMITTED',{{method:'POST'}})">Submit application</button>
<script>
const P={json.dumps(PLACES)}, C={data}, q=new URLSearchParams(location.search), $=i=>document.getElementById(i);
const put=()=>history.replaceState(0,'','/jobs/search?'+q);
put();
let shown=12, mark=0;
function results(){{ const all=C.filter(c=>(!(q.get('location')||'').includes('United States')||c[2])&&(q.get('date_posted')!='past_day'||c[3]))
  .map(c=>`<div data-provides='search-result'><a href='/jobs/${{c[0]}}'></a><h4>Software Engineer</h4>${{c[1].map(t=>`<span class=tag-text>${{t}}</span>`).join('')}}</div>`);
  // 12 at a time, and cards far above are taken out again, as on the real page
  const from=Math.max(0,Math.min(shown,all.length)-36);
  $('res').innerHTML=all.slice(from,shown).join('').replaceAll("result'>","result' style='height:80px'>"); total=all.length; }}
let total=0, loads=0, until=0;
function limited(){{ if(!{limit_after}) return false;
  if(until && Date.now()>until) {{ until=0; loads=0; $('toast').textContent='' }}
  if(!until && loads<{limit_after}) {{ loads++; return false }}
  until=until||Date.now()+{limit_ms}; $('toast').textContent={json.dumps(says)}; fetch('/limited{"" if says else "/429"}'); return true }}
$('res').onscroll=()=>{{ const r=$('res'); if(shown<total && !mark && r.scrollTop+r.clientHeight>r.scrollHeight-60 && !limited()) {{ mark=1; setTimeout(()=>{{shown+=12; mark=0; const t=r.scrollTop; results(); r.scrollTop=t-1}},{load_ms}) }} }};
const firstTime={json.dumps(first_refused)} && q.get('date_posted') && !sessionStorage.once;
if(firstTime) {{ sessionStorage.once=1; fetch('/limited/429') }} else setTimeout(results,200);
const box=$('react-select-2-input');
function show(list){{ $('menu').innerHTML=''; list.forEach((t,i)=>{{const d=document.createElement('div'); d.id='react-select-2-option-'+i; d.setAttribute('role','option'); d.textContent=t;
  d.onclick=()=>{{ document.querySelector('.select__placeholder').outerHTML='<div class=select__single-value>'+t+'</div>'; $('menu').innerHTML=''; {"" if ignores_location else "q.set('location',t);"} }}; $('menu').append(d)}}) }}
if(box) box.oninput=()=>{{ {"show(['Modesto, California, United States']);" if stale else ""} const v=box.value.toLowerCase(); setTimeout(()=>{{ if(box.value.toLowerCase()==v) show(P[v]||[]) }},{delay}) }};
if($('dp')) $('dp').onclick=()=>{{ $('pop').innerHTML=[['past_day','1 day'],['past_five_days','5 days'],['past_ten_days','10 days'],['past_thirty_days','30 days']]
  .map(d=>`<button role=radio id=${{d[0]}} onclick="q.set('date_posted','${{d[0]}}');put();$('pop').innerHTML=''">o</button><label for=${{d[0]}}>Within ${{d[1]}}</label>`).join('') }};
$('go').onclick=()=>{{ put(); setTimeout(results,6000) }};   // slow: the old, unfiltered list stays on screen meanwhile
</script>"""
