import sys
import json
import platform
import ctypes
import tkinter as tk
import math
import time


def _prepare_tk_dpi():
    if platform.system() != 'Windows':
        return
    try:
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            shcore = ctypes.WinDLL('shcore', use_last_error=True)
            shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def show(message, activity_type):
    _prepare_tk_dpi()
    root = tk.Tk()
    root.title("给自己的学习提醒")
    root.overrideredirect(True)
    root.resizable(False, False)
    background = "#f7fbfa"
    root.configure(bg=background)
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.0)

    card = tk.Frame(root, bg=background, highlightbackground="#cfe5df", highlightthickness=1)
    card.pack(fill="both", expand=True)
    is_entertainment = activity_type == "entertainment"
    title = "先暂停一下，回到自己的节奏" if is_entertainment else "你正在认真前进"
    subtitle = (
        "娱乐时间告一段落啦。先回到学习，完成一个小目标，再安心休息。"
        if is_entertainment else "不用着急，继续完成眼前这一步，就已经很好。"
    )

    tk.Frame(card, bg="#138a78", height=5).pack(fill="x")
    tk.Label(card, text="给自己的学习提醒", bg=background, fg="#47736c",
             font=("Microsoft YaHei UI", 10, "bold"), anchor="w").pack(
                 fill="x", padx=30, pady=(22, 8))
    tk.Label(card, text=title, bg=background, fg="#173d39",
             font=("Microsoft YaHei UI", 20, "bold"), anchor="w",
             wraplength=470, justify="left").pack(fill="x", padx=30)
    tk.Label(card, text=subtitle, bg=background, fg="#48635f",
             font=("Microsoft YaHei UI", 12), anchor="w",
             wraplength=470, justify="left").pack(fill="x", padx=30, pady=(9, 16))

    prompt_bg = "#eaf5f1" if is_entertainment else "#eef4fb"
    prompt_fg = "#24584f" if is_entertainment else "#355675"
    tk.Label(card, text="从一个小步骤开始：打开要完成的内容，专注 10 分钟。",
             bg=prompt_bg, fg=prompt_fg, font=("Microsoft YaHei UI", 11, "bold"),
             anchor="w", wraplength=440, justify="left", padx=14, pady=12).pack(
                 fill="x", padx=30)
    status_note = (
        "这次提醒来自连续的娱乐活动记录。"
        if is_entertainment else "保持这个节奏，给自己的努力一点肯定。"
    )
    tk.Label(card, text=status_note, bg=background, fg="#647a76",
             font=("Microsoft YaHei UI", 9), anchor="w",
             wraplength=470, justify="left").pack(fill="x", padx=30, pady=(12, 0))

    footer = tk.Frame(card, bg=background)
    footer.pack(fill="x", padx=30, pady=(16, 20))
    countdown = tk.Label(footer, bg=background, fg="#647a76",
                         font=("Microsoft YaHei UI", 9))
    countdown.pack(side="left")

    closing = [False]

    def finish():
        if closing[0]:
            return
        closing[0] = True

        def out(frame=0):
            alpha = max(0.0, 1 - frame / 22)
            try:
                root.attributes("-alpha", alpha)
                root.geometry(f"{width}x{height}+{x}+{base_y - int(frame * 2)}")
                if frame < 22:
                    root.after(60, lambda: out(frame + 1))
                else:
                    root.destroy()
            except tk.TclError:
                pass
        out()

    button = tk.Button(footer, text="好，我现在开始", bg="#087f70", fg="white",
                       activebackground="#06695e", activeforeground="white",
                       relief="flat", bd=0, cursor="hand2",
                       font=("Microsoft YaHei UI", 11, "bold"),
                       padx=20, pady=11, command=finish)
    button.pack(side="right")

    root.update_idletasks()
    width = max(540, root.winfo_reqwidth())
    height = root.winfo_reqheight()
    x = root.winfo_pointerx() - width // 2
    y = root.winfo_pointery() - height // 2
    screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
    x = min(max(16, x), max(16, screen_w - width - 16))
    base_y = min(max(16, y), max(16, screen_h - height - 56))
    started = time.monotonic()

    def animate(frame=0):
        if closing[0]:
            return
        elapsed = time.monotonic() - started
        if frame < 14:
            progress = frame / 13
            root.attributes("-alpha", min(1.0, progress * 1.25))
            root.geometry(f"{width}x{height}+{x}+{base_y + int((1-progress)**2 * 24)}")
        else:
            root.geometry(f"{width}x{height}+{x}+{base_y + int(math.sin(elapsed * 3) * 2)}")
        left = max(0, int(25 - elapsed))
        countdown.config(text=f"{left} 秒后自动收起")
        if elapsed >= 25:
            finish()
            return
        root.after(50, lambda: animate(frame + 1))

    root.bind("<Return>", lambda _e: finish())
    root.bind("<Escape>", lambda _e: finish())
    root.geometry(f"{width}x{height}+{x}+{base_y + 24}")
    root.lift()
    root.after(0, animate)
    root.mainloop()


if __name__ == "__main__":
    try:
        data = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {
            "message": "休息一下", "activity_type": "entertainment"
        }
        show(data.get("message", ""), data.get("activity_type", "entertainment"))
    except Exception as e:
        print(f"popup error: {e}", file=sys.stderr)
        sys.exit(1)
