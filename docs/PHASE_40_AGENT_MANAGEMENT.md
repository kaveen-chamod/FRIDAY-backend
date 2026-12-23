# Phase 40 · Agent management

Open **Agents** after the next planned backend launch and frontend deployment. These are managed records in Friday's existing shared runtime. Deployment enables task dispatch. It does not install a service, start a permanent background worker or change any Forex settings.

| Phase | Implementation |
| --- | --- |
| 40.1 | Audited factory, lifecycle, permissions, explicit delegation, run records, approvals and dashboard. Found a pause/resume path around approval, mixed-tenant counters, reusable approvals and a placeholder text success. |
| 40.2 | Prompt builder handles additional Sinhala and mixed English keywords. Short prompts request clarification. Unknown topics can fall back to the research template. |
| 40.3 | Factory stages a template-based configuration with a purpose, instructions, tools, skills, restrictions, channels and policy. It does not generate executable plugins. |
| 40.4 | Permissions & recovery lets the owner select template tools and skills. Edits create a new version pending approval. A high-risk tool grant is consumed once for matching agent, tenant, version and arguments. Earlier unbound grants need a new approval. |
| 40.5 | Review the configuration checks in agent details. They check settings, not third-party credentials or live tool availability. |
| 40.6 | Approve the reviewed version with the existing owner controls. Only paused agents can resume directly. Disabled agents require deployment approval. Archived agents remain inactive. |
| 40.7 | Refresh the agent list for a snapshot. Last run indicators cover the tenant's latest 100 runs. Task counts are historical. A last success is not a live heartbeat. Pending approvals are separate. |
| 40.8 | Inspect run failures, pause the agent, and stage an earlier configuration version. Approve the replacement after review. This does not undo external actions, retry failed operations or restore credentials. |
| 40.9 | Team report takes two distinct active agents with document_processing and reporting. The first stage removes exact duplicate trimmed lines. The second numbers them. This fixed workflow uses no model or external tools. Existing peer delegation needs an explicit grant and queues work only. |
| 40.10 | Agent list, detail and team controls use the existing dashboard. Test suites include isolated owner workflow, version gates, tenant isolation, mocked tools and provider, and React rendering. |

## Text tasks

For an ordinary text generation task select the provider checkbox in agent detail. The request sends agent instructions and task text to the configured Friday provider. No agent memory, saved knowledge, or tools are attached in this mode. API usage may incur cost. Use non-sensitive text. The result is saved in local task history. If no responder is connected or selected, the text runtime reports BLOCKED. This does not affect tool-based tasks.

## Verification boundaries

Tests use temporary stores, synthetic inputs and simulated services. No production agent deployment, external tool execution, voice changes, trading access or live browser session is needed. No continuous monitoring was added.
