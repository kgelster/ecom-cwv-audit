#!/usr/bin/env python3
"""cwv-audit stage 2: compress raw Lighthouse output into findings a model can read.

One Lighthouse run against a real storefront is ~1.6MB of JSON. A three-URL,
three-run scan is ~15MB. Reading that into a context window is both wasteful and
worse than useless, because the signal is a few dozen numbers.

This script reduces it to findings.json plus summary.md, ranked by estimated
milliseconds saved, with every third-party cost attributed to the app that owns
it. The model reads those two files and nothing else.

Written against Lighthouse 13 INSIGHT audits. Lighthouse 13 removed the legacy
audit ids (offscreen-images, uses-rel-preload, render-blocking-resources, ...)
from the report AND from the JSON, so a parser written from memory silently
finds nothing and reports a clean site. Every id below was read out of a real
13.4.1 report, not recalled, and re-checked against 13.5.0.

Three non-insight diagnostics survived the cut and still carry per-script
evidence no insight reports: unused-javascript, bootup-time and
total-byte-weight. They are parsed by id (DIAGNOSTICS) and every row is
attributed to the app that shipped the script. unsized-images is parsed the
same way, attributed by DOM fingerprint first, because an app widget's <img>
is usually served from cdn.shopify.com and its URL alone says "theme".

Image rows carry a truncated nodeSnippet. That one line usually shows the
Liquid problem directly: src on the original file, leftover data-src, no
width/height.

Three best-practices audits ride along on the same runs (scan.sh adds them
with --only-audits): errors-in-console, deprecations and third-party-cookies.
They never enter the millisecond ranking. They are listed per page, attributed
by source URL, so a costly app that is also throwing errors is visible as one
line in the report.

Stdlib only. No pip installs.

Usage:
  python3 merge_findings.py OUTDIR
  python3 merge_findings.py CANDIDATE_DIR --compare BASELINE_DIR
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import statistics
import sys

MAX_NODES = 5          # sample instances per finding; the rest are counted, not listed
MAX_THIRD_PARTIES = 12

HERE = os.path.dirname(os.path.abspath(__file__))

# Lab metrics worth tracking. INP is deliberately absent: Lighthouse in
# navigation mode does not emit interaction-to-next-paint at all. TBT is a lab
# proxy for responsiveness, and it is not INP.
METRICS = {
    "largest-contentful-paint": ("LCP", "ms", 2500, 4000),
    "cumulative-layout-shift": ("CLS", "", 0.10, 0.25),
    "total-blocking-time": ("TBT", "ms", 200, 600),
    "first-contentful-paint": ("FCP", "ms", 1800, 3000),
    "speed-index": ("SI", "ms", 3400, 5800),
    "server-response-time": ("TTFB", "ms", 800, 1800),
}

SEVERITY_MS = ((500, "P0"), (150, "P1"))   # by estimated savings

# Legacy (non-insight) audits still emitted by Lighthouse 13.5 whose rows are
# per-script. Parsed by exact id; everything else legacy is ignored.
DIAGNOSTICS = ("unused-javascript", "bootup-time", "total-byte-weight", "unsized-images")

SNIPPET_CHARS = 160    # nodeSnippet length on image rows

# Best-practices audits scan.sh collects alongside performance. Not scored into
# the ranking; reported per page with each entry attributed to its owner.
CONSOLE_AUDITS = ("errors-in-console", "deprecations", "third-party-cookies")

# Request failures that a DNS filter, VPN or ad blocker on the measuring host
# produces. They read as "the app is broken" when the app was never reached.
LOCAL_BLOCK_ERRORS = ("ERR_CONNECTION_REFUSED", "ERR_NAME_NOT_RESOLVED",
                      "ERR_BLOCKED_BY_CLIENT", "ERR_ADDRESS_INVALID")

# Same-URL repeats below this many KB (icons, beacons) are not reported.
REPEAT_MIN_KB = 20
REPEAT_TYPES = ("Script", "Stylesheet", "Image", "Font")
# Video files below this many KB are not reported.
VIDEO_MIN_KB = 500

# Lighthouse's own pass line. Used for the do-not-regress list.
PASS_SCORE = 0.9
SCORED_MODES = ("binary", "numeric", "metricSavings")

# Lighthouse warns about a slow host below this benchmarkIndex
# (core/gather/driver/environment.js, SLOW_CPU_BENCHMARK_INDEX_THRESHOLD).
SLOW_HOST_BENCHMARK = 1000

# Link preloads (rel=preload and rel=modulepreload) counted from network-requests.
# Shopify sends at most 10 preload Link headers per response (theme-rules.md,
# preload budget). Past that, every extra preload competes with the LCP image.
PRELOAD_BUDGET = 10
PRELOAD_P1 = 20


def rate(label: str, value) -> str:
    for _, (lbl, _u, good, poor) in METRICS.items():
        if lbl == label and value is not None:
            return "good" if value <= good else ("poor" if value > poor else "needs-improvement")
    return "n/a"


def load_apps() -> list:
    path = os.path.join(HERE, "shopify-apps.json")
    try:
        with open(path) as fh:
            data = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        print(f"WARN could not load shopify-apps.json ({exc}); attribution disabled", file=sys.stderr)
        return []
    rows = []
    for section in ("first_party", "apps", "analytics_and_payment"):
        rows.extend(data.get(section) or [])
    # Longest match first so 'klaviyo-media.com' beats 'klaviyo.com'.
    rows.sort(key=lambda r: max((len(m) for m in r.get("match", [])), default=0), reverse=True)
    return rows


def unproxy(url: str) -> str:
    """cdn.shopify.com/proxy/<hash>/<host>/... is Shopify's CDN in front of an
    app's own file. The host inside the path is the owner, not the theme."""
    return re.sub(r"cdn\.shopify\.com/proxy/[0-9a-f]+/", "", str(url))


def attribute(urls: list, entity: str, apps: list) -> dict:
    """Attribute a third-party group to a Shopify app.

    Match on request hostname, not on the entity name. Lighthouse's entity
    names come from third-party-web and are sometimes wrong for Shopify
    ecosystem scripts: cdn.ywxi.net (TrustedSite) reports as 'Tencent'.
    """
    blob = " ".join(unproxy(u) for u in urls).lower()
    for row in apps:
        for needle in row.get("match", []):
            if needle.lower() in blob:
                return {
                    "app": row.get("app") or row.get("entity"),
                    "owner": row.get("owner", "unknown"),
                    "surface": row.get("surface", "none"),
                    "route": row.get("route", ""),
                    "perf_notes": row.get("perf_notes", ""),
                    "matched_on": needle,
                }
    return {
        "app": entity or "unidentified third party",
        "owner": "unknown",
        "surface": "none",
        "route": "Not in shopify-apps.json. Identify the vendor from the request hostname "
                 "before recommending a fix, and add it to the table once identified.",
        "perf_notes": "",
        "matched_on": None,
    }


