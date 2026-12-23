"""Short bounded retries for Windows readers temporarily denying replacement."""
import time


def replace_snapshot(tmp,path):
    for delay in (.01,.02,.04,.08):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            time.sleep(delay)
    tmp.replace(path)  # Fail visibly if this is a persistent permission problem.
