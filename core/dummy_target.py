"""Small Tkinter target window for opt-in desktop focus diagnostics."""

import tkinter as tk


def main() -> None:
    root = tk.Tk()
    root.title("JARVIS Target Window")
    root.geometry("500x500")

    text = tk.Text(root)
    text.pack(fill=tk.BOTH, expand=True)
    root.after_idle(text.focus_set)
    root.mainloop()


if __name__ == "__main__":
    main()
