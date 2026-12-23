# Phase 37 · Private research

Use the authenticated web text chat or the owner's private Telegram chat. Start with the word research. Sinhala and English topics are accepted. Commands and report labels use English.

1. Send `research how does solar storage work` or `research verify <short public statement>`.
2. Check the exact search text. Send `research approve <ID>` once within five minutes or `research cancel <ID>`. Approval sends the query to the search provider and requests public publisher pages. Avoid private information even with automatic filtering.
3. Read the timestamped report. Each numbered excerpt has a publisher and a URL. Use `research sources <ID>` for references.
4. Find the newest 12 matching entries with `research library [topic fragment]`. Use `research show <ID>` for a snapshot, `research refresh <ID>` for a new preview, or `research delete <ID>` to remove a saved entry.

## Implementation and limits

- 37.1–37.2 use DDGS and up to ten candidate URLs. At most four distinct publisher families are sampled. Public HTTPS pages only. Requests reject redirects, query strings, nonstandard ports and nonpublic DNS answers. The client pins a resolved address and verifies TLS against the original hostname. Some sites will be skipped.
- 37.3–37.5 match short relevant sentences. Claim checks compare literal wording. Differences in numbers or English negation with otherwise matching wording flag possible conflicts. Byline and date indicators help readers inspect provenance. Dates can be page metadata unrelated to publication. Publisher grouping is approximate. Paraphrases, translations, changed units, publisher independence and factual truth require human review.
- 37.6 and 37.9 return an extractive text report with inline references. No search snippets are used as evidence. No publisher text is passed to execution tools.
- 37.7–37.8 use a separate local SQLite library with encrypted records and the existing private memory key. Preserve the key together with the library. A maximum of 200 stored records includes pending searches. Expired previews are removed on the next request. Repeating the same topic within 24 hours can return a labelled snapshot. Some current-time keywords bypass reuse. Refresh whenever freshness matters.
- 37.10 uses synthetic pages and isolated temporary storage. Live search availability and production chat delivery require separate verification after the next planned restart.
