"""Small startup checks without service or network initialization."""
import ast
import logging


def loadable_tool(record):
    """Preflight only. Normal security scans and registry validation still apply."""
    if record.get("status") != "deployed" or not record.get("name"):
        return False
    source = record.get("source")
    if not isinstance(source,str) or not source.strip():
        return False
    try:
        nodes = ast.parse(source).body
    except (SyntaxError, ValueError, RecursionError):
        return False
    groups = [nodes] + [cls.body for cls in nodes if isinstance(cls,ast.ClassDef)]
    for group in groups:
        for node in group:
            if isinstance(node,ast.Assign):
                targets = node.targets
            elif isinstance(node,ast.AnnAssign) and node.value is not None:
                targets = [node.target]
            else:
                continue
            if any(isinstance(target,ast.Name) and target.id=="TOOL" for target in targets):
                return True
    return False


class TelethonDiagnostic(logging.Filter):
    def filter(self,record):
        # Preserve the diagnostic, its severity and any unexpected TLS errors.
        if (record.name=="telethon.crypto.libssl" and record.levelno==logging.INFO
                and record.getMessage()=="Failed to load SSL library: <class 'OSError'> (no library called \"ssl\" found)"):
            record.msg = ("Optional Telethon native accelerator unavailable (ssl library not found). "
                          "Telethon can use cryptg or its Python fallback.")
            record.args = ()
        return True


def configure_diagnostics():
    log = logging.getLogger("telethon.crypto.libssl")
    if not any(isinstance(f,TelethonDiagnostic) for f in log.filters):
        log.addFilter(TelethonDiagnostic())
