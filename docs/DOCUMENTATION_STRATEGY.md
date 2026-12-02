# Hobby Events FI — Documentation Strategy

## Why This Structure

This project is designed to be **agent-operated with human oversight**. The documentation exists primarily so an AI agent (Claude Code, Cursor, etc.) can:

1. Add new event sources without human help
2. Debug pipeline failures autonomously
3. Know when to STOP and ask a human
4. Keep docs current as code changes (because the docs are next to the code)

### Two-Tier Documentation

**Module docs** (`docs/<topic>/`) — specific to one part of the pipeline. An agent adding a source reads `docs/sources/`. An agent fixing dedup reads `docs/pipeline/DEDUPLICATION.md`. Narrow scope = less context window waste.

**Project-level docs** (`CLAUDE.md`, `README.md`, this file) — cross-cutting rules that affect everything. Safety rules, architecture overview, the Definition of Done checklist.

```
hobby-events-fi/
├── CLAUDE.md                      ← AI entry point (read first, always)
├── README.md                      ← Human entry point + project overview
├── docs/
│   ├── DOCUMENTATION_STRATEGY.md  ← This file
│   ├── sources/
│   │   ├── ADDING_SOURCES.md      ← Guide for onboarding new sources
│   │   └── CONFIG_REFERENCE.md    ← YAML config field reference
│   ├── extractors/
│   │   └── LLM_EXTRACTION.md      ← Prompt design, cost, quality tuning
│   ├── pipeline/
│   │   ├── NORMALIZATION.md       ← Date, city, price, category logic
│   │   ├── DEDUPLICATION.md       ← Strategy, thresholds, edge cases
│   │   └── FINNISH_LOCALE.md      ← Finnish-specific handling
│   ├── database/
│   │   └── SCHEMA.md              ← PostgreSQL schema, indexes, queries
│   ├── tasks/
│   │   └── EXAMPLE_TASK.md        ← Task file template
│   └── DEPLOYMENT.md              ← Production deployment guide
├── .ai/
│   └── rules/
│       ├── agent-workflows.md     ← Step-by-step task procedures
│       ├── sources.md             ← Rules for source config work
│       └── pipeline.md            ← Rules for pipeline changes
└── config/sources/                ← YAML configs (one per source)
```

---

## Decision Matrix: Where Does My Doc Go?

| Question | Location |
|----------|----------|
| Affects the whole project? (safety rules, architecture, standards) | `CLAUDE.md` or `README.md` |
| About adding/configuring sources? | `docs/sources/` |
| About how extraction works? | `docs/extractors/` |
| About normalization, dedup, or geocoding? | `docs/pipeline/` |
| About database schema or queries? | `docs/database/` |
| Step-by-step procedure for a task? | `.ai/rules/agent-workflows.md` |
| Agent coding rules? | `.ai/rules/<topic>.md` |

**Rule of thumb:** If a doc helps with ONE type of task, it goes in the topic folder. If it's needed for ALL tasks, it goes in `CLAUDE.md`.

---

## Lifecycle Rules

### When adding a new doc

1. Create it in the appropriate `docs/<topic>/` folder
2. Update `CLAUDE.md` § Documentation Index
3. If it describes a workflow, also add steps to `.ai/rules/agent-workflows.md`

### When modifying code

If you change behavior documented in a `docs/` file, update the doc in the same commit. The doc is in the same repo — no excuses.

### When adding a new source

No doc changes needed unless the source required a new pattern (new fetcher type, unusual extraction, etc.). Just update `CLAUDE.md` § Source Configs table.

---

## Agent Context Efficiency

The documentation is structured so an agent doing a specific task loads the **minimum docs needed**:

| Task | Files the agent reads | Context cost |
|------|----------------------|-------------|
| Add a source | `CLAUDE.md` (skim) + `ADDING_SOURCES.md` + `CONFIG_REFERENCE.md` | ~3 files |
| Fix extraction | `CLAUDE.md` (safety rules) + `LLM_EXTRACTION.md` | ~2 files |
| Fix dedup bug | `CLAUDE.md` (safety rules) + `DEDUPLICATION.md` | ~2 files |
| New fetcher type | `CLAUDE.md` + `.ai/rules/agent-workflows.md` § "Adding a Fetcher" + `base.py` | ~3 files |
| Schema change | `CLAUDE.md` + `.ai/rules/agent-workflows.md` § "Changing NormalizedEvent" | ~2 files |

Compare to a monolithic `ARCHITECTURE.md` that forces the agent to read 5000 words about dedup when it's just adding a source config.
