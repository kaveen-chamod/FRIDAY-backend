# Friday Phase 31

## Advice

In text chat, ask a question such as “Should I build a separate app or extend the current dashboard?” or “Give me an implementation plan for the new report.” Recognized advice turns use the configured provider with guidance for objectives, alternatives, dependencies, uncertainty and validation. They receive no action tools. A current-information question may use the permitted web search tool. An unavailable lookup is reported. Intent matching and interpretation of tool text are heuristics. They do not prove the accuracy of the model or a search result. Ordinary questions, existing simulation requests and the dedicated Forex routes retain their own handling. Live speech gets shared guidance, not the text-only comparison interface.

## Reproducible comparison

In private text chat or the web chat send one line.

`compare | speed=60, battery=40 | A: 9,6 | B: 7,10`

Give each criterion a weight above zero up to 100. Weights are normalized. Each option must supply a rating in the same order, from zero to ten, with higher always better. Use a rating for affordability, not an unconverted price. Use up to two decimal places. One to eight criteria and two to eight options are supported.

- `why` shows the weights and contributions.
- `recalculate | speed=90, battery=10` changes the weights for this comparison. Existing minimums are preserved. Specify /0 to remove one.
- `rescore | A: 9,9` changes A's ratings.
- `සසඳන්න | speed=60, battery=40/7 | A: 9,6 | B: 7,10` sets a hard minimum of seven for battery.
- `sasandanna | speed=60, battery=40 | A: 9,? | B: 7,10` asks for the unknown score instead of treating it as zero.

The score is the sum of each rating times its weight divided by the sum of weights. Missing ratings give ranges. An option failing a known minimum is excluded. A tie is reported. These scores are not probabilities or external evidence. Session-local comparisons expire after ten minutes, a topic switch or a restart. They trigger no tool calls.

## Optional private memory

Use the existing owner session. Save `remember preference laptop = speed=60,battery=40`. Use the actual reference returned in place of M1.1 in `compare | M1.1 | A: 9,6 | B: 7,10`. Only a current preference or decision with valid criteria is accepted. Private comparisons bypass the model and do not populate the ordinary follow-up cache. Repeat the full private comparison to change scores. No changes to trading settings or automatic execution are made by this feature.

## Verification

Temporary FastAPI instance without external credentials. Weighted selection, recalculation, explanation and a Sinhala missing-score question returned 200. A private reference without Master clearance returned 403. Unit tests use synthetic data and simulated provider calls. Production model accuracy, voice and real Telegram delivery require separate verification.
