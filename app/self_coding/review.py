"""Static planning and isolated candidate verification. Never import a proposal."""
import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


def protected(path):
    parts = path.replace("\\", "/").casefold().split("/")
    return (any(part in {"forex_trading_agent", "self_coding", "staging", "backups",
                         "access_control.py", "handlers.py", "master_auth.json"}
                or part.startswith(("forex", ".env", ".git", "mt5"))
                or ":" in part or part.endswith((" ", ".")) for part in parts)
            or "trading" in parts[-1])


def inspect_source(path, source):
    if not path.lower().endswith(".py"):
        return [], []
    try:
        tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError, RecursionError) as exc:
        return [], [f"syntax at line {getattr(exc, 'lineno', '?')}"]
    symbols, issues = [], []
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(node.name)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(isinstance(d, (ast.List, ast.Dict, ast.Set))
                   for d in node.args.defaults + node.args.kw_defaults):
                issues.append(f"mutable default at line {node.lineno}")
        if isinstance(node, ast.ExceptHandler) and isinstance(node.body[0], ast.Pass):
            issues.append(f"ignored exception at line {node.lineno}")
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)):
            if isinstance(node.right, ast.Constant) and node.right.value == 0:
                issues.append(f"possible division by zero at line {node.lineno}")
    return symbols[:15], issues[:12]


def plan(context):
    lines = []
    for path, source in context.relevant_files.items():
        if protected(path):
            continue
        symbols, issues = inspect_source(path, source)
        if symbols or issues:
            lines.append(f"{path} · definitions {', '.join(symbols)} · review {', '.join(issues) or 'no rule matches'}")
    return "\n".join(lines[:12])[:2400]


def environment(folder):
    env = {k:v for k,v in os.environ.items() if k.lower() in
           {"systemroot","windir","path","comspec","pathext","localappdata"}}
    env.update(HOME=folder, USERPROFILE=folder, TEMP=folder, TMP=folder,
               FOREX_MONITOR_ENABLED="false", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    return env


def preview(files):
    """Compile isolated copies, including checks ast.parse alone cannot perform."""
    with tempfile.TemporaryDirectory(prefix="friday-preview-") as folder:
        paths = []
        for i, item in enumerate(files):
            content = item["proposed_content"]
            path = item["path"]
            if path.lower().endswith(".json"):
                json.loads(content)
            if path.lower().endswith(".py"):
                target = Path(folder) / f"candidate{i}.py"
                target.write_bytes(content.encode("utf-8"))
                paths.append(target.name)
        if paths:
            result = subprocess.run([sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c",
                "import sys,pathlib\nfor p in sys.argv[1:]: compile(pathlib.Path(p).read_text(encoding='utf8'),p,'exec')",
                *paths], cwd=folder, env=environment(folder), timeout=20,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode:
                raise ValueError("Candidate compilation failed")
        return len(paths)


def regression(root):
    """Only run trusted project tests after owner approval in a disposable source copy."""
    with tempfile.TemporaryDirectory(prefix="friday-verify-") as folder:
        dest = Path(folder)
        for name in ("app", "core", "memory", "config", "actions", "tests", "plugins",
                     "friday_workspace_agent", "termux_agent", "tools"):
            for parent, dirs, files in os.walk(root / name):
                dirs[:] = [d for d in dirs if not d.startswith((".", "__")) and d not in
                           {"data","sessions","node_modules","replay-private"} and
                           not (Path(parent)/d).is_symlink() and not os.path.isjunction(Path(parent)/d)]
                for file in files:
                    source = Path(parent)/file
                    if source.is_symlink() or not (file.endswith((".py",".sql")) or file=="prompt.txt"):
                        continue
                    target = dest/source.relative_to(root)
                    target.parent.mkdir(exist_ok=True, parents=True)
                    shutil.copyfile(source, target)
        env = environment(folder)
        env.update(FRIDAY_API_TOKEN="test-"+"X"*48, FRIDAY_GEMINI_API_KEY="offline-test-placeholder")
        runner = """import sys,unittest
def offline(event,args):
    if event=='socket.connect' and args[1][0] not in ('127.0.0.1','::1'):
        raise OSError('offline verification')
sys.addaudithook(offline)
suite=unittest.defaultTestLoader.discover('tests',pattern='test_self_coding_*.py')
result=unittest.TextTestRunner().run(suite)
sys.exit(0 if result.wasSuccessful() and result.testsRun>len(result.skipped) else 1)
"""
        return subprocess.run([sys.executable, "-B", "-c", runner], cwd=dest, env=env,
                              capture_output=True, text=True, encoding="utf8", errors="replace", timeout=90)


def passed(result):
    return (isinstance(result, dict) and type(result.get("exit_code")) is int
            and result["exit_code"] == 0 and result.get("success", True) is True
            and not re.search(r"\bRan 0 tests?\b", result.get("stderr", "") or ""))
