"""Entrada dos servidores de teste: roda o server.py por aqui para que a linha de comando NÃO
contenha "<raiz>\\server.py". Assim o tools/parar.ps1 (que para o PControl do usuário) nunca
confunde um servidor de teste com o de verdade, e vice-versa."""

import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.argv[0] = str(ROOT / "server.py")
sys.path.insert(0, str(ROOT))
runpy.run_path(str(ROOT / "server.py"), run_name="__main__")
