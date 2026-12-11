# -*- coding: utf-8 -*-
"""修改 PN532 RFID 讀寫工具的工程模式密碼（圖形介面）。

初始密碼為 00000000。新密碼會以雜湊形式存在程式旁的 pn532_password.json，
pn532_gui.py 進入工程模式時會讀取同一個檔案。
"""

import tkinter as tk
from tkinter import ttk, messagebox

import pn532_auth


class PasswordApp:
    def __init__(self, root):
        self.root = root
        root.title("修改工程模式密碼")
        root.resizable(False, False)

        f = ttk.Frame(root, padding=16)
        f.pack(fill="both", expand=True)

        self.old_var = tk.StringVar()
        self.new_var = tk.StringVar()
        self.confirm_var = tk.StringVar()
        rows = [("目前密碼", self.old_var), ("新密碼", self.new_var), ("確認新密碼", self.confirm_var)]
        entries = []
        for r, (label, var) in enumerate(rows):
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=4)
            e = ttk.Entry(f, textvariable=var, show="*", width=24, font=("Consolas", 12))
            e.grid(row=r, column=1, sticky="we", pady=4, padx=(8, 0))
            entries.append(e)
        for i, e in enumerate(entries):
            nxt = entries[i + 1] if i + 1 < len(entries) else None
            e.bind("<Return>", (lambda _e, n=nxt: n.focus_set()) if nxt else (lambda _e: self.change()))

        self.show_var = tk.BooleanVar()
        ttk.Checkbutton(f, text="顯示密碼", variable=self.show_var,
                        command=lambda: [e.configure(show="" if self.show_var.get() else "*") for e in entries]
                        ).grid(row=3, column=1, sticky="w")

        ttk.Label(f, text="新密碼至少 %d 個字元" % pn532_auth.MIN_LENGTH, foreground="gray"
                  ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))

        ttk.Button(f, text="修改密碼", command=self.change).grid(row=5, column=0, columnspan=2, sticky="we", pady=(12, 0))
        f.columnconfigure(1, weight=1)
        entries[0].focus_set()

    def change(self):
        old, new, confirm = self.old_var.get(), self.new_var.get(), self.confirm_var.get()
        try:
            if not pn532_auth.verify_password(old):
                messagebox.showerror("密碼錯誤", "目前密碼不正確。", parent=self.root)
                return
            if new != confirm:
                messagebox.showerror("密碼不一致", "兩次輸入的新密碼不相同。", parent=self.root)
                return
            if new == old:
                messagebox.showerror("密碼未變更", "新密碼不能與目前密碼相同。", parent=self.root)
                return
            pn532_auth.set_password(new)
        except ValueError as e:
            messagebox.showerror("無法修改", str(e), parent=self.root)
            return
        except (RuntimeError, OSError) as e:
            messagebox.showerror("無法修改", "讀寫密碼設定檔失敗：%s" % e, parent=self.root)
            return
        messagebox.showinfo("修改成功", "工程模式密碼已更新。", parent=self.root)
        for v in (self.old_var, self.new_var, self.confirm_var):
            v.set("")


def main():
    try:  # 讓高解析度 / 縮放螢幕上的文字清晰
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    PasswordApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
