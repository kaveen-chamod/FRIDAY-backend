"""Exercise native DLL loading in a child so a broken install cannot kill pytest."""
import subprocess
import sys
import unittest


@unittest.skipUnless(sys.platform == "win32", "Windows desktop runtime")
class WebEngineRuntime(unittest.TestCase):
    def test_local_page(self):
        probe = """
from PyQt6.QtCore import QTimer,qVersion
from PyQt6.QtWidgets import QApplication
from PyQt6.QtWebEngineWidgets import QWebEngineView
a=QApplication(['check','-platform','offscreen'])
v=QWebEngineView()
def done(ok):
 v.page().toPlainText(lambda t:a.exit(0 if ok and t=='Friday' else 1))
v.loadFinished.connect(done)
v.setHtml('<p>Friday</p>')
QTimer.singleShot(12000,lambda:a.exit(2))
code=a.exec()
print(qVersion(), 'render',code)
raise SystemExit(code)
"""
        subprocess.run([sys.executable, "-B", "-c", probe], check=True, timeout=25)
