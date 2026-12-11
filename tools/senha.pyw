"""Janela para definir ou trocar a senha do PControl (para quando o terminal não aceita digitar senha).

Para o servidor, salva a senha nova e liga o servidor de novo em segundo plano.
"""
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pcontrol.config import Config, ConfigError  # noqa: E402

NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW


def stop_server():
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "tools" / "parar.ps1")],
        creationflags=NO_WINDOW, capture_output=True, timeout=30,
    )


def start_server():
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    subprocess.Popen([str(pythonw), str(ROOT / "server.py")], cwd=ROOT, creationflags=NO_WINDOW,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    root = tk.Tk()
    root.title("PControl - senha")
    root.resizable(False, False)
    frame = tk.Frame(root, padx=16, pady=14)
    frame.pack()

    tk.Label(frame, text="Senha que o celular vai pedir (mínimo 6 caracteres):").grid(row=0, column=0, columnspan=2, sticky="w")
    tk.Label(frame, text="Senha:").grid(row=1, column=0, sticky="e", pady=(8, 2))
    first = tk.Entry(frame, show="•", width=28)
    first.grid(row=1, column=1, pady=(8, 2))
    tk.Label(frame, text="Repita:").grid(row=2, column=0, sticky="e", pady=2)
    second = tk.Entry(frame, show="•", width=28)
    second.grid(row=2, column=1, pady=2)

    show = tk.BooleanVar(value=False)

    def toggle():
        ch = "" if show.get() else "•"
        first.config(show=ch)
        second.config(show=ch)

    tk.Checkbutton(frame, text="Mostrar a senha", variable=show, command=toggle).grid(row=3, column=1, sticky="w")

    def save(_event=None):
        a, b = first.get(), second.get()
        if len(a) < 6:
            messagebox.showwarning("PControl", "Muito curta: use pelo menos 6 caracteres.", parent=root)
            return
        if a != b:
            messagebox.showwarning("PControl", "As duas senhas não são iguais.", parent=root)
            return
        try:
            stop_server()  # senão o servidor em execução continua com a senha antiga
            Config(ROOT / "config.json").set_password(a)
        except (ConfigError, OSError, subprocess.SubprocessError) as exc:
            messagebox.showerror("PControl", f"Não deu para salvar: {exc}", parent=root)
            return
        start_server()
        messagebox.showinfo("PControl", "Senha salva e PControl ligado.\nNo celular, entre com a senha nova.", parent=root)
        root.destroy()

    buttons = tk.Frame(frame)
    buttons.grid(row=4, column=0, columnspan=2, pady=(12, 0), sticky="e")
    tk.Button(buttons, text="Cancelar", width=10, command=root.destroy).pack(side="right", padx=(6, 0))
    tk.Button(buttons, text="Salvar", width=10, command=save, default="active").pack(side="right")
    root.bind("<Return>", save)
    root.bind("<Escape>", lambda _e: root.destroy())

    root.attributes("-topmost", True)
    root.after(300, lambda: root.attributes("-topmost", False))
    first.focus_force()
    root.mainloop()


if __name__ == "__main__":
    main()
