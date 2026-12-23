# Phase 30 · Private memory

Use the existing Master session in Settings → Private memory or send text in the owner's private Telegram chat. Telegram delivery still passes through Telegram. This is a shared store for the single owner of one backend installation. It is separate from the older family history, automatic episodes and Forex ledgers. No historical chat is imported. Speech, group messages and the legacy memory tools are not private memory input channels.

## Examples

- `remember preference language = Sinhala`
- `remember preference length = short`
- `remember decision editor = VS Code`
- `remember relationship Nimal = project mentor`
- `remember commitment library = return the book on Friday`
- `remember project Friday = testing private memory`
- `remember failure printer = wrong paper size`
- `remember correction office = second floor`
- `මතක තියාගන්න සටහන පොත = ඉහළ රාක්කයේ`
- `recall project Friday`, `recall pending`, `recall today`, `recall yesterday decision`
- `what did we decide about editor?`, `මතකද පොත`, `mathakada Friday`
- `recall it` uses a unique selection for up to ten minutes in the same session. A reply to a private bot message containing a single memory reference can also select it. Use an exact reference across devices or after restart.
- `recall M1.1`, `correct memory M1.1 = revised value`, `forget memory M1.2`. Always use the actual reference shown. The final number changes with each update. For a commitment use `complete memory M2.1`.

The dashboard shows all matches. Chat shows up to ten matching labels or one full record. Search uses normalized text, not approximate semantic matching. Dates filter last update in Asia/Colombo. A duplicate label within a category never silently replaces a different value. Corrections replace the previous value. No version history is retained. A saved commitment is not a scheduled reminder. Stored decisions cannot change executable rules or trigger actions.

## Privacy and recovery

The default Windows location is %USERPROFILE%\.friday\owner-memory\<installation-id>. The installation ID depends on the absolute checkout path. Keep context.db and context.key safe. The records are encrypted with Fernet but anyone with both files can read them. Losing the key makes the data unreadable. Keep a protected backup of both while Friday is stopped. No automatic backup or cloud sync is configured for these files. This feature does not copy notes to Supabase. Multiple devices need access to the same running Friday backend.

Only allowlisted style choices for language (Sinhala, Singlish, English) and length (short, brief, detailed) are used as prompt defaults in eligible owner contexts. No arbitrary stored instructions are injected. The filter rejects common credentials and contact details, but it cannot recognize every secret. Never submit credentials. Deletion removes the active entry, not messages already sent, previous backups or displayed chat text.

## Validation

Temporary data only. Verified restart recovery, stale edits, simultaneous updates, deletion, encryption, missing keys, context expiry and separation, role checks, private Telegram reply mapping, and Settings component CRUD through headless Chrome with an isolated FastAPI test client. Production user data, external chats, trading and voice were not used for tests.
