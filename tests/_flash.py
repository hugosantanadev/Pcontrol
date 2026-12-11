"""Janela pequena que troca de cor ~20 vezes por segundo (teste de atraso do vídeo).

Uso: python _flash.py x y segundos [intervalo_ms]
Cores parecidas (baixo contraste) para não incomodar quem estiver olhando a tela.
"""
import sys
import time
import tkinter as tk

x, y, secs = int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3])
step = int(sys.argv[4]) if len(sys.argv) > 4 else 50
root = tk.Tk()
root.overrideredirect(True)
root.attributes("-topmost", True)
root.geometry(f"160x160+{x}+{y}")
colors = ("#26303a", "#303c48")
end = time.monotonic() + secs
state = [0]


def tick():
    if time.monotonic() >= end:
        root.destroy()
        return
    state[0] ^= 1
    root.configure(bg=colors[state[0]])
    root.after(step, tick)


root.configure(bg=colors[0])
root.after(300, tick)
root.mainloop()
