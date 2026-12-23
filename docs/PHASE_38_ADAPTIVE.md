# Phase 38 · Owner text preferences

Use authenticated web text chat or verified private owner Telegram. No new service, scheduled job, authentication setting or AI request is required. Changes to application code take effect on a later normal launch with the updated frontend.

| Part | How to use it |
| --- | --- |
| 38.1 | Send `call me Kaveen`, `don't call me sir`, or `adapt set language sinhala`. Explicit commands update the existing encrypted owner preference store. |
| 38.2 | Three matching short or detailed requests in one owner session with gaps under ten minutes can prompt a suggestion. The bounded cache stores a choice, count and timestamp per session. No implicit preference writes. |
| 38.3 | Use `adapt list`, then `adapt correct M1.1 detailed` or `adapt forget M1.1` with the actual current reference. |
| 38.4 | Try `adapt set length short` or `adapt set tone friendly`. Current instructions take priority. A saved name replaces a leading Sir in eligible owner text replies. |
| 38.5 | Urgency, frustration and success cues influence wording for this turn. No emotion profile is saved. |
| 38.6 | Use `adapt set focus English` then `my goals` to prioritize matching existing goals. Goal progress stays in the existing planner. |
| 38.7 | Revision checks reject stale corrections and deletions. Only restricted preference labels are accepted. |
| 38.8 | Goal reports suggest one unfinished task sharing a title word and may mention a period with completions on at least three distinct dates in 30 days. Nothing is scheduled. Use `adapt set suggestions off` to suppress optional nudges. |
| 38.9 | Existing action evidence checks are supplemented by narrow rules for unverified preference-save claims and address corrections. These checks cannot establish general factual accuracy or reliably infer emotion. |
| 38.10 | Run tests/test_phase38.py with an isolated home and test databases. |

Length accepts short or detailed. Language accepts Sinhala, Singlish or English. Tone accepts friendly, formal, direct or casual. Address accepts sir, no sir or no title. Name accepts a single Sinhala or Latin name. Suggestions accepts on or off. Focus accepts up to 65 characters. This feature does not retrain a model or modify any agent's execution settings.
