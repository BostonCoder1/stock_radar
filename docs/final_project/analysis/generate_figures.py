"""Rebuild the supplied vector figure sources; requires a TeX installation."""
from pathlib import Path
import subprocess
figures=Path(__file__).resolve().parents[1]/'figures'
for name in ('architecture','coordination','coverage'):
    subprocess.run(['pdflatex','-interaction=nonstopmode','-halt-on-error',name+'.tex'],cwd=figures,check=True)
