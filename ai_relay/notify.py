import os
import sys
import tkinter as tk
from tkinter import messagebox


def popup(title: str, message: str) -> None:
    """
    Shows a blocking desktop popup using only stdlib tkinter.
    In test mode, it prints instead of opening a popup.
    """
    if os.environ.get("AI_RELAY_TEST_MODE") == "1":
        print(f"[POPUP MOCK] {title}: {message}")
        return

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    messagebox.showwarning(title, message)
    root.destroy()


def main() -> None:
    title = sys.argv[1] if len(sys.argv) > 1 else "AI Relay Stopped"
    message = sys.argv[2] if len(sys.argv) > 2 else "Riskli değişiklik algılandı. İşlem durduruldu."
    popup(title, message)


if __name__ == "__main__":
    main()