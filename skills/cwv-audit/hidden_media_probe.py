#!/usr/bin/env python3
"""cwv-audit: find media that downloads but is never shown.

Why this exists. On Shopify themes the largest avoidable bytes are often images
and videos for elements the visitor never sees: a desktop-only gallery that is
display:none on mobile but still eager, paired desktop/mobile hero <img>s each
hidden by a `small--hide` / `medium-up--hide` class on the other breakpoint, a
hidden <video autoplay> copy of the product video. No Lighthouse insight says
"this element is not visible"; image-delivery-insight at best calls the file
oversized. (Proposed by @mattmagi, issue #5.)

What it does. Loads the page at a mobile and a desktop viewport, scrolls so lazy
media gets its chance to load, then lists every <img> and <video> whose source
transferred bytes while the element or an ancestor is display:none,
visibility:hidden, or zero-sized. A URL that a visible element also uses is not
counted: those bytes were needed anyway.

Bytes are the encoded response body as the browser received it (summed over
range requests for video). Every row is attributed to its owner through
shopify-apps.json, the same way merge_findings.py attributes scripts.

Requires playwright (pip install playwright). Usage:
  python3 hidden_media_probe.py https://store.com/products/x --out OUTDIR
  python3 hidden_media_probe.py https://store.com/ --out OUTDIR --mobile-only
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from cls_probe import find_chrome, sync_playwright
from merge_findings import attribute, load_apps

VIEWPORTS = {
    "mobile": dict(viewport={"width": 412, "height": 823}, is_mobile=True, has_touch=True,
                   device_scale_factor=2,
                   user_agent=("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                               "(KHTML, like Gecko) Chrome/151.0.0.0 Mobile Safari/537.36")),
    "desktop": dict(viewport={"width": 1366, "height": 900}, device_scale_factor=1),
}

# Runs in the page after load and scroll. For each <img>/<video> with a source,
# reports the source URL(s) the element actually used and why it is not visible.
COLLECT = r"""
() => {
  function sel(el) {
    const parts = [];
    let depth = 0;
    while (el && el.nodeType === 1 && depth < 4) {
      let s = el.tagName.toLowerCase();
      if (el.id) { parts.unshift(s + '#' + el.id); break; }
      if (el.className && typeof el.className === 'string') {
        const c = el.className.trim().split(/\s+/).slice(0, 2).join('.');
        if (c) s += '.' + c;
      }
      parts.unshift(s);
      el = el.parentElement; depth++;
    }
    return parts.join(' > ');
  }
  function hiddenBy(el) {
    for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
      const cs = getComputedStyle(n);
      if (cs.display === 'none') return {reason: 'display:none', on: sel(n),
                                         classes: (typeof n.className === 'string' ? n.className : '').slice(0, 120)};
    }
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.visibility === 'collapse')
      return {reason: 'visibility:hidden', on: sel(el), classes: ''};
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return {reason: 'zero-sized', on: sel(el), classes: ''};
    return null;
  }
  const out = [];
  for (const el of document.querySelectorAll('img, video')) {
    const urls = new Set();
    if (el.currentSrc) urls.add(el.currentSrc);
    if (el.tagName === 'VIDEO') {
      if (el.poster) urls.add(new URL(el.poster, location.href).href);
      for (const s of el.querySelectorAll('source[src]')) urls.add(new URL(s.getAttribute('src'), location.href).href);
    } else if (!el.currentSrc && el.src) {
      urls.add(el.src);
    }
    if (!urls.size) continue;
    out.push({
      tag: el.tagName.toLowerCase(),
      selector: sel(el),
      loading: el.getAttribute('loading'),
      autoplay: el.tagName === 'VIDEO' ? el.autoplay : null,
      preload: el.tagName === 'VIDEO' ? el.getAttribute('preload') : null,
      urls: [...urls],
      hidden: hiddenBy(el),
    });
  }
  return out;
}
"""


def norm(url: str) -> str:
    return url.split("#")[0]


def probe(pw, chrome, url, vp_name, steps):
    browser = pw.chromium.launch(headless=True, executable_path=chrome)
    ctx = browser.new_context(**VIEWPORTS[vp_name])
    page = ctx.new_page()
    bytes_by_url: dict[str, int] = {}

    def on_finished(req):
        if req.resource_type not in ("image", "media"):
            return
        try:
            body = req.sizes().get("responseBodySize") or 0
        except Exception:  # noqa: BLE001  request torn down mid-flight
            return
        bytes_by_url[norm(req.url)] = bytes_by_url.get(norm(req.url), 0) + body

    page.on("requestfinished", on_finished)
    page.goto(url, wait_until="domcontentloaded", timeout=90000)
    try:
        page.wait_for_load_state("networkidle", timeout=25000)
    except Exception:  # noqa: BLE001
        pass
    for i in range(steps):
        page.evaluate(f"window.scrollTo(0, document.body.scrollHeight * {(i + 1) / steps})")
        page.wait_for_timeout(700)
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(2500)
    elements = page.evaluate(COLLECT)
    browser.close()

    visible_urls = {norm(u) for e in elements if not e["hidden"] for u in e["urls"]}
    rows, blob_hidden = [], 0
    for e in elements:
        if not e["hidden"]:
            continue
        for u in e["urls"]:
            if u.startswith("blob:"):
                blob_hidden += 1   # MSE stream: the bytes are not tied to this URL
                continue
            b = bytes_by_url.get(norm(u), 0)
            if not b:
                continue           # hidden but never downloaded: no cost
            rows.append({
                "viewport": vp_name,
                "tag": e["tag"],
                "selector": e["selector"],
                "url": u,
                "bytes": b,
                "hidden_reason": e["hidden"]["reason"],
                "hidden_on": e["hidden"]["on"],
                "hidden_classes": e["hidden"]["classes"],
                "loading": e["loading"],
                "autoplay": e["autoplay"],
                "also_visible": norm(u) in visible_urls,
            })
    return rows, blob_hidden, len(elements)


def main() -> int:
    ap = argparse.ArgumentParser(description="Find media that downloads but is never shown")
    ap.add_argument("url")
    ap.add_argument("--out", required=True)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--mobile-only", action="store_true")
    g.add_argument("--desktop-only", action="store_true")
    ap.add_argument("--steps", type=int, default=10, help="scroll steps (lets lazy media load)")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    vps = ["mobile"] if args.mobile_only else ["desktop"] if args.desktop_only else ["mobile", "desktop"]
    apps = load_apps()
    chrome = find_chrome()
    if not chrome:
        sys.exit("no Chrome binary found; set CHROME_PATH or run: playwright install chromium")
    print(f"browser: {chrome}", file=sys.stderr)

    result = {"url": args.url, "viewports": {}}
    with sync_playwright() as pw:
        for vp in vps:
            rows, blob_hidden, n_el = probe(pw, chrome, args.url, vp, args.steps)
            for r in rows:
                a = attribute([r["url"]], "", apps)
                r["owner"], r["app"] = a["owner"], a["app"]
            # One row per URL. A <video> poster and the fallback <img> inside it
            # are often the same file; counting it twice would inflate the total.
            wasted = {}
            for r in rows:
                if r["also_visible"]:
                    continue
                if r["url"] in wasted:
                    wasted[r["url"]]["other_elements"].append(r["selector"])
                else:
                    wasted[r["url"]] = {**r, "other_elements": []}
            wasted = sorted(wasted.values(), key=lambda r: -r["bytes"])
            result["viewports"][vp] = {
                "media_elements": n_el,
                "hidden_and_downloaded": wasted,
                "hidden_but_url_also_visible": [r for r in rows if r["also_visible"]],
                "hidden_mse_streams": blob_hidden,
                "wasted_kb": round(sum(r["bytes"] for r in wasted) / 1024),
            }

    path = os.path.join(args.out, "hidden-media.json")
    with open(path, "w") as fh:
        json.dump(result, fh, indent=2)

    for vp, v in result["viewports"].items():
        print(f"\n{vp}: {len(v['hidden_and_downloaded'])} hidden element(s) downloaded "
              f"{v['wasted_kb']}KB ({v['media_elements']} img/video elements checked)")
        for r in v["hidden_and_downloaded"][:15]:
            why = f"{r['hidden_reason']} on {r['hidden_on']}"
            if r["hidden_classes"]:
                why += f" [class: {r['hidden_classes'][:60]}]"
            print(f"  {round(r['bytes'] / 1024):>6}KB  <{r['tag']}> {r['selector'][:80]}")
            print(f"          {why}")
            if r["other_elements"]:
                print(f"          (+{len(r['other_elements'])} more hidden element(s) using this file)")
            print(f"          {r['url'][:110]}  [{r['app']} / {r['owner']}]")
        if len(v["hidden_and_downloaded"]) > 15:
            print(f"  ... and {len(v['hidden_and_downloaded']) - 15} more in {path}")
        if v["hidden_mse_streams"]:
            print(f"  {v['hidden_mse_streams']} hidden <video> streamed via MSE (blob: URL); "
                  "bytes not attributable here, check the network panel")
    print(f"\nWrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