def attribute_node(node, url, apps) -> dict:
    """Attribute a DOM row: app fingerprint in the selector or snippet first, URL second.

    Apps render inside theme sections and serve product images from the Shopify
    CDN, so a Rebuy widget's <img> has a cdn.shopify.com URL. Matching the URL
    alone would call it theme markup.
    """
    node = node if isinstance(node, dict) else {}
    blob = f"{node.get('selector') or ''} {node.get('snippet') or ''}".lower()
    for row in apps:
        for needle in row.get("dom", []):
            if needle in blob:
                return {"app": row.get("app") or row.get("entity"),
                        "owner": row.get("owner", "unknown"),
                        "surface": row.get("surface", "none"),
                        "route": row.get("route", ""), "matched_on": f"dom:{needle}"}
    if url and str(url).startswith("http"):
        return attribute([str(url)], "", apps)
    return {"app": "unattributed", "owner": "unknown", "surface": "none",
            "route": "", "matched_on": None}


def snippet_of(node, url=""):
    """Truncated nodeSnippet, or a note when Lighthouse tied the URL to the wrong node.

    Lighthouse sometimes pins an image URL to an unrelated node (a <script> in
    <head>, a section wrapper). That happens for CSS backgrounds and images
    created from JS. Printing that snippet as "the <img>" would mislead.
    """
    if not isinstance(node, dict) or not node.get("snippet"):
        return None
    snip = " ".join(str(node["snippet"]).split())
    tag = snip[1:].split(" ", 1)[0].split(">", 1)[0].lower()
    fname = str(url).split("?")[0].rsplit("/", 1)[-1][:20]
    if tag not in ("img", "video", "source", "picture", "image", "svg") and not (fname and fname in snip):
        return f"(node is <{tag}>, not the image: CSS background or JS-created image)"
    return snip[:SNIPPET_CHARS] + ("..." if len(snip) > SNIPPET_CHARS else "")


def ex_images(audit, apps):
    """image-delivery-insight with selector, owner and snippet per row."""
    rows = _flatten_rows(audit.get("details") or {})
    ev, owners = [], set()
    for row in rows[:MAX_NODES]:
        node, url = row.get("node"), str(row.get("url") or "")
        snip = snippet_of(node, url)
        # A node Lighthouse pinned to the wrong element must not drive attribution.
        trusted = node if snip and not snip.startswith("(node is") else None
        attr = attribute_node(trusted, url, apps)
        owners.add(attr["owner"])
        bits = [url[:110], f"wastedBytes={round((row.get('wastedBytes') or 0) / 1024)}KB",
                f"{attr['app']} [{attr['owner']}]"]
        ev.append(" | ".join(bits))
        if snip:
            ev.append(f"  {snip}")
    extra = len(rows) - MAX_NODES
    if extra > 0:
        ev.append(f"... and {extra} more")
    owner = owners.pop() if len(owners) == 1 else ("mixed" if owners else "theme")
    return audit.get("title", "issue"), ev, owner


# --- insight extractors ------------------------------------------------------
# Each returns (headline, [evidence strings]).

def _nodes(items, key="node"):
    out = []
    for it in items or []:
        node = it.get(key) if isinstance(it, dict) else None
        if isinstance(node, dict) and node.get("type") == "node":
            out.append(node)
    return out


def ex_lcp_breakdown(audit):
    items = (audit.get("details") or {}).get("items") or []
    phases, element = [], None
    for it in items:
        if it.get("type") == "table":
            for row in it.get("items") or []:
                if "subpart" in row:
                    phases.append((row.get("label", row["subpart"]), row.get("duration")))
        elif it.get("type") == "node":
            element = it
    total = sum(d for _, d in phases if isinstance(d, (int, float))) or 1
    ev = [f"{lbl}: {round(d)}ms ({round(100 * d / total)}%)" for lbl, d in phases
          if isinstance(d, (int, float))]
    if element:
        ev.append(f"LCP element: {element.get('selector')}")
        if element.get("nodeLabel"):
            ev.append(f"  label: {str(element['nodeLabel'])[:120]}")
    worst = max(((lbl, d) for lbl, d in phases if isinstance(d, (int, float))),
                key=lambda p: p[1], default=(None, 0))
    head = f"LCP dominated by {worst[0]} ({round(worst[1])}ms)" if worst[0] else "LCP breakdown"
    return head, ev


def ex_cls_culprits(audit):
    """Details is a list of tables, one per shift cluster.

    The same element usually appears in several clusters, so collapse by
    selector and keep its worst score. Listing 'div#main' three times reads as
    three problems when it is one.
    """
    items = (audit.get("details") or {}).get("items") or []
    worst, by_selector = 0.0, {}
    for tbl in items:
        for row in (tbl.get("items") or []):
            node, score = row.get("node"), row.get("score")
            if isinstance(score, (int, float)):
                worst = max(worst, score)
            if isinstance(node, dict) and node.get("type") == "node":
                sel = node.get("selector") or "(unknown)"
                s = score if isinstance(score, (int, float)) else 0.0
                by_selector[sel] = max(by_selector.get(sel, 0.0), s)
    ranked = sorted(by_selector.items(), key=lambda kv: -kv[1])[:MAX_NODES]
    ev = [f"{round(s, 3)} <- {sel}" for sel, s in ranked]
    return f"Layout shift, worst cluster {round(worst, 3)}", ev


def ex_checklist(audit):
    items = (audit.get("details") or {}).get("items") or {}
    failed = [v.get("label", k) for k, v in items.items()
              if isinstance(v, dict) and v.get("value") is False]
    passed = [v.get("label", k) for k, v in items.items()
              if isinstance(v, dict) and v.get("value") is True]
    head = failed[0] if failed else "Document latency checks passed"
    return head, [f"FAIL {f}" for f in failed] + [f"ok   {p}" for p in passed]


def _flatten_rows(det):
    """Return data rows from a details blob.

    Insight details come as type=table (rows directly) or type=list (rows nested
    one level down inside sub-tables). Without the list case, forced-reflow and
    network-dependency-tree render as empty findings.
    """
    items = det.get("items") or []
    if det.get("type") != "list":
        return items
    rows = []
    for sub in items:
        if isinstance(sub, dict) and sub.get("type") == "table":
            rows.extend(sub.get("items") or [])
        elif isinstance(sub, dict) and sub.get("type") == "node":
            rows.append({"node": sub})
    return rows


def ex_table(audit, cols=("url", "wastedBytes", "wastedMs", "totalBytes")):
    det = audit.get("details") or {}
    rows = _flatten_rows(det)
    ev = []
    for row in rows[:MAX_NODES]:
        bits = []
        node = row.get("node")
        if isinstance(node, dict) and node.get("selector"):
            bits.append(str(node["selector"])[:90])
        for c in cols:
            v = row.get(c)
            if isinstance(v, (int, float)) and v:
                unit = "KB" if "Bytes" in c else "ms"
                val = round(v / 1024) if "Bytes" in c else round(v)
                bits.append(f"{c}={val}{unit}")
            elif c == "url" and row.get("url"):
                bits.append(str(row["url"])[:110])
        if bits:
            ev.append(" | ".join(bits))
    extra = len(rows) - MAX_NODES
    if extra > 0:
        ev.append(f"... and {extra} more")
    return audit.get("title", "issue"), ev


def _page_key(u: str) -> str:
    """Scheme, host and path, no query or trailing slash."""
    return str(u or "").split("?")[0].split("#")[0].rstrip("/")


