# Entry-mechanism spike (parked)

Write-up of a spike on 2026-12-08 for a possible second dataset: how a traveller applies for entry (eTA, ESTA, e-visa). Parked, see `docs/known-gaps.md`. The spike branch, 20 hand-checked records and the checker script were deleted; the commits were never pushed.

---

## Part 1: draft record schema


One record per destination, not per passport pair. Anything not verified from an official source is `null`,
never guessed. Every non-null fact has an entry in `sources` naming the field(s) it supports.

```json
{
  "destination": "US",                 // ISO 3166-1 alpha-2 (Schengen/ETIAS: "EU-SCHENGEN" pseudo-code)
  "as_of": "2026-12-08",               // date the record was last checked against the sources
  "mechanisms": [                      // a destination may have more than one (eTA group + visa group)
    {
      "applies_to": "visa_exempt_group",   // coarse: "visa_exempt_group" | "visa_group" | "all"
      "applies_to_note": "Visa Waiver Program nationals",  // free text, informational
      "kind": "esta",                  // esta | eta | etias | e_visa | visa_on_arrival | embassy_visa | registration
      "official_url": "https://esta.cbp.dhs.gov/",
      "online_class": "registration",  // "registration" (form + fee, mostly automatic) | "application" (documents, review, can be refused)
      "fee": { "amount": 40.62, "currency": "USD", "note": "..." },   // null if unknown; amount may be a range via "amount_min"/"amount_max"
      "processing": { "typical": "within a day", "max": "3 working days", "apply_ahead": null },
      "validity": "2 years or passport expiry",
      "max_stay": "90 days per visit",
      "status": "live",                // live | announced | suspended
      "status_note": null,
      "verification": "page_read",     // REQUIRED: page_read | url_resolves | unverified
      "verification_note": null        // what the fetch returned (HTTP code, JS shell, empty body)
    }
  ],
  "sources": [
    { "url": "https://...", "fields": ["fee", "validity"], "retrieved": "2026-12-08" }
  ]
}
```

Design notes:
- "applies_to" is deliberately coarse: the app already knows per-pair status (eTA vs visa required); the record
  only says which of the destination's mechanisms matches. Exact eligibility lists (175 countries for India)
  are not copied.
- Fees stay free-form amount + currency + as_of; no conversion. Optional surcharges go in `note`.
- Per-field `null` is valid; a record with only kind + official_url is still useful.
- Join to the existing dataset by destination code and the pair's status (eta/evisa/visa_required).

## Minimal record (decided 2026-12-08: start small)
Required: `destination`, `as_of`, `sources` (may be empty), and per mechanism `kind`, `official_url`, `applies_to`,
`verification`. Everything else (`fee`, `processing`, `validity`, `max_stay`, `status`, `online_class`,
`applies_to_note`) is optional and null unless read on an official page; a non-null `fee`/`processing`/`validity`/
`max_stay` must be listed in a `sources[].fields` entry (enforced by `check_records.py`).

`verification` levels:
- `page_read`: the official page text was fetched and states the kind and the non-null facts.
- `url_resolves`: the official URL answered HTTP 200 and its text identifies the scheme (title or shell), but states
  no facts; kind is partly inferred from the site name.
- `unverified`: 403, error, timeout or empty body. URL and kind come from prior knowledge; such a record must carry no
  facts (checker enforces this) and should not be shipped without a human check.

---

## Part 2: findings


Method limits: only WebFetch (a page-to-text summariser) was available, no general web search, no browser.
Many official portals are JS shells or block bots, so the outcome below is as much a finding as the data.

## Verification effort and yield

