# Phase 34 · Friday text conversations

This change takes effect on the next normal backend startup. No new account configuration or provider is required. It applies to ordinary Friday text chat and local service dialogue. Trading, approved task previews, private commands and other dedicated routes retain their own response formats.

| Phase | Behavior |
| --- | --- |
| 34.1 | Detect everyday Sinhala, Singlish and English in text. Explicit language requests take precedence. |
| 34.2 | Use frustration, concern, confusion and success cues for wording on this turn only. |
| 34.3 | Use existing scoped chat history for follow-ups. The presentation cache expires after ten minutes and holds at most 128 session and role combinations. |
| 34.4 | Detect repeated questions, remove duplicate introductory filler and shorten unchanged local status reports. |
| 34.5 | Ask for brief replies or numbered explanations without cutting off safety details. |
| 34.6 | Read fixed, permitted style preferences through the existing private preference path. |
| 34.7 | Ask for the missing topic after an ambiguous follow-up. A request to restate an answer has no model tools. |
| 34.8 | Offer a relevant next step based on available context, including a stopped Telegram service. |
| 34.9 | Keep a consistent respectful voice without requiring a title on every turn. |
| 34.10 | Use tests/test_phase34.py with simulated provider responses and isolated memory. |

## Examples

Try asking “What can you do?”, then “සිංහලෙන් කියන්න” and “කෙටියෙන් කියන්න”. Ask “Telegram status” followed by “ඊළඟට මොකද” for a local follow-up where service information is available.

Optional owner commands in authenticated private text chat include:

- `remember preference language = Sinhala`
- `remember preference tone = friendly`
- `remember preference length = short`
- `remember preference address = no sir`
- `remember preference suggestions = off`

Use the existing memory correction command and current record reference to change a saved value. Preferences affect ordinary model replies where private preferences are available. No preference records are created by the upgrade.

The presentation cache stores language, monotonic time, a canned reply if applicable and a digest for comparison. It does not retain raw turn text or mood labels. Existing history storage is unchanged. Provider wording varies. Tone guidance cannot guarantee a particular emotional interpretation or exact answer length.
