# Changelog

All notable changes to this skill. Versions follow [Semantic Versioning](https://semver.org/): see the Versioning section of the README for what counts as major, minor, and patch here.

## [1.3.1] - 2026-12-04

### Fixed
- Console errors and deprecations from the page's own document are attributed to the page after a redirect (a Markets `/en-ca` hop), not to an unidentified third party. This was a gap where #1 and #6 meet.
- README and SKILL.md: the vendor count is ~60, and the INCONSISTENT LCP description matches the v1.3.0 behavior. Audit ids were re-verified against Lighthouse 13.7.0.

## [1.3.0] - 2026-12-04

All of this release was proposed by [@mattmagi](https://github.com/mattmagi): PRs #1-#4 are his, and #11-#16 implement his issues #5-#10.

### Added
- `hidden_media_probe.py`: lists every image or video that downloads while hidden (`display:none`, `visibility:hidden`, zero size) at mobile and desktop viewports, with the class that hid it and the owner (#5).
- `lcp_probe.py`: names the element that wins LCP under 4x CPU and slow 4G, with `loading`, `fetchpriority`, hidden ancestors, and four LCP phases that add up. The fallback when chrome-devtools-mcp is not installed (#9).
- `scan.sh` collects `errors-in-console`, `deprecations` and `third-party-cookies` on the same runs. `summary.md` groups them under the owning app beside its measured cost, and flags request failures that look like a local DNS filter (#6).
- Image rows carry a truncated `nodeSnippet`. `unsized-images` is parsed per element and attributed by app DOM fingerprint first: new optional `dom` field in `shopify-apps.json` (#7).
- `link-preload-count` finding: more than 10 `rel=preload` / `rel=modulepreload` requests on a page (#10).
- Lighthouse `runWarnings` and requested-to-final URL redirects per page, including redirects that hit only some runs (#1).
- Page weight by type, main-thread breakdown, repeated same-URL fetches and video bytes per page (#2).
- `shopify-apps.json`: Buy with Prime, Bazaarvoice, ReturnGO, Order Protection, Opensend, and store media paths on the custom domain (#3).
- `scan.sh` reads the warm-up HTTP status and backs off once on 429/503 (`WARMUP_BACKOFF`) (#4).
- SKILL.md: query `field.py --form-factor DESKTOP` when the lab scan is desktop (#10).

### Changed
- `cache-insight` is split by owner. Theme assets stay a theme finding with prorated savings; vendor rows are a P3 finding outside the ranking (#8).
- INCONSISTENT LCP now names the usual cause: the breakdown comes from the unthrottled trace while the LCP metric is simulated (phases equal the observed LCP in 6 of 6 live runs). Trap 5 rewritten (#9).

### Fixed
- `cdn.shopify.com/proxy/<hash>/<host>/` files are attributed to the inner host, and `cdn.shopify.com/shopifycloud/` to Shopify Platform. Both were reported as theme (#8).

## [1.2.0] - 2026-10-06

### Changed
- Synced to Shopify's theme performance doc (re-read 2026-10-06). Speed-score weights are now collection 43%, product 40%, home 17%, replacing the old 31/33/13 formula. The Theme Store bar (plain average of 60 or more) is now stated separately.
- `section.index` rules account for the counter restarting in every section group.

### Added
- Stage 0 metric-gap triage (TTFB, FCP minus TTFB, LCP minus FCP) before any lab run.
- Traps 14-16: preview themes are not streamed; on a streamed page TTFB covers only the layout head; Early Hints are missing on the first hit after a publish.
- `theme-rules.md`: HTML streaming and `content_for_header` ordering with the three pre-move checks, `limit` versus `paginate`, guarded dialog Liquid, combined listings, critical API requests before DOM ready, fallback font metrics, system fonts, preconnect and preload budget rules, speculation rules, `ContentForHeaderModification`.
- `fixes.md`: streamed-TTFB reading, `font_face` without `font_display`, `content_for_header` check for render-blocking findings.
- `field-data.md`: unstable `performanceMetrics` / `performanceEvents` Admin API fields; streaming lowers field TTFB on its own.

## [1.1.0] - 2026-09-24

### Added
- `merge_findings.py` parses `unused-javascript`, `bootup-time` and `total-byte-weight`. Lighthouse 13.5 still emits these three legacy diagnostics, and they are the only audits that name individual bundles. Every row is attributed to the app or theme that shipped it.
- Do-not-regress list: each page in `summary.md` lists the scored audits that passed in every run.
- `--compare` reports NEWLY FAILING for an audit that passed every baseline run and fails every candidate run, and NOW PASSING for the reverse. Audits that flip in only some runs count as noise and are not reported.
- Host `benchmarkIndex`: `scan.sh` records it in `scan-meta.json`. `summary.md` prints it and warns below Lighthouse's own 1000 line. `--compare` flags a shift of more than 25% between baseline and candidate.
- `shopify-apps.json` attributes theme and platform assets served from a custom domain (`/cdn/shop/t/`, `/cdn/shop/files/`, `/cdn/shopifycloud/`, `/cdn/wpm/`).
- `CHANGELOG.md`, and a CI check that the plugin manifests and this file agree on the version.

### Changed
- Audit ids re-verified against Lighthouse 13.5.0 (18 insight audits, unchanged set).

## [1.0.0] - 2026-09-24

Initial release: CrUX field triage, multi-run Lighthouse 13 in an isolated browser, third-party cost attributed to the owning Shopify app, scrolling CLS probe, and re-measurement on an unpublished theme.

[1.3.1]: https://github.com/kgelster/ecom-cwv-audit/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/kgelster/ecom-cwv-audit/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/kgelster/ecom-cwv-audit/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/kgelster/ecom-cwv-audit/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/kgelster/ecom-cwv-audit/releases/tag/v1.0.0
