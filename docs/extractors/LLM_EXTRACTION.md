# LLM Extraction

> **Module:** Extractors
> **Cross-cutting:** [Config Reference](../sources/CONFIG_REFERENCE.md) | [Safety Rules](../../CLAUDE.md) § Safety Rule 2

## How It Works

The LLM extractor (`src/events/extractors/llm.py`) sends cleaned HTML to Claude with a structured extraction prompt. Claude returns a JSON array of events matching the `RawEvent` schema.

### Pipeline

```
Raw HTML
    → Strip <script>, <style>, <nav>, <footer>, <noscript>
    → Strip display:none elements
    → Scope to css_selector (if configured)
    → Truncate to 100k chars (if needed)
    → Send to Claude with SYSTEM_PROMPT + source-specific hint
    → Parse JSON response
    → Validate each item as RawEvent
    → Return list[RawEvent]
```

## The System Prompt

The system prompt in `SYSTEM_PROMPT` (in `llm.py`) defines:

1. **What to extract** — events only (camps, courses, workshops, competitions, classes, seminars, meetups, performances, exhibitions)
2. **What to ignore** — news articles, blog posts, general announcements, product listings
3. **Output format** — JSON array with specific fields
4. **Date format** — ISO 8601
5. **Fallback behavior** — return `[]` if no events found

### Prompt Design Principles

- **Strict output format.** The prompt demands JSON only, no markdown, no explanation. This prevents parsing failures.
- **Negative examples matter.** "Do NOT extract news articles" is as important as "extract events."
- **Source-specific hints supplement, not override.** The `extract.hint` field in YAML adds instructions; it doesn't replace the system prompt.
- **Default city is explicit.** The user prompt includes `DEFAULT CITY: <city>` so Claude doesn't have to guess.

### Changing the Prompt

**This is high-risk.** A prompt change affects ALL LLM-extracted sources. Before changing:

1. Test against at least 3 different source types (blog, calendar, portal)
2. Compare output to the previous version
3. Check for regressions: lost events, phantom events, wrong dates
4. Document the change and rationale here

## Cost Management

| Factor | Impact | How to Reduce |
|--------|--------|--------------|
| Page size | Larger pages = more input tokens | Use `css_selector` to scope |
| Number of sources | More sources = more API calls | Use `ical` and `json_map` where possible |
| Extraction frequency | Daily vs weekly | Set appropriate `schedule` per source |
| Model choice | Opus vs Sonnet | Sonnet is sufficient for extraction |
| Truncation | Pages >100k chars are truncated | Most event pages are well under this |

### Cost Estimate

- Average page after cleaning: ~5,000-15,000 tokens input
- Average extraction output: ~500-2,000 tokens
- Cost per page (Sonnet): ~$0.001-0.005
- 500 HTML sources daily: ~$2-5/day
- Monthly: ~$60-150

### Reducing Costs

1. **Always check for APIs first.** A 5-minute investigation can save $0.005/day per source forever.
2. **Use `css_selector`.** Sending just the event listing instead of the full page cuts tokens by 50-80%.
3. **Set appropriate schedules.** A small gym updating monthly doesn't need daily scrapes.
4. **Cache unchanged pages.** If the HTML hasn't changed since last fetch, skip extraction. (Not yet implemented — good enhancement.)

## Error Handling

| Error | Cause | Resolution |
|-------|-------|-----------|
| `llm_json_error` | Claude returned non-JSON (markdown, explanation) or JSON that is not an array of objects | `LlmError` `llm_error: unreadable answer ...`: the run fails, the page hash is cleared and the page is extracted again next run. Error category `llm_answer`: three such runs in a row let `events health --auto-fix` switch the source off. Check the page, `css_selector` and `hint` |
| `event_parse_error` | One event in the array failed validation | Logged and skipped; other events still processed |
| `llm_extract_error` | API error (rate limit, timeout) | `LlmError`, category `llm`, never switches the source off; retried on next scheduled run |
| `html_truncated` | Page > 100k chars | Use `css_selector` to reduce size |
| Empty result `[]` | Claude found no events on the page | Check `css_selector`, check if page structure changed |
