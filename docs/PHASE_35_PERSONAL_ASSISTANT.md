# Phase 35 · Personal planning

Use the existing authenticated web text chat or the verified owner's private Telegram chat. The new reports run on request. They do not publish to groups, add polling, run an AI prompt, write to the calendar or schedule notifications. Existing scheduled briefings are unchanged. Activate with the next normal backend startup and use the updated frontend.

| Request | Result |
| --- | --- |
| my day / අද මගේ වැඩ / ada mage wada | A draft using Colombo time, pending tasks, work in progress and open commitments |
| my day tomorrow / හෙට මගේ වැඩ | Tomorrow's draft |
| my morning / උදේ සාරාංශය / ude summary eka | Priorities, goals, suggested times and a related past record |
| my evening / හවස සාරාංශය / hawasa summary eka | Tasks completed today, remaining work and goals |
| my habits / මගේ පුරුදු | Completion periods repeated on at least three different days in the last 30 days, plus selected saved preferences |
| my goals / මගේ ඉලක්ක | Active goals, progress and average remaining units per calendar day when a deadline is known |
| my unfinished work / මගේ ඉතිරි වැඩ | Up to 12 open items with overdue and in-progress status |
| my priorities / my next step | Ordered work or a first recommendation with its reason |
| my promises | Incomplete commitments and their exact memory references |
| my knowledge thesis / my lessons thesis | Grouped records matching all query words, or matching corrections, failures and decisions |

## Preferences and commitments

Use existing private memory commands, for example:

- `remember preference focus = Science`
- `remember preference work hours = 09:00-17:00`
- `remember preference suggestions = off`
- `remember commitment Return book = [high] [due 2026-12-24] Library`
- `complete memory M1.1` with the actual reference from the report.

Use the existing personal planner for adding tasks, completing tasks and updating goal progress. A saved focus breaks task ties and promotes matching goals. Deadlines already missed come first, then work due by the selected day, then other tasks. Within a group, lower priority numbers come first. Commitments use a 30-minute estimate. An unmarked commitment has priority 2. A date alone is due by the end of the local day. A time without a zone is interpreted in Asia/Colombo.

The private timetable uses saved appointments and approved blocks, not a live Calendar lookup. It is a suggestion only. Default hours are 08:00–21:00 with a ten-minute gap after blocks. Long tasks are not shortened to fit. The existing calendar-connected day planner also uses the revised slot logic and keeps its separate approval step.

Pattern counts reflect recorded completion times, not inferred productivity. Related records use common title words and do not run instructions from memory. Corrections take precedence over failures and decisions. No model is trained. Retrieval is bounded to 200 personal tasks per status and the report shows a subset for readability. No private information was seeded by the upgrade.

Tests in tests/test_phase35.py use a temporary vault, temporary SQLite and simulated calendar data.
