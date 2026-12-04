#!/usr/bin/env python3
"""cwv-audit: name the element that actually wins LCP, without chrome-devtools-mcp.

Why this exists. merge_findings.py flags lcp-breakdown-insight as INCONSISTENT
when its phases explain only a fraction of the measured LCP: the breakdown is
describing an earlier candidate than the one that won. The documented next step
is a chrome-devtools-mcp trace, which most installs do not have, so the report
stopped at "do not trust this". (Proposed by @mattmagi, issue #9.)

What it does. Loads the page with a PerformanceObserver on
largest-contentful-paint installed before any page script runs, and reports
the final candidate: selector, URL, size, loading / fetchpriority, whether it
sits inside a hidden ancestor, whether its URL is in the initial HTML, and its
render time. It splits that render time into the four LCP phases from the
navigation and resource timing entries, so the phases add up to the LCP this
probe measured. It runs several times and says so when the winning element
changes between runs.

Not a full trace and not Lighthouse's number: Lighthouse simulates throttling,
this applies DevTools throttling (4x CPU, slow 4G) on mobile. Use it to say
WHICH element to fix, and why it is late, not to quote an LCP value.

Requires playwright (pip install playwright). Usage:
  python3 lcp_probe.py https://store.com/products/x --out OUTDIR
  python3 lcp_probe.py https://store.com/ --out OUTDIR --desktop --runs 5
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter

from cls_probe import find_chrome, sync_playwright

OBSERVER = r"""
window.__lcp = [];
new PerformanceObserver((list) => {
  for (const e of list.getEntries()) window.__lcp.push(e);
}).observe({ type: 'largest-contentful-paint', buffered: true });
"""

# Runs once the page is quiet. Describes the last (winning) candidate.
REPORT = r"""
(initialHtml) => {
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
  const all = window.__lcp || [];
  if (!all.length) return null;
  const e = all[all.length - 1];
  const el = e.element;
  const lcp = e.renderTime || e.loadTime || e.startTime;
  const nav = performance.getEntriesByType('navigation')[0] || {};
  const ttfb = nav.responseStart || 0;
  const out = {
    lcp_ms: Math.round(lcp),
    candidates: all.length,
    candidate_history: all.map(c => ({t: Math.round(c.renderTime || c.loadTime || c.startTime),
                                      selector: c.element ? sel(c.element) : '(removed from DOM)',
                                      url: (c.url || '').slice(0, 160), size: c.size})),
    selector: el ? sel(el) : '(element removed from DOM)',
    tag: el ? el.tagName.toLowerCase() : null,
    url: e.url || null,
    size_px: e.size,
    render_time_ms: Math.round(e.renderTime || 0),
    load_time_ms: Math.round(e.loadTime || 0),
    render_time_hidden: !e.renderTime && !!e.loadTime,   // cross-origin image without Timing-Allow-Origin
    loading: el ? el.getAttribute('loading') : null,
    fetchpriority: el ? el.getAttribute('fetchpriority') : null,
    snippet: el ? (el.outerHTML || '').slice(0, 200) : null,
    hidden_ancestor: null,
    in_initial_html: null,
    phases: null,
  };
  if (el) {
    for (let n = el.parentElement; n && n.nodeType === 1; n = n.parentElement) {
      const cs = getComputedStyle(n);
      if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') {
        out.hidden_ancestor = sel(n) + ' (' + (cs.display === 'none' ? 'display:none'
                              : cs.visibility === 'hidden' ? 'visibility:hidden' : 'opacity:0') + ')';
        break;
      }
    }
  }
  if (e.url) {
    // Discoverable from the HTML the server sent, or only after JS / CSS ran?
    const path = new URL(e.url).pathname;
    const file = path.split('/').pop();
    out.in_initial_html = !!initialHtml && (initialHtml.includes(path) || (!!file && initialHtml.includes(file)));
    const res = performance.getEntriesByName(e.url, 'resource')[0];
    if (res && res.requestStart > 0) {
      out.phases = {
        ttfb: Math.round(ttfb),
        resource_load_delay: Math.round(Math.max(0, res.requestStart - ttfb)),
        resource_load_duration: Math.round(Math.max(0, res.responseEnd - res.requestStart)),
        element_render_delay: Math.round(Math.max(0, lcp - res.responseEnd)),
      };
      out.initiator = res.initiatorType;
    }
  } else {
    out.phases = {ttfb: Math.round(ttfb), element_render_delay: Math.round(Math.max(0, lcp - ttfb))};
  }
  return out;
}
"""

MOBILE = dict(viewport={"width": 412, "height": 823}, is_mobile=True, has_touch=True,
              device_scale_factor=2,
              user_agent=("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/151.0.0.0 Mobile Safari/537.36"))
DESKTOP = dict(viewport={"width": 1350, "height": 940}, device_scale_factor=1)


def one_run(pw, chrome, url, desktop, throttle):
    browser = pw.chromium.launch(headless=True, executable_path=chrome)
    ctx = browser.new_context(**(DESKTOP if desktop else MOBILE))
    page = ctx.new_page()
    if throttle:
        cdp = ctx.new_cdp_session(page)
        cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
        cdp.send("Network.enable")
        # Lighthouse's mobile "slow 4G" profile: 150ms RTT, 1.6Mbps down, 750Kbps up.
        cdp.send("Network.emulateNetworkConditions", {
            "offline": False, "latency": 150,
            "downloadThroughput": 1.6 * 1024 * 1024 / 8, "uploadThroughput": 750 * 1024 / 8})
    page.add_init_script(OBSERVER)
    resp = page.goto(url, wait_until="domcontentloaded", timeout=120000)
    try:
        html = resp.text() if resp else ""
    except Exception:  # noqa: BLE001
        html = ""
    try:
        page.wait_for_load_state("networkidle", timeout=45000)
    except Exception:  # noqa: BLE001
        pass
    # No scroll and no input: either one ends LCP observation early.
    page.wait_for_timeout(3000)
    data = page.evaluate(REPORT, html)
    browser.close()
    return data


def main() -> int:
    ap = argparse.ArgumentParser(description="Name the element that wins LCP")
    ap.add_argument("url")
    ap.add_argument("--out", required=True)
    ap.add_argument("--desktop", action="store_true")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--no-throttle", action="store_true",
                    help="skip 4x CPU / slow 4G (throttling is on by default for mobile)")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    throttle = not args.desktop and not args.no_throttle

    chrome = find_chrome()
    if not chrome:
        sys.exit("no Chrome binary found; set CHROME_PATH or run: playwright install chromium")
    print(f"browser: {chrome}", file=sys.stderr)

    runs = []
    with sync_playwright() as pw:
        for i in range(args.runs):
            print(f"run {i + 1}/{args.runs}", file=sys.stderr)
            runs.append(one_run(pw, chrome, args.url, args.desktop, throttle))

    ok = [r for r in runs if r]
    winners = Counter((r["selector"], r["url"]) for r in ok)
    (sel, url), n = winners.most_common(1)[0] if winners else ((None, None), 0)
    ref = next((r for r in ok if (r["selector"], r["url"]) == (sel, url)), None)
    result = {
        "url": args.url,
        "form_factor": "desktop" if args.desktop else "mobile",
        "throttled": throttle,
        "runs": runs,
        "winner": ref,
        "winner_stable": len(winners) == 1,
        "winner_count": f"{n}/{len(ok)}",
    }
    path = os.path.join(args.out, "lcp-probe.json")
    with open(path, "w") as fh:
        json.dump(result, fh, indent=2)

    if not ref:
        print("\nNo LCP entry recorded in any run.")
        return 1
    print(f"\nLCP element ({result['winner_count']} runs, "
          f"{'throttled 4x CPU / slow 4G' if throttle else 'unthrottled'}):")
    print(f"  {ref['selector']}")
    if ref["url"]:
        print(f"  url: {ref['url'][:140]}")
    print(f"  size: {ref['size_px']}px  loading={ref['loading']}  fetchpriority={ref['fetchpriority']}"
          f"  in initial HTML: {ref['in_initial_html']}")
    if ref["hidden_ancestor"]:
        print(f"  HIDDEN ANCESTOR: {ref['hidden_ancestor']}")
    print(f"  LCP per run: {', '.join(str(r['lcp_ms']) + 'ms' for r in ok)}")
    if ref["phases"]:
        print("  phases (this probe's timing; they sum to its LCP):")
        for k, v in ref["phases"].items():
            print(f"    {k:<24}{v}ms")
    elif ref["render_time_hidden"]:
        print("  phases unavailable: cross-origin image without Timing-Allow-Origin")
    if ref["loading"] == "lazy":
        print("  FIX: the LCP element is loading=lazy. Remove it (theme-rules.md, section.index).")
    if ref["url"] and ref["in_initial_html"] is False:
        print("  FIX: the LCP URL is not in the server HTML, so the preload scanner cannot find it.")
    if not result["winner_stable"]:
        print("\n  UNSTABLE: the winning element changed between runs:")
        for (s, u), c in winners.most_common():
            print(f"    {c}x  {s}  {(u or '')[:80]}")
    print(f"\nWrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
