# Outreach Pipeline

Contact organizations to request API/iCal access for event sources currently using expensive LLM extraction.

## Flow

```
1. events outreach targets       See which LLM sources haven't been contacted
2. events outreach research      Research orgs + draft emails (Claude Code headless)
3. events outreach send          Send drafts to YOUR inbox via SMTP
4. You review + forward          Manually forward to the org
5. Org replies to you            You forward reply to the replies inbox
6. events outreach check-replies Poll IMAP, extract URLs, auto-onboard
```

## CLI Commands

```bash
events outreach targets [--country FI] [--limit 50]     # List outreach candidates
events outreach research [--source X] [--limit 5]       # Research + draft
events outreach drafts                                    # Show pending drafts
events outreach send [--source X] [--limit 10]           # Send drafts to your email
events outreach check-replies                             # Poll inbox for replies
events outreach status                                    # Dashboard
```

## Setup

Add to `.env`:

```
OUTREACH_SMTP_HOST=smtp.gmail.com
OUTREACH_SMTP_PORT=587
OUTREACH_SMTP_USER=your-email@gmail.com
OUTREACH_SMTP_PASS=your-app-password
OUTREACH_IMAP_HOST=imap.gmail.com
OUTREACH_IMAP_USER=replies-inbox@gmail.com
OUTREACH_IMAP_PASS=app-password-for-replies
OUTREACH_USER_EMAIL=your-email@gmail.com
```

For Gmail, use [app passwords](https://myaccount.google.com/apppasswords) (requires 2FA enabled).

## How It Works

### Research (gated pre-fetch + tool-less Claude Code)

For each target source:
1. `researcher.py` fetches the organization homepage and common contact paths through `FetchGate`
2. Strips scripts/styles, preserves `mailto:` links, and pipes the text over `stdin` to `claude -p --tools ""`
3. Extracts contact email addresses (preferring technical/webmaster), CMS/platform, and any visible API or iCal hints

### Email Drafts

Claude Code drafts a personalized email in the org's country language (Finnish, Estonian, etc.). The draft:
- Explains the hobby events project
- Mentions the benefit (more visibility for their events)
- Asks for iCal feed, API endpoint, or JSON data
- If WordPress detected, mentions WP REST API specifically

Falls back to a simple template if Claude Code is unavailable.

### Email Format

Drafts arrive in your inbox like this:

```
Subject: [Outreach:source-id] Tapahtumatietojen rajapintapyyntö
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
FORWARD TO: info@organization.fi
Source: source-id
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

[personalized email body]
```

The `[Outreach:source-id]` tag in the subject is how replies get matched back to the source.

### Reply Processing

When you forward an org's reply to the replies inbox:

1. IMAP polling reads unseen messages with `BODY.PEEK[]` so unrelated mail stays unread
2. Matches the reply to an existing `outreach_log` row via `[Outreach:source-id]` or parsed sender domain
3. Validates and probes candidate URLs through `FetchGate` (blocking private/internal hosts)
4. If an iCal or API feed validates in a dry-run, updates the source config and marks the message `\Seen`
5. Updates `outreach_log` status (`replied` or `onboarded`)

## Database

Single `outreach_log` table tracks the full lifecycle:

| Column | Description |
|--------|-------------|
| `source_id` | The event source being contacted |
| `org_name`, `org_url` | Organization details |
| `contact_email` | Found contact address |
| `platform` | Detected CMS/platform |
| `subject`, `body` | Email draft content |
| `status` | `researched` → `drafted` → `sent_to_user` → `replied` → `onboarded` |
| `api_url`, `ical_url` | URLs from the org's reply |
| `reply_summary` | Brief summary of the reply |

## Module Structure

```
src/events/outreach/
├── models.py           # OutreachStatus, OutreachTarget, EmailDraft, RawReply, ReplyResult
├── researcher.py       # Claude Code headless → find contacts, detect platform
├── drafter.py          # Claude Code headless → draft personalized email
├── mailer.py           # SMTP send + IMAP poll + email parsing helpers
└── reply_processor.py  # Process replies, extract URLs, auto-onboard
```

## Deployment

`deploy/events-outreach-poll.timer` polls the IMAP inbox every 10 minutes.

```bash
systemctl --user status events-outreach-poll.timer
journalctl --user -u events-outreach-poll.service --since today
```