def diagnostic_finding(audit_id, audit, apps, page_url=""):
    """Per-script diagnostic with each row attributed to the owning app.

    unused-javascript and bootup-time name the exact bundle, which is what turns
    'too much JS' into 'GTM container X ships 93KB it never runs'. Rows are
    already sorted by Lighthouse, heaviest first.
    """
    rows = ((audit.get("details") or {}).get("items") or [])
    ev, owners = [], set()
    # The requested URL and, after a market or locale redirect, the final one.
    pages = {page_url} if isinstance(page_url, str) else set(page_url or ())
    pages = {_page_key(p) for p in pages if p}
    for row in rows[:MAX_NODES]:
        url = str(row.get("url") or "")
        if audit_id == "unsized-images":
            node = row.get("node")
            attr = attribute_node(node, url, apps)
            owners.add(attr["owner"])
            sel = (node or {}).get("selector") or "(no selector)"
            ev.append(f"{str(sel)[:90]} | {url[:110] or '(no url)'} | {attr['app']} [{attr['owner']}]")
            snip = snippet_of(node, url)
            if snip:
                ev.append(f"  {snip}")
            continue
        if audit_id == "unused-javascript":
            cost = (f"{round((row.get('wastedBytes') or 0) / 1024)}KB unused "
                    f"of {round((row.get('totalBytes') or 0) / 1024)}KB")
        elif audit_id == "bootup-time":
            cost = (f"{round(row.get('total') or 0)}ms CPU "
                    f"({round(row.get('scripting') or 0)}ms eval, "
                    f"{round(row.get('scriptParseCompile') or 0)}ms parse)")
        else:
            cost = f"{round((row.get('totalBytes') or 0) / 1024)}KB"
        if pages and _page_key(url) in pages:
            # Inline <script> in the HTML. Could be theme code or an app embed
            # injected through theme.liquid; the URL alone cannot say which.
            who = "inline scripts in the HTML document [theme or app embed]"
            owners.add("unknown")
        elif url.startswith("http"):
            attr = attribute([url], "", apps)
            who = f"{attr['app']} [{attr['owner']}]"
            owners.add(attr["owner"])
        else:
            who = "not attributable to a URL"
            owners.add("unknown")
        ev.append(f"{url[:110] or '(no url)'} | {cost} | {who}")
    extra = len(rows) - MAX_NODES
    if extra > 0:
        ev.append(f"... and {extra} more")
    sv = savings_ms(audit)
    return {
        "id": audit_id,
        "title": audit.get("title", audit_id),
        "headline": audit.get("displayValue") or audit.get("title", audit_id),
        "severity": severity(sv, audit.get("score")),
        "estimated_savings_ms": round(sv),
        "score": audit.get("score"),
        "owner": owners.pop() if len(owners) == 1 else "mixed",
        "evidence": ev,
    }


EXTRACTORS = {
    "lcp-breakdown-insight": ex_lcp_breakdown,
    "cls-culprits-insight": ex_cls_culprits,
    "document-latency-insight": ex_checklist,
}


def extract(audit_id, audit, apps=None):
    if audit_id == "image-delivery-insight":
        return ex_images(audit, apps or [])
    fn = EXTRACTORS.get(audit_id)
    if fn:
        return fn(audit)
    return ex_table(audit)


def savings_ms(audit) -> float:
    ms = audit.get("metricSavings") or {}
    vals = [v for v in ms.values() if isinstance(v, (int, float))]
    return float(max(vals)) if vals else 0.0


def severity(sv: float, score) -> str:
    for threshold, sev in SEVERITY_MS:
        if sv >= threshold:
            return sev
    return "P2" if (score is not None and score < 1) else "P3"


# --- per-URL aggregation -----------------------------------------------------

def read_reports(outdir: str):
    """Group Lighthouse reports by URL index. Returns (per_url, unscanned)."""
    urls = {}
    tsv = os.path.join(outdir, "urls.tsv")
    if os.path.exists(tsv):
        with open(tsv) as fh:
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                if len(parts) == 2:
                    urls[parts[0]] = parts[1]

    grouped = {}
    for path in sorted(glob.glob(os.path.join(outdir, "lh-*.json"))):
        base = os.path.basename(path)[3:]           # strip 'lh-'
        idx = base.split("-", 1)[0]
        try:
            with open(path) as fh:
                doc = json.load(fh)
        except Exception as exc:  # noqa: BLE001
            print(f"WARN unreadable {base}: {exc}", file=sys.stderr)
            continue
        if doc.get("runtimeError"):
            print(f"WARN {base} has runtimeError: "
                  f"{(doc['runtimeError'] or {}).get('code')}", file=sys.stderr)
            continue
        grouped.setdefault(idx, []).append(doc)

    unscanned = [(i, u) for i, u in urls.items() if i not in grouped]
    return urls, grouped, unscanned


