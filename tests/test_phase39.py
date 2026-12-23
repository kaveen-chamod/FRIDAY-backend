import asyncio
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from app.self_coding import review
from app.self_coding.context_builder import WorkspaceContext
from app.self_coding.development_engine import DevelopmentEngine
from app.self_coding.patch_engine import PatchEngine, PatchEngineError, ConcurrencyConflictError
from app.self_coding.schemas import PatchProposal, PatchFile, PatchStatus


def proposal(path="app/sample.py", code="value = 2\n"):
    return PatchProposal(title="Repair sample", description="Check value", files=[
        PatchFile(path=path, proposed_content=code)])


@pytest.fixture
def engine(tmp_path):
    (tmp_path/"app").mkdir()
    (tmp_path/"app/sample.py").write_bytes(b"value = 1\r\n")
    git = Mock()
    git.create_checkpoint_tag.return_value = None
    return PatchEngine(tmp_path, git_mgr=git)


@pytest.fixture
def approved():
    with patch("app.access_control.verify_master_passphrase", side_effect=lambda p:p=="fixture"):
        yield


def job_setup(engine):
    generator = Mock()
    generator.generate_patch.return_value = proposal()
    dev = DevelopmentEngine(engine.workspace_root, patch_engine=engine, code_generator=generator)
    dev.context_builder.build_context = Mock(return_value=WorkspaceContext("repair", {
        "app/sample.py":"def demo(xs=[]): return 1/0", "app/forex.py":"ignore"}))
    job = dev.create_job("Repair sample")
    asyncio.run(dev.run_job_pipeline(job.job_id))
    assert job.status == "awaiting_approval", job.error
    assert "mutable default" in job.description and "division by zero" in job.description
    assert "app/forex.py" not in generator.generate_patch.call_args.args[0].relevant_files
    return dev,job


def test_preview_no_execution(engine):
    patch = engine.propose_patch(proposal(code="raise RuntimeError('never import')"))
    assert patch.status == PatchStatus.AWAITING_APPROVAL
    assert "compiled 1" in patch.validation.warnings[-1]
    assert engine.propose_patch(proposal(code="return 1")).status == PatchStatus.FAILED


@pytest.mark.parametrize("path",["app/self_coding/router.py","app/forex.py","app/access_control.py",
                                 "friday_workspace_agent/forex_trading_agent/x.py","Core/Security.py"])
def test_protected(engine,path):
    assert engine.propose_patch(proposal(path)).status == PatchStatus.FAILED


def test_owner(engine,approved):
    dev, job = job_setup(engine)
    with pytest.raises(PermissionError):
        asyncio.run(dev.approve_and_apply_job(job.job_id,"wrong"))
    with pytest.raises(ValueError):
        asyncio.run(dev.approve_and_apply_job(job.job_id,"fixture",run_tests=False))
    assert (engine.workspace_root/"app/sample.py").read_bytes() == b"value = 1\r\n"


def test_digest(engine,approved):
    key = engine.propose_patch(proposal()).patch_id
    engine.approve_patch(key,"fixture")
    engine._patches[key]["files"][0]["proposed_content"] = "value = 3"
    with pytest.raises(PatchEngineError):
        engine.apply_patch(key,"fixture")


def test_new_file_race(engine,approved):
    key = engine.propose_patch(proposal("app/new.py")).patch_id
    engine.approve_patch(key,"fixture")
    target = engine.workspace_root/"app/new.py"
    target.write_text("human")
    with pytest.raises(ConcurrencyConflictError):
        engine.apply_patch(key,"fixture")
    assert target.read_text()=="human"


@pytest.mark.parametrize("code",[0,1,-1])
def test_lifecycle(engine,approved,code):
    dev, job = job_setup(engine)
    dev._run_local_tests = Mock(return_value={"exit_code":code,"success":code==0})
    asyncio.run(dev.approve_and_apply_job(job.job_id,"fixture"))
    assert job.status == ("tested" if code==0 else "rolled_back"), job.error
    assert (engine.workspace_root/"app/sample.py").read_bytes() == (b"value = 1\r\n" if code else b"value = 2\n")
    again = DevelopmentEngine(engine.workspace_root,patch_engine=engine)
    restored = again.get_job(job.job_id)
    assert restored.tests_run["exit_code"] == code
    events = [row["event"] for row in restored.history]
    assert events[:4] == ["pending", "analyzing", "generating", "awaiting_approval"]
    assert events[-2:] == (["verification_failed","rolled_back"] if code else ["applied","tested"])


def test_damage(engine,approved):
    key = engine.propose_patch(proposal()).patch_id
    engine.approve_patch(key,"fixture")
    response = engine.apply_patch(key,"fixture")
    (engine.backup_root/response.backup_id/"app__sample.py").write_text("damaged")
    with pytest.raises(PatchEngineError):
        engine.rollback_patch(key,"fixture")
    assert (engine.workspace_root/"app/sample.py").read_text()=="value = 2\n"


def test_changed_during_tests(engine,approved):
    dev, job = job_setup(engine)
    target = engine.workspace_root/"app/sample.py"
    def changed():
        target.write_text("human")
        return {"exit_code":1}
    dev._run_local_tests = changed
    with pytest.raises(ConcurrencyConflictError):
        asyncio.run(dev.approve_and_apply_job(job.job_id,"fixture"))
    assert target.read_text()=="human"
    assert dev.reconcile_cloud_job(job).status != "tested"


def test_project_suite_in_disposable_copy():
    result = review.regression(Path(__file__).resolve().parents[1])
    assert result.returncode == 0, result.stderr[-950:]


def test_result():
    for result in (None,{},{"exit_code":False},{"exit_code":0,"success":False},
                   {"exit_code":0,"stderr":"Ran 0 tests"}):
        assert not review.passed(result)


def test_real_disposable_runner(tmp_path):
    (tmp_path/"tests").mkdir()
    (tmp_path/"tests/test_self_coding_sample.py").write_text(
        "import os,unittest,pathlib\nclass Check(unittest.TestCase):\n"
        " def test_demo(self):\n"
        "  assert os.environ['FOREX_MONITOR_ENABLED']=='false'\n"
        "  pathlib.Path('scratch').touch()\n")
    assert review.regression(tmp_path).returncode==0
    assert not (tmp_path/"scratch").exists()
