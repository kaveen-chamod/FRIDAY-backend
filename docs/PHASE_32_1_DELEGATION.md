# Private text delegation

The web text chat uses its existing master passphrase. Telegram uses the existing verified private owner chat. These examples run local jobs without calling a language model. The parser recognizes specific request patterns.

| Request | Work |
| --- | --- |
| Friday, මම අද කරන්න පොරොන්දු වුණු වැඩ ටික බලලා වැදගත්කම අනුව පිළිවෙළකට හදලා මට කියන්න. | Rank open commitments recorded today in Asia/Colombo |
| Mage porondu tika ikmanata balala denna | High queue priority for the pending report |
| Check system health and list my pending tasks | Collect commitments, then read local service state |
| Compare Alpha 8 and Beta 7 out of 10 | Compare two supplied ratings |
| Show my tasks | List the 20 most recent jobs |
| Show result of task abcdef1234 | Retrieve the saved report |
| Please cancel task abcdef1234 | Cancel that queue entry |
| Retry task abcdef1234 | Retry a failed step |

Use the returned ten-character ID. Jobs usually return in the original reply. After roughly four seconds a queued job returns its ID for a later status request. No separate outbound message is scheduled.

The commitment report shows up to ten labels and the total count. Today refers to creation date, independent of subsequent edits. It does not infer due dates. For example, use `remember commitment Outline = [high] Draft outline`. Supported value prefixes in descending priority are [urgent], [high], unmarked and [low]. Sinhala equivalents are [හදිසි], [වැදගත්] and [අඩු]. Oldest first within each level. This order is independent of the job's queue priority.

Scope excludes arbitrary tool calls, trading, scheduled delivery and external actions. Unrecognized text follows the existing chat routes. Use the explicit Phase 32 commands for other supported queue operations.