| Destination | Fully/mostly verified | Effort (fetch calls) | Blocker |
|---|---|---|---|
| UK ETA | yes (fee, validity, stay, speed) | 2 | none |
| US ESTA | mostly (no processing time) | 3 | main FAQ page empty; fee on cbp.gov FAQ |
| Kenya eTA | partly (fee floor, speed; no validity/stay) | 4 | fee varies by type |
| Canada eTA | partly (fee, speed; no validity/stay) | 5 | page said system "currently down" |
| India e-Visa | partly (validity, stay, lead time; no fee) | 2 | fees in per-country PDFs |
| Egypt | barely (lead time only) | 3 | portal pages mostly empty |
| Australia | no | 3 | HTTP 403 |
| ETIAS | no | 5 | error page / 403 / 404 |
| Vietnam | no | 4 | JS shell |
| Turkey | no | 4 | JS shell |

About 35 fetches for 4 reasonably complete records. With a real browser or search, expect roughly 10-20 min
per destination for a human who reads the official page; the tooling here understated what is achievable, but
the pattern (government portals are hostile to automated fetching) is itself relevant to an upkeep job.

## Stable vs volatile
- Stable (years): the kind (ESTA/eTA/e-visa), the official URL (but Vietnam moved domains in Nov 2024), max stay,
  validity (US 2y, UK 2y, tourist e-visa durations).
- Volatile: fees (US ESTA fee structure is two-part and has changed; Kenya fee varies by type plus expedite),
  eligible nationality lists (Canada added Indonesia/Malaysia on 2026-05-26), programme status (ETIAS has slipped
  repeatedly), processing-time claims (marketing-like, "within minutes").
- Transient: outages (Canada page said the system was down at fetch time) must not be recorded as facts.

## How many destinations need a record (estimate)
Not measured. Reasoning: the app's data has ~199 destinations; most visa-free for a typical passport. A record is
useful where some passport group needs a pre-travel step: eTA/ESTA-style schemes (US, CA, GB, AU, NZ, KE, LK,
KR K-ETA, IL, QA, a few others) roughly 12-20, plus e-visa countries (India, Vietnam, Turkey, Egypt, Cambodia,
Sri Lanka, Uzbekistan, much of Africa and Asia) roughly 40-60, plus ETIAS as one pseudo-record. So 60-90
destinations, consistent with the IDEAS.md guess of 60-80. Visa-on-arrival-only destinations add more but have
lower value (no pre-trip action). This is an estimate, not a count from the dataset.

## Staleness detection for an upkeep job
- Content hash of each cited source URL's main text, nightly or weekly; hash change opens an issue for human review
  (not an automatic edit). Works only where the fetch returns real text; JS shells (VN, TR here) would need a
  headless browser, and 403 sites (AU) may block it altogether.
- Regex canaries on the page for the currency amount: if the recorded fee string is no longer present, flag.
- `as_of` older than N days (say 180) flags regardless of hash.
- Cheap external signal: Wikipedia "Visa policy of X" edit activity as a hint only, never as a source.
- Human cost remains: each flag needs someone to read the page; plan for a few flags per month at 60-90 records.

## Licence / legal
- Facts (fee, URL, duration) are not copyrightable, but copying wording from government pages may be: record facts
  in own words, cite the URL. Many governments publish under open terms (gov.uk OGL, canada.ca terms) but not all;
  unchecked here.
- Wikipedia is CC BY-SA: used for research only, nothing copied, consistent with the data policy.
- Liability: a wrong fee/stay in an app is a mild harm, but a stale or wrong "this is a quick registration" could
  mislead (India, Vietnam, Egypt are real applications). Needs an "as of" date and an "official site" link shown with
  every record. Lookalike paid sites are common for these schemes: ship only the official URL, and verify domains.
- The app's disclaimers (per-passport only, no residence permits) should extend to this data.

## Recommendation: GO SMALLER
Go for a small first release limited to the destinations where official pages are readable and the facts are
simple: kind + official URL + as_of for all, and fee/validity/stay only where verified from a cited page. Reasons:
- Highest value per field is `kind` + official URL (protects users from lookalike sites) and it is nearly free to
  verify and very stable. Fees and times add value but cost upkeep and go stale.