def summarise_url(url, docs):
    """Median + spread per metric, plus findings from the highest-scoring run."""
    out = {"url": url, "runs": len(docs), "metrics": {}, "findings": []}

    scores = [(d.get("categories", {}).get("performance") or {}).get("score")
              for d in docs]
    scores = [round(s * 100) for s in scores if isinstance(s, (int, float))]
    if scores:
        out["performance_score"] = {
            "median": round(statistics.median(scores)),
            "min": min(scores), "max": max(scores),
            "spread": max(scores) - min(scores),
        }

    for audit_id, (label, unit, _g, _p) in METRICS.items():
        vals = []
        for d in docs:
            a = (d.get("audits") or {}).get(audit_id) or {}
            v = a.get("numericValue")
            if isinstance(v, (int, float)):
                vals.append(v)
        if not vals:
            continue
        med = statistics.median(vals)
        out["metrics"][label] = {
            "median": round(med, 3) if unit == "" else round(med),
            "min": round(min(vals), 3) if unit == "" else round(min(vals)),
            "max": round(max(vals), 3) if unit == "" else round(max(vals)),
            "spread": round(max(vals) - min(vals), 3) if unit == "" else round(max(vals) - min(vals)),
            "unit": unit,
            "rating": rate(label, med),
        }

    # INP is structurally unavailable here. Say so rather than omitting it,
    # because an omitted metric reads as a passing metric.
    has_inp = any(((d.get("audits") or {}).get("interaction-to-next-paint") or {}).get("numericValue")
                  is not None for d in docs)
    out["inp"] = {
        "available": has_inp,
        "note": "" if has_inp else
                "Lighthouse navigation mode does not measure INP. TBT is a lab proxy, not INP. "
                "INP is Undetermined from this scan: get it from field data (field.py) or from "
                "a scripted interaction trace via chrome-devtools-mcp.",
    }

    out["run_warnings"], out["redirected"] = run_validity(url, docs)
    out["audit_states"] = audit_states(docs)
    bench = [(d.get("environment") or {}).get("benchmarkIndex") for d in docs]
    bench = [b for b in bench if isinstance(b, (int, float))]
    if bench:
        out["benchmark_index"] = {"median": round(statistics.median(bench)),
                                  "min": round(min(bench)), "max": round(max(bench))}

    # Findings come from the median-scoring run so evidence matches the numbers.
    ranked_docs = sorted(
        docs, key=lambda d: (d.get("categories", {}).get("performance") or {}).get("score") or 0)
    ref = ranked_docs[len(ranked_docs) // 2]
    apps = load_apps()
    ref_metrics = ((((ref.get("audits") or {}).get("metrics") or {}).get("details") or {})
                   .get("items") or [{}])[0]
    out["observed_lcp_ms"] = ref_metrics.get("observedLargestContentfulPaint")
    out["weight"], out["main_thread"] = page_weight(ref)
    out["repeat_fetches"], out["video_bytes"] = repeat_fetches(ref, apps)

    for audit_id, audit in sorted((ref.get("audits") or {}).items()):
        if audit_id in DIAGNOSTICS:
            if audit.get("score") is not None and audit["score"] < 1:
                page_urls = {url, ref.get("finalDisplayedUrl"), ref.get("finalUrl")}
                out["findings"].append(diagnostic_finding(audit_id, audit, apps, page_urls))
            continue
        if not audit_id.endswith("-insight"):
            continue
        score = audit.get("score")
        sv = savings_ms(audit)
        det = audit.get("details") or {}
        if det.get("type") is None and score is None:
            continue                       # e.g. inp-breakdown-insight with no interactions

        # third-parties-insight scores 1 with no metricSavings even when it has
        # found seconds of third-party main-thread work. It carries the whole
        # ownership story, so it is never filtered on score.
        if audit_id == "third-parties-insight":
            tp = third_party_finding(audit, apps)
            if tp["third_parties"]:
                out["findings"].append(tp)
            continue

        # Cache-Control on a vendor's host is not theme work. Split by owner so
        # a P0 made of Amazon, Meta and Afterpay files does not read as a theme fix.
        if audit_id == "cache-insight":
            if not (score == 1 and sv == 0):
                out["findings"].extend(cache_findings(audit, apps))
            continue

        if score == 1 and sv == 0 and audit_id != "lcp-breakdown-insight":
            continue                       # passing and nothing to save

        res = extract(audit_id, audit, apps)
        head, ev = res[0], res[1]
        owner = res[2] if len(res) > 2 else "theme"
        # A finding with no savings and no evidence is noise, not a finding.
        if not ev and sv == 0 and audit_id != "lcp-breakdown-insight":
            continue
        out["findings"].append({
            "id": audit_id,
            "title": audit.get("title", audit_id),
            "headline": head,
            "severity": severity(sv, score),
            "estimated_savings_ms": round(sv),
            "score": score,
            "owner": owner,
            "evidence": ev[:2 * MAX_NODES + 3],
        })

    out["console"] = console_findings(docs, url, apps)
    _link_console_to_cost(out)
    _check_lcp_consistency(out)
    out["findings"].sort(key=lambda f: (-f.get("estimated_savings_ms", 0), f.get("severity", "P3")))
    pf = preload_finding(ref, apps)        # no ms estimate, so it goes after the ranked ones
    if pf:
        out["findings"].append(pf)
    return out


def page_weight(doc):
    """Bytes and requests by resource type, and main-thread time by category.

    Both are in every report (resource-summary, mainthread-work-breakdown) and
    answer the first triage question faster than any insight: is this page
    heavy because of media, images or script, and is the main thread busy
    running script or doing layout and paint (a looping video, a carousel)?
    """
    audits = doc.get("audits") or {}
    rs = ((audits.get("resource-summary") or {}).get("details") or {}).get("items") or []
    weight = [{"type": i.get("resourceType"), "requests": i.get("requestCount") or 0,
               "kb": round((i.get("transferSize") or 0) / 1024)} for i in rs]
    mt = ((audits.get("mainthread-work-breakdown") or {}).get("details") or {}).get("items") or []
    main = [{"group": i.get("groupLabel") or i.get("group"), "ms": round(i.get("duration") or 0)}
            for i in mt]
    return weight, main


def repeat_fetches(doc, apps):
    """The same URL downloaded more than once on one page, and video bytes per file.

    duplicated-javascript-insight compares bundled modules, so one script URL
    loaded twice by two integrations (an app block plus a leftover theme
    snippet) passes it. Video arrives as playlist and segment requests with
    different URLs, so it is grouped by file instead.
    """
    items = (((doc.get("audits") or {}).get("network-requests") or {}).get("details") or {}).get("items") or []
    by_url, videos = {}, {}
    for q in items:
        url, kind = q.get("url") or "", q.get("resourceType")
        size = q.get("transferSize") or 0
        if kind == "Media":
            v = videos.setdefault(url.split("?")[0].rsplit("/", 1)[0], [0, 0])
            v[0] += 1
            v[1] += size
        elif kind in REPEAT_TYPES:
            r = by_url.setdefault(url, [0, 0])
            r[0] += 1
            r[1] += size
    repeats = []
    for url, (times, size) in by_url.items():
        if times >= 2 and size / 1024 >= REPEAT_MIN_KB:
            attr = attribute([url], "", apps)
            if attr["owner"] == "shopify":
                continue           # web pixel sandboxes each load the runtime; not actionable
            repeats.append({"url": url, "times": times, "kb": round(size / 1024),
                            "who": f"{attr['app']} [{attr['owner']}]"})
    repeats.sort(key=lambda r: -r["kb"])
    vids = [{"source": src, "requests": n, "kb": round(size / 1024)}
            for src, (n, size) in videos.items() if size / 1024 >= VIDEO_MIN_KB]
    vids.sort(key=lambda v: -v["kb"])
    return repeats[:MAX_NODES], vids[:MAX_NODES]


def run_validity(url, docs):
    """Lighthouse run warnings, and runs that landed on a different page.

    A run that timed out ("The page loaded too slowly to finish within the time
    limit") or was redirected still writes a full report, so it is counted as
    usable unless runWarnings is read. A Shopify Markets redirect (/ -> /en-ca)
    can hit some runs and not others, which mixes two pages into one median.
    preview_theme_id and other query strings are ignored, so the preview cookie
    hop is not reported as a redirect.
    """
    warn_counts = {}
    for d in docs:
        for w in d.get("runWarnings") or []:
            w = " ".join(str(w).split())
            warn_counts[w] = warn_counts.get(w, 0) + 1
    warnings = [{"warning": w, "runs": n}
                for w, n in sorted(warn_counts.items(), key=lambda kv: -kv[1])]

    finals = {}
    for d in docs:
        req = d.get("requestedUrl") or url
        fin = d.get("finalDisplayedUrl") or d.get("finalUrl") or req
        if _page_key(fin) != _page_key(req):
            finals[fin] = finals.get(fin, 0) + 1
    redirected = [{"final_url": f, "runs": n} for f, n in finals.items()]
    return warnings, redirected


def _owner_of(src_url, page_urls, apps):
    """(app, owner) for a console/cookie entry's source URL.

    page_urls holds the requested URL and any final URL a run redirected to
    (a Markets /en-ca hop), so inline errors on the redirected document still
    read as the page's own, not as an unidentified third party.
    """
    bare = _page_key(src_url)
    if not bare:
        return "no source URL", "unknown"
    if bare in page_urls:
        return "inline script in the HTML document [theme or app embed]", "unknown"
    if not bare.startswith("http"):
        return "not attributable to a URL", "unknown"
    a = attribute([bare], "", apps)
    if a["matched_on"] is None:
        # One bucket per host. Lumping every unknown vendor into one
        # "unidentified" line hides which one is erroring.
        return f"unidentified: {bare.split('/')[2]}", "unknown"
    return a["app"], a["owner"]


def console_findings(docs, page_url, apps):
    """Console errors, deprecations and third-party cookies, deduplicated over runs.

    Returns None when the scan did not collect these audits (a scan.sh older than
    this parser), so the report can say "not collected" rather than "none".
    """
    if not any(a in (d.get("audits") or {}) for d in docs for a in CONSOLE_AUDITS):
        return None
    page_urls = {_page_key(u) for u in [page_url] + [d.get("finalDisplayedUrl") or d.get("finalUrl")
                                                     for d in docs] if u}
    errors, deprecations, cookies = {}, {}, {}
    for d in docs:
        audits = d.get("audits") or {}
        for row in ((audits.get("errors-in-console") or {}).get("details") or {}).get("items") or []:
            src = (row.get("sourceLocation") or {}).get("url") or ""
            msg = str(row.get("description") or "")
            key = (row.get("source"), msg[:200], src.split("?")[0])
            if key in errors:
                errors[key]["runs"] += 1
                continue
            is_req = row.get("source") == "network" and "net::ERR_" in msg
            app, owner = _owner_of(src, page_urls, apps)
            errors[key] = {"kind": "request failed" if is_req else (row.get("source") or "error"),
                           "message": msg[:200], "url": src[:160], "app": app, "owner": owner,
                           "maybe_local_block": is_req and any(e in msg for e in LOCAL_BLOCK_ERRORS),
                           "runs": 1}
        for row in ((audits.get("deprecations") or {}).get("details") or {}).get("items") or []:
            src = (row.get("source") or {}).get("url") or ""
            msg = str(row.get("value") or "")
            key = (msg[:200], src.split("?")[0])
            if key in deprecations:
                continue
            app, owner = _owner_of(src, page_urls, apps)
            deprecations[key] = {"message": msg[:200], "url": src[:160], "app": app, "owner": owner}
        for row in ((audits.get("third-party-cookies") or {}).get("details") or {}).get("items") or []:
            src = row.get("url") or ""
            key = (row.get("name"), src.split("?")[0])
            if key in cookies:
                continue
            app, owner = _owner_of(src, page_urls, apps)
            cookies[key] = {"name": row.get("name"), "url": src[:160], "app": app, "owner": owner}

    by_app = {}
    for kind, rows in (("errors", errors), ("deprecations", deprecations), ("cookies", cookies)):
        for r in rows.values():
            g = by_app.setdefault(r["app"], {"app": r["app"], "owner": r["owner"],
                                             "errors": [], "deprecations": [], "cookies": []})
            g[kind].append(r)
    groups = sorted(by_app.values(),
                    key=lambda g: (-sum(e["kind"] != "request failed" for e in g["errors"]),
                                   -len(g["errors"]), -len(g["deprecations"]), -len(g["cookies"])))
    return {
        "runs": len(docs),
        "error_count": len(errors),
        "local_block_suspected": sum(e["maybe_local_block"] for e in errors.values()),
        "deprecation_count": len(deprecations),
        "cookie_count": len(cookies),
        "by_app": groups,
    }


def _link_console_to_cost(out):
    """Put an app's measured cost next to its console errors.

    "This app costs 600ms and is throwing" is the line a merchant acts on.
    """
    con = out.get("console")
    if not con:
        return
    cost = {}
    for f in out["findings"]:
        for g in f.get("third_parties") or []:
            cost[g["app"]] = f"{g['main_thread_ms']}ms main thread, {g['transfer_kb']}KB"
    for g in con["by_app"]:
        g["cost"] = cost.get(g["app"], "")


def audit_states(docs):
    """Scored audits that pass in every run, and that fail in every run.

    An audit that passes in some runs and fails in others is noise at this run
    count, so it is in neither list. That keeps the regression check in
    compare_dirs from reporting a threshold wobble as a regression.
    """
    per_id = {}
    for d in docs:
        for audit_id, a in (d.get("audits") or {}).items():
            if a.get("scoreDisplayMode") not in SCORED_MODES:
                continue
            s = a.get("score")
            if not isinstance(s, (int, float)):
                continue
            per_id.setdefault(audit_id, []).append(s >= PASS_SCORE)
    runs = len(docs)
    return {
        "passing": sorted(i for i, v in per_id.items() if len(v) == runs and all(v)),
        "failing": sorted(i for i, v in per_id.items() if len(v) == runs and not any(v)),
    }


def _check_lcp_consistency(out):
    """Flag when the LCP phase breakdown does not add up to the measured LCP.

    Two causes, and they need different next steps:

    1. Simulated vs observed. Under the default throttlingMethod=simulate the
       LCP metric is a Lantern estimate, but lcp-breakdown-insight is computed
       from the observed, unthrottled trace. Its phases then sum to the
       observed LCP (metrics.observedLargestContentfulPaint), not the metric.
       The element is right; the proportions under throttling are not.
       Verified 2026-12-04 on a live store: 6 of 6 runs had phases equal to the
       observed LCP to the millisecond, at 7-20% of the simulated LCP.
    2. A different candidate. The phases match neither number: the breakdown
       describes an earlier candidate than the one that won.

    Either way, reporting 'LCP dominated by element render delay (296ms)' while
    LCP is 10968ms would send someone to optimize the wrong 5% of the problem.
    """
    lcp = (out.get("metrics") or {}).get("LCP", {}).get("median")
    if not isinstance(lcp, (int, float)):
        return
    for f in out["findings"]:
        if f["id"] != "lcp-breakdown-insight":
            continue
        total = 0.0
        for line in f.get("evidence", []):
            if ":" in line and "ms (" in line:
                try:
                    total += float(line.split(":")[1].strip().split("ms")[0])
                except ValueError:
                    pass
        if total and total < lcp * 0.6:
            f["headline"] = (f"{f['headline']} - but these phases sum to {round(total)}ms "
                             f"against a measured LCP of {round(lcp)}ms")
            observed = out.get("observed_lcp_ms")
            probe = ("Run lcp_probe.py on this URL: it names the winning element under 4x CPU / "
                     "slow 4G and splits its LCP into phases that add up. chrome-devtools-mcp "
                     "(performance_start_trace, then LCPBreakdown) gives a full trace if installed.")
            if isinstance(observed, (int, float)) and observed and abs(total - observed) <= 0.05 * observed:
                f["evidence"].append(
                    f"INCONSISTENT: phases account for only {round(100 * total / lcp)}% of LCP. "
                    f"They sum to the unthrottled observed LCP ({round(observed)}ms); the "
                    f"{round(lcp)}ms metric is simulated. The element is probably right, but "
                    "these proportions are not the ones a throttled visitor gets. " + probe)
            else:
                f["evidence"].append(
                    f"INCONSISTENT: phases account for only {round(100 * total / lcp)}% of LCP "
                    "and match neither the simulated nor the observed LCP. The breakdown is "
                    "describing an earlier LCP candidate than the one that won. Do not "
                    "optimize these phases. " + probe)
            f["severity"] = "P1"


def _ttl(ms) -> str:
    if not isinstance(ms, (int, float)) or ms <= 0:
        return "none"
    for unit, size in (("d", 86400000), ("h", 3600000), ("m", 60000), ("s", 1000)):
        if ms >= size:
            return f"{round(ms / size)}{unit}"
    return f"{round(ms)}ms"


def cache_findings(audit, apps):
    """Split cache-insight into a theme finding and a vendor-owned one.

    Only theme assets (Shopify CDN theme files) take a Cache-Control the
    merchant can influence. Every other row's lifetime is set by the vendor or
    by Shopify, so those rows are routed to the owner and kept out of the
    ranking. Lighthouse gives one savings figure for the whole insight; the
    theme share of it is prorated by wasted bytes.
    """
    rows = (audit.get("details") or {}).get("items") or []
    sv, score = savings_ms(audit), audit.get("score")
    theme, other = [], {}
    for row in rows:
        url = str(row.get("url") or "")
        attr = attribute([url], "", apps)
        if attr["owner"] == "theme":
            theme.append(row)
            continue
        bare = unproxy(url)
        name = (attr["app"] if attr["matched_on"]
                else f"unidentified: {bare.split('/')[2] if '//' in bare else bare[:60]}")
        g = other.setdefault(name, {"app": name, "owner": attr["owner"],
                                    "route": attr["route"] if attr["matched_on"] else "",
                                    "files": 0, "wasted": 0, "ttls": set()})
        g["files"] += 1
        g["wasted"] += row.get("wastedBytes") or 0
        g["ttls"].add(_ttl(row.get("cacheLifetimeMs")))

    total = sum(r.get("wastedBytes") or 0 for r in rows)
    theme_bytes = sum(r.get("wastedBytes") or 0 for r in theme)
    share = theme_bytes / total if total else (len(theme) / len(rows) if rows else 0)
    out = []
    if theme:
        theme_sv = sv * share
        ev = [f"{str(r.get('url'))[:110]} | wastedBytes={round((r.get('wastedBytes') or 0) / 1024)}KB "
              f"| ttl {_ttl(r.get('cacheLifetimeMs'))}" for r in theme[:MAX_NODES]]
        if len(theme) > MAX_NODES:
            ev.append(f"... and {len(theme) - MAX_NODES} more")
        if sv:
            ev.append(f"Savings are {round(100 * share)}% of Lighthouse's {round(sv)}ms for the "
                      "whole insight, prorated by wasted bytes.")
        out.append({
            "id": "cache-insight",
            "title": "Use efficient cache lifetimes (theme assets)",
            "headline": f"{len(theme)} theme asset(s) with a short cache lifetime",
            "severity": severity(theme_sv, score),
            "estimated_savings_ms": round(theme_sv),
            "score": score,
            "owner": "theme",
            "evidence": ev,
        })
    if other:
        groups = sorted(other.values(), key=lambda g: -g["wasted"])
        ev = []
        for g in groups[:MAX_THIRD_PARTIES]:
            route = f" | {g['route'][:90]}" if g["route"] else ""
            ev.append(f"{g['app']} [{g['owner']}]: {g['files']} file(s), "
                      f"{round(g['wasted'] / 1024)}KB, ttl {', '.join(sorted(g['ttls']))}{route}")
        if len(groups) > MAX_THIRD_PARTIES:
            ev.append(f"... and {len(groups) - MAX_THIRD_PARTIES} more")
        vendor_ms = round(sv * (1 - share))
        out.append({
            "id": "cache-insight",
            "title": "Cache lifetimes set by third parties (not theme-fixable)",
            "headline": (f"{len(groups)} owner(s) set their own Cache-Control. Route to each "
                         f"vendor; not ranked" + (f" (~{vendor_ms}ms of Lighthouse's estimate)"
                                                  if vendor_ms else "")),
            "severity": "P3",
            "estimated_savings_ms": 0,
            "vendor_savings_ms": vendor_ms,
            "score": score,
            "owner": "mixed" if len({g["owner"] for g in groups}) > 1 else groups[0]["owner"],
            "evidence": ev,
        })
    return out


def third_party_finding(audit, apps):
    rows = (audit.get("details") or {}).get("items") or []
    groups = []
    for row in rows:
        urls = [s.get("url", "") for s in ((row.get("subItems") or {}).get("items") or [])]
        attr = attribute(urls, row.get("entity", ""), apps)
        groups.append({
            "entity": row.get("entity"),
            "app": attr["app"],
            "owner": attr["owner"],
            "surface": attr["surface"],
            "route": attr["route"],
            "perf_notes": attr["perf_notes"],
            "main_thread_ms": round(row.get("mainThreadTime") or 0),
            "transfer_kb": round((row.get("transferSize") or 0) / 1024),
            "sample_urls": urls[:3],
        })
    groups.sort(key=lambda g: -g["main_thread_ms"])
    groups = groups[:MAX_THIRD_PARTIES]
    total = sum(g["main_thread_ms"] for g in groups)
    return {
        "id": "third-parties-insight",
        "title": "Third-party main-thread cost",
        "headline": f"{len(groups)} third parties, {total}ms main thread",
        "severity": "P0" if total >= 1000 else ("P1" if total >= 400 else "P2"),
        "estimated_savings_ms": total,
        "score": audit.get("score"),
        "owner": "mixed",
        "third_parties": groups,
        "evidence": [f"{g['app']} [{g['owner']}]: {g['main_thread_ms']}ms, {g['transfer_kb']}KB"
                     for g in groups],
    }


def preload_finding(doc, apps):
    """Count link preloads in network-requests; flag a count over the budget.

    No insight reports this. Archetype themes (Expanse 5.x seen live) ship a
    preload-js snippet that modulepreloads every import-map module on every
    page: 86 requests on one store, all queued ahead of the LCP image.
    isLinkPreload covers rel=modulepreload as well as rel=preload (verified
    against the DOM on a live store: 44 of 44 modulepreload hrefs flagged).
    """
    rows = ((((doc.get("audits") or {}).get("network-requests") or {}).get("details") or {})
            .get("items") or [])
    pre = [r for r in rows if r.get("isLinkPreload")]
    if len(pre) <= PRELOAD_BUDGET:
        return None
    by_type, by_owner = {}, {}
    for r in pre:
        t = r.get("resourceType") or "Other"
        by_type[t] = by_type.get(t, 0) + 1
        a = attribute([str(r.get("url") or "")], "", apps)
        k = f"{a['app']} [{a['owner']}]"
        by_owner[k] = by_owner.get(k, 0) + 1
    kb = round(sum(r.get("transferSize") or 0 for r in pre) / 1024)
    ev = [", ".join(f"{n} {t}" for t, n in sorted(by_type.items(), key=lambda kv: -kv[1])),
          "by owner: " + ", ".join(f"{k}: {n}" for k, n in
                                   sorted(by_owner.items(), key=lambda kv: -kv[1])[:6]),
          f"{kb}KB transferred by preloaded requests"]
    ev += [f"{str(r.get('url'))[:110]} | {r.get('resourceType')} | {r.get('priority')}"
           for r in pre[:3]]
    if by_type.get("Script", 0) > PRELOAD_BUDGET:
        ev.append("Mostly scripts: look for a snippet that modulepreloads the whole import map "
                  "(Archetype's preload-js). Preload only what the first render needs.")
    return {
        "id": "link-preload-count",
        "title": "Too many link preloads",
        "headline": f"{len(pre)} preloaded requests (budget {PRELOAD_BUDGET}); they compete with the LCP image",
        "severity": "P1" if len(pre) >= PRELOAD_P1 else "P2",
        "estimated_savings_ms": 0,
        "score": None,
        "owner": "theme" if all(k.endswith("[theme]") for k in by_owner) else "mixed",
        "evidence": ev,
    }


# --- rendering ---------------------------------------------------------------

def render(result, compare=None) -> str:
    L = ["# Core Web Vitals audit", ""]
    meta = result.get("harness") or {}
    L += [f"Harness: lighthouse@{meta.get('lighthouse_major', '?')}, "
          f"{meta.get('runs_per_url', '?')} runs/URL, {meta.get('form_factor', '?')}, "
          f"isolated Chrome.", ""]
    bench = [p["benchmark_index"] for p in result["pages"] if p.get("benchmark_index")]
    if bench:
        lo, hi = min(b["min"] for b in bench), max(b["max"] for b in bench)
        L += [f"Host benchmarkIndex: {lo}-{hi}.", ""]
        if lo < SLOW_HOST_BENCHMARK:
            L += [f"> SLOW HOST: benchmarkIndex fell to {lo}, under Lighthouse's own "
                  f"{SLOW_HOST_BENCHMARK} warning line. The simulated 4x CPU throttle is "
                  "applied on top of an already slow machine, so TBT, LCP and the score read "
                  "worse than a real mid-range phone. Re-run on an idle machine before "
                  "reporting these numbers.", ""]

    if result["unscanned"]:
        L += ["## UNSCANNED", "",
              "These URLs produced no usable report. They are Undetermined, not passing.", ""]
        L += [f"- {u}" for _i, u in result["unscanned"]] + [""]

    for page in result["pages"]:
        L += [f"## {page['url']}", ""]
        ps = page.get("performance_score")
        if ps:
            L.append(f"Performance score: **{ps['median']}** "
                     f"(range {ps['min']}-{ps['max']} across {page['runs']} runs, "
                     f"spread {ps['spread']})")
        row = []
        for label, m in page["metrics"].items():
            row.append(f"{label} {m['median']}{m['unit']} [{m['rating']}] ±{m['spread']}{m['unit']}")
        if row:
            L += ["", "```", "\n".join(row), "```"]
        if not page["inp"]["available"]:
            L += ["", f"> INP: **Undetermined.** {page['inp']['note']}"]

        weight = page.get("weight") or []
        if weight:
            total = next((w for w in weight if w["type"] == "total"), None)
            parts = [f"{w['type']} {w['kb']}KB/{w['requests']}" for w in
                     sorted((w for w in weight if w["type"] not in ("total", "third-party")),
                            key=lambda w: -w["kb"]) if w["requests"]]
            third = next((w for w in weight if w["type"] == "third-party"), None)
            line = "Weight: " + (f"**{total['kb']}KB** in {total['requests']} requests. " if total else "")
            line += ", ".join(parts)
            if third:
                line += f". Third-party share {third['kb']}KB/{third['requests']}"
            L += ["", line + "."]
        main = page.get("main_thread") or []
        if main:
            L.append("Main thread: " + ", ".join(f"{m['group']} {m['ms']}ms" for m in main[:6]) + ".")
        for r in page.get("repeat_fetches") or []:
            L.append(f"Fetched {r['times']}x: {r['url'][:110]} ({r['kb']}KB total) | {r['who']}")
        for v in page.get("video_bytes") or []:
            L.append(f"Video: {v['kb']}KB in {v['requests']} requests from {v['source'][:110]}")

        for r in page.get("redirected") or []:
            mixed = r["runs"] < page["runs"]
            L += ["", f"> REDIRECTED: {r['runs']}/{page['runs']} runs landed on {r['final_url']}, "
                      "not the requested URL. "
                      + ("Only some runs redirected, so the medians and noise band mix two pages. "
                         if mixed else "Every run measured the redirected page. ")
                      + "A Shopify Markets or locale redirect is the usual cause."]
        warns = page.get("run_warnings") or []
        if warns:
            L += ["", "> RUN WARNINGS from Lighthouse. A warned run still counts as usable above, "
                      "so read these before trusting its numbers:"]
            for w in warns:
                L.append(f"> - {w['runs']}/{page['runs']} runs: {w['warning'][:220]}")

        if ps and ps["spread"] >= 5:
            L += ["", f"> Noise band is {ps['spread']} points. Any 'improvement' smaller than "
                      f"that is not measurable with this run count. Raise RUNS to tighten it."]

        L += ["", "### Findings", ""]
        if not page["findings"]:
            L.append("No insight audit reported an opportunity.")
        for f in page["findings"]:
            sv = f.get("estimated_savings_ms", 0)
            L.append(f"**[{f['severity']}] {f['title']}** "
                     f"{'~' + str(sv) + 'ms' if sv else ''} `{f['id']}`")
            L.append(f"  {f['headline']}")
            for e in f.get("evidence", []):
                L.append(f"  - {e}")
            if f.get("third_parties"):
                L.append("")
                L.append("  | app | owner | main thread | transfer | fix route |")
                L.append("  |---|---|---|---|---|")
                for g in f["third_parties"]:
                    route = (g["route"] or "")[:90].replace("|", "/")
                    L.append(f"  | {g['app']} | {g['owner']} | {g['main_thread_ms']}ms "
                             f"| {g['transfer_kb']}KB | {route} |")
            L.append("")

        L += render_console(page.get("console"))

        passing = (page.get("audit_states") or {}).get("passing") or []
        if passing:
            L += [f"### Passing in every run ({len(passing)}), do not regress", "",
                  ", ".join(f"`{i}`" for i in passing), ""]

    if compare:
        L += ["", "## Before / after", ""] + compare
    return "\n".join(L)


def render_console(con):
    if con is None:
        return ["### Console errors, deprecations, third-party cookies", "",
                "Not collected: this scan predates scan.sh's best-practices audits. "
                "Undetermined, not clean.", ""]
    L = [f"### Console errors ({con['error_count']}), deprecations ({con['deprecation_count']}), "
         f"third-party cookies ({con['cookie_count']})", ""]
    if not con["by_app"]:
        return L + [f"None in {con['runs']} run(s).", ""]
    if con["local_block_suspected"]:
        L += [f"> {con['local_block_suspected']} request(s) failed with a connection refused or "
              "unresolved name. That is usually a DNS filter, VPN or blocker on the measuring "
              "host, not a broken app. Those vendors were never reached, so their cost is "
              "also missing from the numbers above. Re-scan from an unfiltered network before "
              "calling either.", ""]
    for g in con["by_app"]:
        js = [e for e in g["errors"] if e["kind"] != "request failed"]
        req = [e for e in g["errors"] if e["kind"] == "request failed"]
        bits = []
        if js:
            bits.append(f"{len(js)} JS error(s)")
        if req:
            bits.append(f"{len(req)} failed request(s)")
        if g["deprecations"]:
            bits.append(f"{len(g['deprecations'])} deprecation(s)")
        if g["cookies"]:
            bits.append(f"{len(g['cookies'])} cookie(s): "
                        + ", ".join(sorted({c['name'] for c in g['cookies']}))[:80])
        cost = f" | costs {g['cost']}" if g.get("cost") else ""
        L.append(f"- **{g['app']}** [{g['owner']}]: {'; '.join(bits)}{cost}")
        for e in (js + req)[:3]:
            seen = f" ({e['runs']}/{con['runs']} runs)" if con["runs"] > 1 else ""
            L.append(f"  - {e['kind']}: {e['message'][:120]}{seen} <- {e['url'][:90]}")
        for e in g["deprecations"][:2]:
            L.append(f"  - deprecated: {e['message'][:140]}")
    return L + [""]


def compare_dirs(candidate, baseline_dir):
    base_meta = os.path.join(baseline_dir, "scan-meta.json")
    if not os.path.exists(base_meta):
        return ["Baseline has no scan-meta.json; refusing to compare."], 0
    b_urls, b_grouped, _ = read_reports(baseline_dir)
    base = {}
    for idx, docs in b_grouped.items():
        base[b_urls.get(idx, idx)] = summarise_url(b_urls.get(idx, idx), docs)

    lines, matched = [], 0
    for page in candidate["pages"]:
        # Preview URLs carry ?preview_theme_id=; strip it to match the baseline.
        key = page["url"].split("preview_theme_id=")[0].rstrip("?&")
        match = None
        for burl, bpage in base.items():
            if burl.rstrip("/") == key.rstrip("/"):
                match = bpage
                break
        if not match:
            lines.append(f"- {page['url']}: **no baseline counterpart, SKIPPED** "
                         f"(baseline has: {', '.join(sorted(base)) or 'nothing'})")
            continue
        matched += 1
        # A preview URL pays for an extra redirect: Shopify 302s it to the clean
        # URL while moving the preview into a _shopify_essential cookie. That
        # inflates TTFB against a baseline measured on a direct hit, so a TTFB
        # "regression" here is an artifact of the harness, not of the theme.
        is_preview = "preview_theme_id=" in page["url"]
        lines.append(f"### {key}")
        for label, m in page["metrics"].items():
            bm = match["metrics"].get(label)
            if not bm:
                continue
            delta = m["median"] - bm["median"]
            band = max(m["spread"], bm["spread"])
            if abs(delta) <= band:
                verdict = f"within noise (±{band}{m['unit']})"
            else:
                verdict = "IMPROVED" if delta < 0 else "REGRESSED"
            if is_preview and label == "TTFB" and verdict == "REGRESSED":
                verdict = ("REGRESSED - but not comparable: the preview URL adds a "
                           "redirect the baseline did not pay for. Re-measure TTFB "
                           "after publishing, or compare preview against preview.")
            sign = "+" if delta > 0 else ""
            lines.append(f"- {label}: {bm['median']}{m['unit']} -> {m['median']}{m['unit']} "
                         f"({sign}{round(delta, 3)}) {verdict}")
        bs, cs = match.get("performance_score"), page.get("performance_score")
        if bs and cs:
            d = cs["median"] - bs["median"]
            band = max(bs["spread"], cs["spread"])
            verdict = (f"within noise (±{band})" if abs(d) <= band
                       else ("IMPROVED" if d > 0 else "REGRESSED"))
            lines.append(f"- score: {bs['median']} -> {cs['median']} ({'+' if d > 0 else ''}{d}) {verdict}")

        # Pass/fail flips. Only audits that were stable in every run on both
        # sides count, so a threshold wobble is not reported as a regression.
        b_st, c_st = match.get("audit_states") or {}, page.get("audit_states") or {}
        newly_failing = sorted(set(b_st.get("passing", [])) & set(c_st.get("failing", [])))
        newly_passing = sorted(set(b_st.get("failing", [])) & set(c_st.get("passing", [])))
        for audit_id in newly_failing:
            note = (" (preview URL: check trap 13 before blaming the theme)"
                    if is_preview else "")
            lines.append(f"- `{audit_id}`: passed every baseline run, fails every "
                         f"candidate run. NEWLY FAILING{note}")
        for audit_id in newly_passing:
            lines.append(f"- `{audit_id}`: failed every baseline run, passes every "
                         f"candidate run. NOW PASSING")

        bb, cb = match.get("benchmark_index"), page.get("benchmark_index")
        if bb and cb and abs(cb["median"] - bb["median"]) > 0.25 * bb["median"]:
            lines.append(f"- host benchmarkIndex moved {bb['median']} -> {cb['median']} "
                         "(more than 25%). Part of any delta above is the machine, not "
                         "the theme. Re-measure both sides in one session.")
        lines.append("")
    return lines, matched


def main() -> int:
    ap = argparse.ArgumentParser(description="cwv-audit stage 2: merge and attribute")
    ap.add_argument("outdir")
    ap.add_argument("--compare", help="baseline directory to diff against")
    args = ap.parse_args()

    if not os.path.isdir(args.outdir):
        print(f"FATAL not a directory: {args.outdir}", file=sys.stderr)
        return 66

    urls, grouped, unscanned = read_reports(args.outdir)
    if not grouped:
        print(f"FATAL no usable Lighthouse reports in {args.outdir}.\n"
              f"An empty scan is not a clean site. Check scan-errors.log.", file=sys.stderr)
        return 70

    harness = {}
    meta_path = os.path.join(args.outdir, "scan-meta.json")
    if os.path.exists(meta_path):
        try:
            with open(meta_path) as fh:
                harness = json.load(fh)
        except Exception:  # noqa: BLE001
            pass

    result = {"harness": harness, "pages": [], "unscanned": unscanned}
    for idx in sorted(grouped, key=lambda k: int(k) if k.isdigit() else 0):
        result["pages"].append(summarise_url(urls.get(idx, f"url-{idx}"), grouped[idx]))

    cmp_lines, cmp_matched = (compare_dirs(result, args.compare)
                              if args.compare else (None, None))

    fj = os.path.join(args.outdir, "findings.json")
    with open(fj, "w") as fh:
        json.dump(result, fh, indent=2)
    sm = os.path.join(args.outdir, "summary.md")
    text = render(result, cmp_lines)
    with open(sm, "w") as fh:
        fh.write(text)

    raw = sum(os.path.getsize(p) for p in glob.glob(os.path.join(args.outdir, "lh-*.json")))
    print(f"Compressed {round(raw / 1024 / 1024, 1)}MB raw -> "
          f"{round(os.path.getsize(sm) / 1024)}KB summary.md, "
          f"{round(os.path.getsize(fj) / 1024)}KB findings.json", file=sys.stderr)
    if unscanned:
        print(f"WARN {len(unscanned)} URL(s) UNSCANNED and reported as Undetermined", file=sys.stderr)
    flips = sum("NEWLY FAILING" in line for line in (cmp_lines or []))
    if flips:
        print(f"WARN {flips} audit(s) NEWLY FAILING against the baseline; see summary.md",
              file=sys.stderr)
    print(f"Read {sm} and {fj}. Do not read the lh-*.json files.", file=sys.stderr)

    # A comparison that matched nothing produced no evidence either way. Exiting
    # 0 here lets "no regression" be read out of a run that compared nothing at
    # all, which is the worst possible failure for a verification step.
    if args.compare and not cmp_matched:
        print("\nFATAL --compare matched 0 pages against the baseline. No before/after\n"
              "conclusion can be drawn from this run. Usual cause: the candidate was\n"
              "measured on a different host than the baseline (myshopify.com vs the\n"
              "primary domain). Re-run with matching hosts.", file=sys.stderr)
        return 65
    return 0


if __name__ == "__main__":
    sys.exit(main())
