# Source Discovery Strategy — Finland

## Current Coverage

| Category | Sources | Events | Method | Status |
|----------|---------|--------|--------|--------|
| Sports venues (Lipas) | 950+ | ~2,000 est. | Auto-discovered | Configs ready, need LLM credits |
| Municipality event pages | 145 | ~1,500 est. | Auto-scanned | 20 iCal active, rest need LLM |
| Sports federations | 8 | ~100 | Manual research | 6 active |
| Platform APIs | 3 | ~4,100 | API integration | Active (SuomiSport, Kide, LinkedEvents) |
| City visit portals | 10 | ~100 | LLM + Playwright | 9 active |
| **Total configured** | **1,219** | **~4,600 active** | | |

## Missing Source Categories

### Tier 1 — High volume, likely has APIs (pursue first)

| Category | Examples | Est. events/week | Discovery method | API likelihood |
|----------|----------|-------------------|-----------------|----------------|
| **Library networks** | Helmet (Helsinki), OUTI (Oulu), Vaski (Turku), Lumme (Kuopio) | ~1,000 | kirjastot.fi, each network's site | High — libraries are public sector, open data friendly |
| **Ticketing platforms** | Lippu.fi, Tiketti.fi, Ticketmaster.fi | ~5,000 | Contact for API access | Medium — commercial, may need partnership |
| **Adult education** | Kansalaisopistot, työväenopistot (200+ across Finland) | ~1,000 | kansalaisopistot.fi member list | Medium — many use shared platforms (Hellewi, Opistopalvelut) |
| **Church parishes** | Ev.lut. seurakunnat (~400), Orthodox parishes | ~500 | evl.fi/seurakunnat | Medium — some have iCal, some use shared CMS |

### Tier 2 — Medium volume, mixed API availability

| Category | Examples | Est. events/week | Discovery method | API likelihood |
|----------|----------|-------------------|-----------------|----------------|
| **Cultural venues** | Tampere-talo, Kulttuuritalo, music halls, museums | ~2,000 | Finland Festivals member list, museokortti.fi | Low-Medium — each venue is different |
| **Youth centers** | Nuorisotalot in every city | ~500 | City youth services pages | Low — mostly plain websites |
| **Music schools** | Musiikkiopistot (~100) | ~300 | SML (musiikkioppilaitokset.fi) member list | Low — mostly WordPress sites |
| **Nature/parks** | Metsähallitus, national parks | ~300 | luontoon.fi | Medium — Metsähallitus has structured data |
| **Shopping malls** | Itis, Sello, Kamppi, Jumbo, etc. | ~200 | Manual list (~30 major malls) | Low — each has own website |

### Tier 3 — High volume but hard to access

| Category | Examples | Est. events/week | Discovery method | API likelihood |
|----------|----------|-------------------|-----------------|----------------|
| **Facebook Events** | Biggest single source of hobby events | ~5,000+ | Meta Graph API | Requires business verification + app review |
| **Meetup.com** | Tech, hobby, social groups | ~500 | Meetup API (was free, now paid) | Available but costs money |
| **Event aggregators** | Stadissa.fi, Menokone, Finterest.fi | ~2,000 | Scrape or partnership | Low — aggregators guard their data |
| **Booking platforms** | Timma, Resurva, SuperSaas | ~1,000 | API integration per platform | Medium — each has API docs |

### Tier 4 — Seeds (lead to sources, not events directly)

| Category | Examples | Est. sources | Discovery method |
|----------|----------|-------------|-----------------|
| **PRH association register** | 100k registered yhdistys | ~5,000 websites | PRH open data API |
| **Google Maps** | "gym near me", "dance studio" etc. | ~2,000 venues | Google Places API ($) |
| **Business registers** | YTJ, Fonecta | ~3,000 hobby businesses | API or scrape |

---

## API Outreach Strategy

### The Approach

Create an organizational identity for the project and systematically contact platform operators for API access. Many Finnish public sector and cultural organizations are open-data friendly — they just need to be asked properly.

### Outreach Persona

```
Organization: Hobby Events Finland (Harrastustapahtumat Suomi)
Mission: Open aggregation of hobby and cultural events across Finland
         to help people discover activities in their area.
Status: Non-commercial open data project
Ask: Read-only API access to event listings
Offer: Attribution, link-backs to source, respect for rate limits
```

### Priority Outreach Targets

| Target | Contact | What to ask | Expected response |
|--------|---------|-------------|-------------------|
| **Helmet (Helsinki libraries)** | helmet.fi/en/contact | REST API access for event data | Likely yes — public sector, open data mandate |
| **Kirjastot.fi** | finna.fi/Content/contact | API for library events nationally | Likely yes — already has Finna API |
| **Lippu.fi (Live Nation)** | developer relations | Event listing API (read-only) | Maybe — commercial, but benefits from exposure |
| **Tiketti.fi** | info@tiketti.fi | Event feed or API | Maybe — smaller, may be willing |
| **Kansalaisopistot** | kansalaisopistot.fi | Access to Hellewi/Opistopalvelut platform API | Likely yes — educational, public funding |
| **Ev.lut. kirkko** | evl.fi IT department | Parish event feeds | Possible — centralized CMS exists |
| **Eventz.today** (city portals) | info@eventz.today | Public API for event data | Possible — they aggregate for cities already |
| **Ahooy/Placekeep** (Kuopio etc.) | contact@ahooy.fi | Public read API | Possible |
| **Metsähallitus** | luontoon.fi | Nature event API | Likely yes — public sector |
| **Finland Festivals** | festivals.fi | Member event calendar API | Possible |