- Roughly 4 of 10 records reached good quality, and the others failed on tooling, not necessarily on facts
  being unavailable; so quality depends on a human or browser-based pass, which this spike did not have.
- Start with ~20 eTA/ESTA-style destinations (simple fixed fee, one page), add e-visa countries later; skip
  per-nationality fee tables.
- Not a no-go: no legal blocker found. Before committing, redo AU, ETIAS, VN, TR, EG with a browser and confirm
  ETIAS status from the EU site.

## Could not verify (null in records.json)
Australia (all), ETIAS status/fee/validity (all; do not assume live), Vietnam (all), Turkey (all), Egypt (fee,
validity, stay, nationalities), India fees, Canada validity and stay, Kenya validity and stay, US processing time.
`kind` and `official_url` for AU, ETIAS, VN, TR come from prior knowledge or a portal landing page, not from a
page that stated them.


---
## Update 2026-12-08: 20 records (small-first scope)

Method unchanged (WebFetch only). Time was not clocked per record; in tool terms about 50 fetch calls this round,
roughly 2-3 per destination, with two or three of them wasted on wrong URLs (NZ 404s, Qatar/Cambodia/Uganda DNS
failures). Realistic human cost for a minimal record (kind + URL + group): a few minutes; for a page_read with fee,
validity and stay: 10-20 minutes, as before.

## Verification levels of the 20 records
- page_read (8): US, GB, CA, IN, KE (spike) plus NZ, LK, SG (new). Facts beyond kind/URL are partial for CA, IN, KE.
- url_resolves (8): ETIAS, VN, TR, EG (retries; URL resolves, no facts) plus KR, MY, MA, ET (new).
- unverified (4): AU (403 again on both homeaffairs hosts), TH (TDAC site returns an empty shell), IL (gov.il 403),
  SA (visa.visitsaudi.com 403; also not a .gov.sa domain, so ownership needs checking).

## The five spike retries
- Australia ETA: still 403 on immi.homeaffairs.gov.au and www.homeaffairs.gov.au. Unverified.
- ETIAS: travel-europe.europa.eu answers but gives only a title ("EES / ETIAS") or an error page. Whether ETIAS is
  operational today cannot be established from anything fetched; the record carries no status and must not be shown
  as live.
- Vietnam (evisa.gov.vn), Turkey (www.evisa.gov.tr/en/): URL resolves, JS shell, no facts. Official URLs updated to
  the retried hosts.
- Egypt: visa2egypt.gov.eg/ empty body; earlier lead-time fact retained with its source.

## Not recorded
Japan: mofa.go.jp 403 on two pages; no record added (status of any pre-arrival scheme not established). Qatar,
Cambodia and Uganda hosts did not resolve (DNS), Rwanda timed out, Indonesia empty body, Tanzania certificate error,
Korea MOJ redirect loop. Replaced with better-behaved destinations rather than guessing.

## What stood out
- Only 3 of 10 new records reached page_read; fetchable pages were those of Anglo/Singapore/Sri Lankan portals.
  Most Asian/Gulf/African portals are JS shells or bot-blocked, so a browser (or a human) is needed for the rest.
- Sri Lanka's page showed a policy change (free ETA for 40 countries from 2026-05-25): fee facts are volatile and the
  fee is null-by-default for good reason.
- Singapore's SG Arrival Card and Thailand's TDAC are arrival registrations, not authorisations; kind `registration`.

## Weekly upkeep check, what it needs
1. URL still resolves: HTTP status per official_url and each source url; flag any non-200 (403s will flag permanently
   for unverified records, so key off change in status, not the status itself).
2. Content hash changed: hash of the extracted main text per source; a change opens an issue for human review, never
   an edit. Meaningless for JS shells and empty bodies (8+4 of 20 here), which need a headless browser.
3. as_of older than 90 days: flag regardless of 1 and 2.
Plus the domain check (government domain) at record creation. Expect the volatile ones (fees, free-ETA policies,
ETIAS status) to produce most flags.
