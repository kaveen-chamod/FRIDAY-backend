import pytest
from fastapi import HTTPException
from app.agent_ecosystem import router
from app.agent_ecosystem.factory import UniversalAgentFactory, AgentFactoryError
from app.agent_ecosystem.runtime import SharedAgentRuntime, AgentRuntimeError
from memory.persistence import PersistenceStore


@pytest.fixture
def factory(tmp_path):
    store = PersistenceStore(tmp_path/"agents.db")
    try:
        yield UniversalAgentFactory(store=store)
    finally:
        store.close()


def create(f, name="Helper", tenant="master_default"):
    return f.create_from_template(template_id="research", name=name, tenant_id=tenant)["agent_id"]


def active(f, name="Helper"):
    aid = create(f, name)
    f.approve_and_deploy(aid)
    return aid


@pytest.mark.parametrize("prompt,template",[
    ("මගේ කේත දෝෂ පරීක්ෂා කරන agent", "software_developer"),
    ("research ownership of project", "research"),
    ("manage customer support tickets","customer_support"),
    ("email agent ekak hadanna","email_management")])
def test_design(factory,prompt,template):
    agent = factory.create_from_prompt(prompt_text=prompt)["agent"]
    assert agent["template_id"] == template
    assert factory.check_configuration(agent)["skills"]
    assert agent["status"] == "AWAITING_APPROVAL"


def test_gate(factory):
    aid = create(factory)
    with pytest.raises(AgentFactoryError):
        factory.set_lifecycle_state(aid,"pause")
    factory.set_lifecycle_state(aid,"disable")
    with pytest.raises(AgentFactoryError):
        factory.set_lifecycle_state(aid,"resume")
    factory.approve_and_deploy(aid)
    factory.set_lifecycle_state(aid,"archive")
    with pytest.raises(AgentFactoryError):
        factory.approve_and_deploy(aid)


def test_recovery(factory):
    aid = active(factory)
    v2 = factory.update_agent_config(aid, {"allowed_skills":[]})
    assert v2["status"]=="AWAITING_APPROVAL"
    assert not v2["config"]["allowed_skills"]
    v3 = factory.rollback_version(aid,1)
    assert v3["status"]=="AWAITING_APPROVAL"
    assert factory.approve_and_deploy(aid)["config"]["allowed_skills"]


def test_changed_approval(factory):
    aid = create(factory)
    factory.update_agent_config(aid, {"allowed_skills":[]})
    with pytest.raises(AgentFactoryError):
        factory.approve_and_deploy(aid, expected_version=1)
    assert factory.approve_and_deploy(aid,expected_version=2)["status"]=="ACTIVE"


def test_scope(factory,monkeypatch):
    monkeypatch.setattr(router,"_get_factory",lambda:factory)
    aid = create(factory)
    request = router.AgentScope(tools=[],skills=["reporting"],version=1)
    assert router.api_stage_scope(aid,request)["agent"]["config"]["allowed_tools"] == []
    with pytest.raises(HTTPException):
        router.api_stage_scope(aid,request)
    with pytest.raises(HTTPException):
        router.api_stage_scope(aid,router.AgentScope(tools=["agent_manager"],skills=[],version=2))


def test_team(factory):
    a,b = active(factory,"One"),active(factory,"Two")
    rt = SharedAgentRuntime(store=factory.store)
    result = rt.team_report("master_default",a,b,"apple\napple\npear")
    assert result["output"] == "1. apple\n2. pear"
    assert len(set(result["tasks"])) == 2
    rows = rt.get_monitoring_summary()["agents"]
    assert all(row["task_counts"]=={"DONE":1} and row["health"]=="LAST_RUN_OK" for row in rows)
    factory.set_lifecycle_state(b,"pause")
    with pytest.raises(AgentRuntimeError):
        rt.team_report("master_default",a,b,"apple")
    assert rt.get_monitoring_summary()["recent_runs_count"] == 2


def test_team_skills(factory):
    a,b = active(factory,"One"),active(factory,"Two")
    factory.update_agent_config(a,{"allowed_skills":[]})
    factory.approve_and_deploy(a)
    with pytest.raises(AgentRuntimeError):
        SharedAgentRuntime(store=factory.store).team_report("master_default",a,b,"data")


def test_isolation(factory):
    a = active(factory)
    b = create(factory,"Other","other")
    store = factory.store
    store.record_agent_run(agent_id=b,tenant_id="other",task_id="x",status="FAILED",tokens_used=99)
    store.create_agent_approval(agent_id=b,tenant_id="other",action_name="test",risk_level="HIGH",payload={})
    data = SharedAgentRuntime(store=store).get_monitoring_summary()
    assert data["total_tokens_used"]==data["failed_runs_count"]==data["pending_approvals_count"]==0
    assert data["agents"][0]["agent_id"]==a
    assert data["agents"][0]["health"]=="NO_RECENT_RUN"


def test_failure(factory):
    aid = active(factory)
    def fail(*args):
        raise ValueError("private text")
    rt = SharedAgentRuntime(store=factory.store,llm_responder=fail)
    with pytest.raises(ValueError):
        rt.run_task(agent_id=aid,tenant_id="master_default",task_prompt="demo")
    snap = rt.get_monitoring_summary()
    assert snap["agents"][0]["task_counts"]=={"FAILED":1}
    assert snap["agents"][0]["health"]=="REVIEW"
    assert "private text" not in str(snap)


def test_provider_opt_in(factory,monkeypatch):
    agent = active(factory)
    rt = SharedAgentRuntime(store=factory.store)
    sent = []
    from types import SimpleNamespace
    from core import gemini
    def fake(prompt):
        sent.append(prompt)
        return SimpleNamespace(text="Sample")
    monkeypatch.setattr(gemini,"call",fake)
    opts = dict(agent_id=agent,tenant_id="master_default",task_prompt="Describe trees")
    assert rt.run_task(**opts)["status"]=="BLOCKED"
    assert not sent
    assert rt.run_task(**opts,use_provider=True)["output"]=="Sample"
    assert len(sent)==1 and "Describe trees" in sent[0]
    with pytest.raises(AgentRuntimeError):
        rt.run_task(**opts,use_provider=True,tool_name="web_search")


def test_approval_once(factory):
    aid = factory.create_from_template(template_id="email_management")["agent_id"]
    factory.approve_and_deploy(aid)
    calls=[]
    rt = SharedAgentRuntime(store=factory.store,tool_executor=lambda name,args:calls.append(name))
    def request(target, approval=None):
        return rt.run_task(agent_id=aid,tenant_id="master_default",task_prompt="demo",tool_name="email_gmail",
                           tool_args={"action":"send","to":target},approval_id=approval)
    key = request("first")["approval_id"]
    factory.store.resolve_agent_approval(key,True)
    assert request("second",key)["status"]=="AWAITING_APPROVAL"
    assert request("first",key)["status"]=="COMPLETED"
    assert request("first",key)["status"]=="AWAITING_APPROVAL"
    assert calls==["email_gmail"]