### Email Template

```
Subject: API-yhteistyö — Harrastustapahtumat Suomi

Hei,

Olemme kehittämässä avointa palvelua, joka kokoaa harrastus- ja
kulttuuritapahtumat eri puolilta Suomea yhteen hakupalveluun.
Tavoitteena on auttaa ihmisiä löytämään kiinnostavia tapahtumia
omalla alueellaan.

Haluaisimme kysyä, onko teillä mahdollista saada lukuoikeus
tapahtumatietoihinne rajapinnan (API) kautta? Tarvitsemme
ainoastaan julkisten tapahtumien perustiedot: nimi, ajankohta,
paikka ja kuvaus.

Sitoudumme:
- Merkitsemään lähteen näkyviin jokaisessa tapahtumassa
- Linkittämään takaisin alkuperäiseen tapahtumaan
- Noudattamaan rajapinnan käyttöehtoja ja kuormitusrajoja
- Ei kaupallista käyttöä

Projekti on avoimen datan hanke eikä sillä ole kaupallista tarkoitusta.

Kiitos ja ystävällisin terveisin,
[Name]
Harrastustapahtumat Suomi
[email]
```

---

## Key Discovery Patterns

### 1. Regional aggregators replace many individual sources

**One regional portal can replace 10-20 individual municipality configs.** Always check for regional aggregators before scanning individual municipalities.

Example: `tapahtumat.pohjois-karjala.fi` covers all 13 municipalities in the region (Joensuu, Ilomantsi, Lieksa, Kitee, Kontiolahti, Liperi, Outokumpu, Nurmes, Juuka, Tohmajärvi, Rääkkylä, Polvijärvi, Heinävesi). One config instead of thirteen.

**Where to look:**
- `tapahtumat.{region}.fi` — regional event portals (Eventz platform)
- `visit{region}.fi/tapahtumat` — regional tourism portals
- `visit{city}.fi/tapahtumat` — city tourism portals that cover surrounding area
- Maakuntaliitto (regional council) websites

**Discovery priority:** regional aggregator > city portal > individual municipality site

### 2. Platform clustering — one API unlocks many sources

Many organizations use the same underlying platform. Identifying the platform and contacting the vendor once can unlock all sites on that platform.

**Known platforms in Finland:**
| Platform | Sites | API status | Contact strategy |
|----------|-------|-----------|-----------------|
| **Eventz/Hobbiez** | Tampere, Turku, Pohjois-Karjala, Mikkeli + others | Has API, not public | One email to eventz.today unlocks all |
| **Ahooy/Placekeep** | Kuopio + others | Requires auth | Contact ahooy.fi |
| **WordPress + Tribe Events** | VisitLakeland, VisitPori, VisitKouvola, many municipalities | WP REST API (free) | No outreach needed |
| **Hellewi/Opistopalvelut** | ~200 adult education centers | Unknown | Contact vendor |

**How to detect:** Check page source for `eventz.today`, `hobbiez.today`, `localhub.fi`, `placekeep.ahooy.fi`, `wp-content`, `tribe-events` etc.

### 3. Free extraction hierarchy

Always prefer free methods over LLM. Check in this order:
1. **Public API** (LinkedEvents, SuomiSport, Kide.app) — structured JSON, free
2. **iCal feed** — structured calendar data, free parsing
3. **WordPress REST API** — `/wp-json/wp/v2/tribe_events` or `/wp-json/wp/v2/posts`
4. **Schema.org/JSON-LD** — structured event markup in HTML
5. **RSS with event content** — parseable with standard tools
6. **Date regex + HTML** — confirms events exist, defers LLM to runtime
7. **LLM extraction** — last resort, ~$0.01/page

### 4. The Helsinki LinkedEvents lesson

Helsinki's LinkedEvents API had a keyword filter limiting results to 4,221 events. Removing it revealed **12,507 events** — including library events, church events, and community events that were being filtered out. Always check if API sources have unnecessary filters that limit coverage.

---

## Automated Discovery Methods (no human needed)

### Already implemented
- [x] Lipas sports facility database scan
- [x] Federation member list crawling
- [x] Municipality website scanning (303 kunnat)
- [x] iCal feed detection on any site
- [x] WordPress REST API probing
- [x] Date regex validation (free onboarding)
- [x] Multi-page event path scanning per site

### To implement
- [ ] PRH association register search (100k yhdistys → website URLs)
- [ ] Google search seeds ("tapahtumat {city}", "{hobby} kurssit")
- [ ] Schema.org Event markup detection on any page
- [ ] RSS feed parsing for event content
- [ ] Sitemap.xml scanning for event URLs
- [ ] robots.txt checking for API hints
- [ ] Common CMS detection (WordPress, Drupal, Joomla) → known API paths

---

## Measurement

Track discovery effectiveness by:

| Metric | Current | Target |
|--------|---------|--------|
| Total source configs | 1,219 | 3,000+ |
| Active sources (producing events) | 61 | 500+ |
| Future events in DB | 2,615 | 10,000+ |
| Cities with events | 44 | 100+ |
| Free sources (no LLM cost) | 36 | 200+ |
| Estimated coverage of Finnish events | ~20% | 50%+ |
