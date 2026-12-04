"""Offline browser layout audit of the actual integrated flight card."""
from copy import deepcopy
from pathlib import Path
import runpy

from playwright.sync_api import sync_playwright
from bot.services.flight_card_integration import flight_card_html

ROOT=Path(__file__).resolve().parents[1]
fixtures=runpy.run_path(str(ROOT/"tests/test_flight_card_integration.py"))
AUDIT=r"""
() => {
  const issues=[];
  const frame=document.querySelector('.frame');
  const card=document.querySelector('.card');
  const bounds=card.getBoundingClientRect();
  if (frame.getBoundingClientRect().width!==600) issues.push('frame width');
  for (const el of card.querySelectorAll('*')) {
    if (el.closest('svg')) continue;
    const r=el.getBoundingClientRect(), css=getComputedStyle(el);
    if (!r.width || !r.height) continue;
    const text=[...el.childNodes].some(n=>n.nodeType===3 && n.textContent.trim());
    if (text && parseFloat(css.fontSize)<17) issues.push('small font: '+el.className);
    if (r.left<bounds.left-1 || r.right>bounds.right+1) issues.push('out of card: '+el.className);
    if (el.clientWidth && css.display!=='inline' && !el.classList.contains('tear')
        && el.scrollWidth>el.clientWidth+1) issues.push('overflow: '+el.className);
    if (el.clientHeight && css.overflowY==='hidden' && el.scrollHeight>el.clientHeight+1)
      issues.push('clipped: '+el.className);
  }
  for (const row of card.querySelectorAll('.price-row,.route,.stop,.conds,.flights,.ri')) {
    const children=[...row.children].filter(e=>getComputedStyle(e).position!=='absolute');
    for(let i=0;i<children.length;i++) for(let j=i+1;j<children.length;j++){
      const a=children[i].getBoundingClientRect(),b=children[j].getBoundingClientRect();
      if(Math.min(a.right,b.right)-Math.max(a.left,b.left)>1 &&
         Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top)>1)
        issues.push('overlap: '+row.className);
    }
  }
  return issues;
}
"""


def main():
    direct=fixtures["offer"]()
    multi=fixtures["complex_offer"]()
    wide=deepcopy(multi)
    wide["price"]["amount"]=9999999.99
    wide["legs"][0]["segments"][0]["from"]={
        "city_name":"Петропавловск-Камчатский",
        "name":"Международный аэропорт очень длинное название",
        "iata":"PKC","terminal":"Международный"}
    negative=fixtures["offer"]()
    negative["legs"][0]["segments"][0].update(
        departure_at=fixtures["DAY"]+"T01:00:00+12:00",
        arrival_at="2027-01-09T18:00:00-10:00")
    unknown=deepcopy(multi)
    unknown["legs"][0]["segments"][0].pop("connection")
    unknown["legs"][0]["segments"][1].pop("conditions")
    overnight=fixtures["offer"]()
    segments=overnight["legs"][0]["segments"]
    day=fixtures["DAY"]
    segments[0].update({"from":"Минск — Национальный аэропорт Минск (MSQ)","to":"Москва — Внуково (VKO), терм. A",
                        "departure_at":day+"T18:20:00+03:00","arrival_at":day+"T19:55:00+03:00",
                        "voyage_no":"DP-968","duration_min":95})
    segments.append(fixtures["segment"]("Москва — Внуково (VKO), терм. A","Анталья, AYT",
                    "2027-01-11T11:20:00+03:00","2027-01-11T16:30:00+03:00","DP-839"))
    overnight["legs"][0]["duration_min"]=405
    cases=[("direct",direct,None),("overnight",overnight,None),("roundtrip",fixtures["round_trip"](),None),
           ("multi-compact",multi,"compact"),("multi-detail",multi,"detailed"),
           ("wide-price",wide,"compact"),("long-detail",wide,"detailed"),
           ("previous-day",negative,"compact"),("unknown-fare",unknown,"compact")]
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        try:
            page=browser.new_page(viewport={"width":600,"height":900},device_scale_factor=2)
            page.route("**/*",lambda route:route.abort())
            for name,row,mode in cases:
                page.set_content(flight_card_html(row,fixtures["CTX"],mode))
                page.evaluate("document.fonts.ready")
                issues=page.evaluate(AUDIT)
                assert not issues,(name,issues)
                if name in ("direct","overnight"):
                    if name=="overnight":
                        assert "15 ч 25 мин" in page.locator(".frame").inner_text()
                    frame=page.locator(".frame").bounding_box()
                    assert frame and frame["height"]*4<=frame["width"]*5,(name,frame)
                print("PASS layout:",name)
        finally:
            browser.close()


if __name__=="__main__":
    main()
