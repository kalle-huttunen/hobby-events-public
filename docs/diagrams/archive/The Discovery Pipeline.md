The Discovery Pipeline
The idea is simple: you already have a pipeline that goes from URL → config → events. You just need a pipeline before that which goes from seed data → URLs.
Finland gives you three seed databases that together cover most of the territory:
Lipas (lipas.fi) — the Ministry of Education's national sports facility database. It has a public API with thousands of venues, each with a name, city, type, and often a website URL. That's your biggest seed. You query for every swimming hall, gym, dance studio, climbing wall, martial arts dojo — and you get back their website URLs.
Patentti- ja rekisterihallitus (PRH) — the Finnish association register. Every registered association (yhdistys) in Finland is listed. There are roughly 100,000 of them, and a huge portion are hobby-related: sports clubs, music societies, craft guilds, scouting groups. The register includes the association name and municipality, and many have websites discoverable by name search.
National federation member lists — most sport federations (judoliitto, palloliitto, etc.) list their member clubs with websites. That's 50-80 federation pages, each containing 20-500 club links.
So the automated discovery loop looks like this:
  ::view-transition-group(*),
  ::view-transition-old(*),
  ::view-transition-new(*) {
    animation-duration: 0.25s;
    animation-timing-function: cubic-bezier(0.19, 1, 0.22, 1);
  }
VvisualizeVvisualize show_widgetThe pipeline has three stages, and the key insight is that each stage can be extremely cheap because you're using the LLM for classification (yes/no, fast, Haiku), not extraction (the expensive part comes later, and only for sites that actually have events).
Stage 1: Seed URL collection (nearly free)
Lipas API — you query it programmatically. "Give me all sports facilities of type X with a website URL." This returns thousands of URLs at zero cost — it's a public REST API. You get gyms, swimming halls, climbing walls, dance studios, ice rinks, all with their website addresses.
PRH association register — the Finnish Patent and Registration Office publishes association data. You search for associations with hobby-related keywords in their name or purpose statement (urheilu, tanssi, musiikki, käsityö, etc.) and for each one, do a quick web search for their website. Many small clubs don't have websites — that's fine, you skip them.
Federation member lists — you fetch each federation's "member clubs" page (judoliitto.fi/seurat, palloliitto.fi/seurat, etc.) and extract the links. This is ~80 pages, each containing 20-500 club URLs. An LLM or even a simple link extractor handles this.
Search engine — programmatic searches like site:*.fi "tapahtumat" or "kalenteri" inurl:events cast a wide net. Google's Custom Search API gives 100 free queries/day, or you use SerpAPI or similar.
After this stage you have maybe 5,000-15,000 candidate URLs. Cost: essentially zero (API calls and a few search queries).
Stage 2: Event page detection (the clever part)
Most of those 15,000 URLs are homepage URLs. A gym's homepage doesn't have events — but their /tapahtumat/ or /events/ or /kalenteri/ page does. And many sites don't have event pages at all.
So you need a lightweight crawler that for each URL: fetches the homepage, scans for links that look like event pages (common patterns: /tapahtumat, /events, /ajankohtaista, /kalenteri, /calendar, /aikataulu), and if found, fetches that page too. Then you send the page content (or just the nav links + page titles) to Haiku with a simple classification prompt:
"Does this website have a page listing upcoming events, classes, or activities? If yes, what is the URL of that page? Reply with JSON: {has_events: bool, event_url: string|null, page_type: 'calendar'|'blog'|'list'|null}"
This is a tiny Haiku call — maybe 2,000 input tokens, 50 output tokens per site. At Haiku pricing ($1/$5 per MTok) with the Batch API (50% off), that's about $0.0001 per site. Classifying 15,000 sites costs roughly $1.50 total.
The expected yield: maybe 3,000-5,000 sites actually have event pages. The rest are pure informational sites, dead links, or clubs that only communicate via Facebook.
Stage 3: Auto-configure and auto-test (this already exists)
For each site that has events, you run the config_generator.analyze_url() function we already built. That's a slightly larger Haiku call (maybe 8,000 input tokens including the cleaned HTML) — roughly $0.004 per site with Batch. For 4,000 sites: $16 total.
Then you auto-test each generated config with a dry-run extraction. The dry-run uses the actual extractor (LLM for HTML sources) to pull events. This is the most expensive step — but you only do it once per source to validate. For 4,000 sites at ~$0.003 per page: $12 total.
After the auto-test, you automatically enable configs that returned at least 1 event with a valid date and city. Configs that returned 0 events or had errors go to a human review queue.
What the numbers actually look like
StageSites processedCost per siteTotal costSeed URL collection15,000~free~$0Event page classification (Haiku batch)15,000$0.0001~$1.50Config generation (Haiku batch)4,000$0.004~$16Validation dry-run (Haiku batch)4,000$0.003~$12Total one-time discovery cost~$30
Thirty dollars to discover and auto-configure essentially every hobby event source in Finland that has a website. That's a Thursday afternoon coffee budget.
What still needs a human
The auto-discovery pipeline will produce three buckets:
Auto-enabled (~60-70%) — the config was generated, the dry-run returned events with dates, everything checks out. These go live automatically.
Needs tuning (~20-25%) — the dry-run returned events but some are garbage (news posts mixed in, missing dates, wrong city). These need someone to adjust the extract.hint or css_selector. An agent can do most of this autonomously with a few iterations.
Failed (~10-15%) — the site is JS-heavy and needs Playwright, the page structure is unusual, the events are in PDFs or images, or the site is behind a login. These either need manual investigation or you skip them — they're the long tail of the long tail.
The self-sustaining loop
Once the initial discovery is done, you add a re-discovery cron that runs monthly:

Re-query Lipas and PRH for new registrations
Re-check sites that previously had no events (they might have added an events page)
Monitor existing sources for failures (site redesigns, URL changes)
Alert on sources that haven't produced new events in 60 days

This monthly sweep costs another ~$5 and catches new clubs, seasonal sources that go dormant and come back, and sites that redesigned their event pages.
Your actual role shrinks to almost nothing
After the initial setup, your recurring involvement becomes: reviewing the monthly "needs tuning" queue (maybe 10-20 configs that need hint adjustments), and occasionally adding a seed URL when you hear about a new platform or data source. We're talking 30 minutes a month, not hours per week. The system feeds itself from public databases that are continuously updated by Finnish institutions.
The only thing you can't fully automate is knowing about sources that have zero web presence — the scout troop that only uses WhatsApp, the knitting circle that meets at the library with no online listing. But those are, by definition, undiscoverable by any automated system. Everything with a URL can be found.
