# -*- coding: utf-8 -*-
"""PN532 RFID 讀寫工具（圖形介面版）。底層通訊沿用 pn532_rfid.py。

產線模式（預設）：COM 埠選擇、連線、卡片資訊、對固定位置（扇區 1 區塊 4）讀取 / 寫入 / 清除明文。
工程模式（需密碼）：另外開放金鑰設定、任意區塊與 HEX 格式、寫入 UID、傾印整張卡、操作紀錄。
"""

import logging
import logging.handlers
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog

import serial
import serial.tools.list_ports

from pn532_rfid import PN532, PN532Error, hexs, uid_to_decimal, card_type
import pn532_auth

DEFAULT_KEY_HEX = "FFFFFFFFFFFF"
DEFAULT_KEY_TYPE = "A"
PRODUCTION_BLOCK = 4      # 扇區 1 區塊 4
MAX_TEXT_LEN = 16


def _make_debug_logger():
    """除錯紀錄寫在程式旁的 pn532_debug.log（最多約 2 MB，自動輪替）。"""
    base = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
    logger = logging.getLogger("pn532")
    logger.setLevel(logging.DEBUG)
    try:
        h = logging.handlers.RotatingFileHandler(os.path.join(base, "pn532_debug.log"),
                                                 maxBytes=1_000_000, backupCount=1, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(threadName)s %(message)s"))
        logger.addHandler(h)
    except OSError:
        pass
    return logger


DEBUG_LOG = _make_debug_logger()


def is_trailer(block):
    return block % 4 == 3 if block < 128 else block % 16 == 15


def sector_of(block):
    return block // 4 if block < 128 else 32 + (block - 128) // 16


def sector_bounds(s):
    """回傳扇區 s 的 (第一個區塊, 區塊數)。"""
    return (s * 4, 4) if s < 32 else (128 + (s - 32) * 16, 16)


def to_text(data):
    return "".join(chr(c) if 32 <= c < 127 else "." for c in data)


def to_plain(data):
    """區塊資料轉明文（去掉結尾補的 00）。"""
    return data.rstrip(b"\x00").decode("utf-8", errors="replace")


# ---- 產線模式卡號格式：與舊版「萬用 RFID開卡器」(卡號.exe) 相同 ----
# 卡號以 ASCII 倒序、靠右放在 16 bytes 內，前面補字元 '0'(0x30)。
# 例：12345678 -> "0000000087654321" (30*8 38 37 36 35 34 33 32 31)

def exe_encode(card_no):
    """卡號 -> 16 bytes 區塊資料（卡號.exe 格式）。"""
    if not card_no.isascii():
        raise ValueError("卡號只能使用英數字與半形符號（不支援中文或全形字）")
    if len(card_no) > 16:
        raise ValueError("卡號最多 16 碼（目前 %d 碼）" % len(card_no))
    return card_no[::-1].encode("ascii").rjust(16, b"0")


def exe_decode(data):
    """16 bytes 區塊資料 -> 卡號（卡號.exe 格式）。空白卡（全 00）回傳空字串。
    注意：此格式無法區分卡號結尾的 0 與補位的 0，結尾的 0 會被去掉。"""
    if data == bytes(16):
        return ""
    return data[::-1].rstrip(b"0").decode("ascii", errors="replace")


class App:
    def __init__(self, root):
        self.root = root
        self.pn = None
        self.lock = threading.Lock()
        self.q = queue.Queue()
        self.polling = False
        self.busy = False  # 有操作進行中時忽略新的按鍵，避免排隊造成像當機
        self.engineer = False
        self.dump_rows = []
        root.title("PN532 RFID 讀寫工具")
        self._build()
        self.refresh_ports()
        self._apply_mode()
        root.after(50, self._pump)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ================= 介面 =================

    def _build(self):
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure("Big.TLabel", font=("Consolas", 14, "bold"))
        style.configure("Mode.TLabel", font=("Microsoft JhengHei UI", 14, "bold"))
        style.configure("Big.TButton", font=("Microsoft JhengHei UI", 13, "bold"), padding=8)

        # 上方：模式列
        bar = ttk.Frame(self.root, padding=(8, 8, 8, 0))
        bar.pack(fill="x")
        self.mode_var = tk.StringVar()
        self.mode_label = ttk.Label(bar, textvariable=self.mode_var, style="Mode.TLabel")
        self.mode_label.pack(side="left")
        self.mode_btn = ttk.Button(bar, command=self.toggle_mode)
        self.mode_btn.pack(side="right")

        body = ttk.Frame(self.root)
        body.pack(fill="both", expand=True)
        self.left = ttk.Frame(body, padding=8)
        self.left.pack(side="left", fill="y")
        self.right = ttk.Frame(body, padding=(0, 8, 8, 8))  # 工程模式才顯示

        self._build_connection(self.left)
        self._build_card_info(self.left)
        self.data_frame = self._build_data(self.left)
        # 以下為工程模式專用區塊
        self.eng_frames = [self._build_key(self.left), self._build_uid(self.left),
                           self._build_clone(self.left)]
        self._build_dump(self.right)

    def _build_connection(self, parent):
        f = ttk.LabelFrame(parent, text="連線", padding=8)
        f.pack(fill="x", pady=(0, 8))
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(f, textvariable=self.port_var, width=40, state="readonly")
        self.port_box.grid(row=0, column=0, columnspan=2, sticky="we")
        ttk.Button(f, text="重新整理", command=self.refresh_ports).grid(row=1, column=0, sticky="we", pady=4)
        self.conn_btn = ttk.Button(f, text="連線", command=self.toggle_connect)
        self.conn_btn.grid(row=1, column=1, sticky="we", pady=4)
        f.columnconfigure(0, weight=1)
        f.columnconfigure(1, weight=1)
        self.status_var = tk.StringVar(value="未連線")
        self.status_label = tk.Label(f, textvariable=self.status_var, fg="gray", anchor="w")
        self.status_label.grid(row=2, column=0, columnspan=2, sticky="we")

    def _build_card_info(self, parent):
        f = ttk.LabelFrame(parent, text="卡片資訊", padding=8)
        f.pack(fill="x", pady=(0, 8))
        self.uid_var = tk.StringVar(value="-")
        self.dec_var = tk.StringVar(value="-")
        self.type_var = tk.StringVar(value="-")
        rows = [("UID", self.uid_var, "Big.TLabel"), ("卡號(10碼)", self.dec_var, "Big.TLabel"),
                ("類型", self.type_var, "TLabel")]
        for r, (name, var, st) in enumerate(rows):
            ttk.Label(f, text=name).grid(row=r, column=0, sticky="w")
            ttk.Label(f, textvariable=var, style=st).grid(row=r, column=1, sticky="w", padx=6)
        bf = ttk.Frame(f)
        bf.grid(row=3, column=0, columnspan=2, sticky="we", pady=(6, 0))
        ttk.Button(bf, text="讀取卡號", command=self.read_uid).pack(side="left", fill="x", expand=True)
        self.poll_var = tk.BooleanVar()
        ttk.Checkbutton(bf, text="連續讀卡", variable=self.poll_var, command=self.toggle_poll).pack(side="left", padx=6)

    def _build_data(self, parent):
        f = ttk.LabelFrame(parent, text="資料讀寫", padding=8)
        f.pack(fill="x", pady=(0, 8))

        # 寫入位置：產線模式固定顯示文字，工程模式可調整
        self.block_var = tk.IntVar(value=PRODUCTION_BLOCK)
        self.fmt_var = tk.StringVar(value="text")
        self.pos_holder = ttk.Frame(f)
        self.pos_holder.pack(fill="x")
        self.pos_label = ttk.Label(self.pos_holder, text="寫入位置：扇區 1 區塊 4", font=("Microsoft JhengHei UI", 11))
        self.pos_eng = ttk.Frame(self.pos_holder)
        ttk.Label(self.pos_eng, text="區塊").pack(side="left")
        ttk.Spinbox(self.pos_eng, from_=1, to=255, textvariable=self.block_var, width=6).pack(side="left", padx=4)
        ttk.Radiobutton(self.pos_eng, text="文字", value="text", variable=self.fmt_var,
                        command=self._on_data_change).pack(side="left", padx=4)
        ttk.Radiobutton(self.pos_eng, text="HEX", value="hex", variable=self.fmt_var,
                        command=self._on_data_change).pack(side="left")

        self.data_title = ttk.Label(f)
        self.data_title.pack(anchor="w", pady=(6, 0))
        self.data_var = tk.StringVar()
        self.data_var.trace_add("write", lambda *_: self._on_data_change())
        self.data_entry = ttk.Entry(f, textvariable=self.data_var, font=("Consolas", 18))
        self.data_entry.pack(fill="x", pady=2)
        self.data_entry.bind("<Return>", lambda _e: self.write_block())
        self.count_var = tk.StringVar(value="0 / 16")
        ttk.Label(f, textvariable=self.count_var, foreground="gray").pack(anchor="e")

        bf = ttk.Frame(f)
        bf.pack(fill="x", pady=(4, 0))
        ttk.Button(bf, text="讀取", style="Big.TButton", command=self.read_block).pack(side="left", fill="x", expand=True)
        ttk.Button(bf, text="寫入", style="Big.TButton", command=self.write_block).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(bf, text="清除", style="Big.TButton", command=self.clear_block).pack(side="left", fill="x", expand=True)

        # 結果顯示（大字）
        self.result_var = tk.StringVar(value="")
        self.result_label = tk.Label(f, textvariable=self.result_var, font=("Microsoft JhengHei UI", 15, "bold"),
                                     wraplength=440, justify="left", anchor="w", pady=8)
        self.result_label.pack(fill="x", pady=(8, 0))
        return f

    def _build_key(self, parent):
        f = ttk.LabelFrame(parent, text="金鑰（工程模式）", padding=8)
        self.key_var = tk.StringVar(value=DEFAULT_KEY_HEX)
        ttk.Entry(f, textvariable=self.key_var, width=18, font=("Consolas", 10)).grid(row=0, column=0)
        self.kt_var = tk.StringVar(value=DEFAULT_KEY_TYPE)
        ttk.Radiobutton(f, text="Key A", value="A", variable=self.kt_var).grid(row=0, column=1, padx=4)
        ttk.Radiobutton(f, text="Key B", value="B", variable=self.kt_var).grid(row=0, column=2)
        return f

    def _build_uid(self, parent):
        f = ttk.LabelFrame(parent, text="寫入 UID（限 CUID 可改號卡）", padding=8)
        self.newuid_var = tk.StringVar()
        ttk.Entry(f, textvariable=self.newuid_var, width=18, font=("Consolas", 10)).pack(side="left")
        ttk.Button(f, text="寫入 UID", command=self.write_uid).pack(side="left", padx=6)
        return f

    def _build_clone(self, parent):
        f = ttk.LabelFrame(parent, text="複製卡片（含 UID）", padding=8)
        ttk.Label(f, text="完整複製整張卡（UID＋資料）。目標卡須為 CUID/magic 可改號卡。",
                  foreground="#555", wraplength=420, justify="left").pack(anchor="w")
        ttk.Button(f, text="複製卡片…", style="Big.TButton", command=self.clone_card).pack(fill="x", pady=(6, 0))
        return f

    def _build_dump(self, parent):
        top = ttk.Frame(parent)
        top.pack(fill="x")
        ttk.Button(top, text="傾印整張卡", command=self.dump).pack(side="left")
        self.only_data_var = tk.BooleanVar()
        ttk.Checkbutton(top, text="只顯示有資料的區塊", variable=self.only_data_var,
                        command=self._render_dump).pack(side="left", padx=8)
        ttk.Label(top, text="點兩下表格列可帶入區塊編號", foreground="gray").pack(side="right")

        cols = ("sector", "block", "kind", "hex", "text")
        tf = ttk.Frame(parent)
        tf.pack(fill="both", expand=True, pady=6)
        self.tree = ttk.Treeview(tf, columns=cols, show="headings", height=22)
        for c, t, w in zip(cols, ("扇區", "區塊", "類型", "HEX", "文字"), (50, 50, 60, 420, 150)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="center" if c != "hex" else "w", stretch=(c == "hex"))
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.tree.tag_configure("data", background="#fff3b0")
        self.tree.tag_configure("trailer", foreground="#888")
        self.tree.tag_configure("locked", foreground="#c00")
        self.tree.bind("<Double-1>", self._pick_row)

        lf = ttk.LabelFrame(parent, text="紀錄", padding=4)
        lf.pack(fill="x")
        self.log_box = tk.Text(lf, height=8, font=("Consolas", 9), state="disabled")
        self.log_box.pack(fill="x")

    # ================= 模式切換 =================

    def _apply_mode(self):
        if self.engineer:
            self.mode_var.set("工程模式")
            self.mode_label.configure(foreground="#c05000")
            self.mode_btn.configure(text="回到產線模式")
            self.pos_label.pack_forget()
            self.pos_eng.pack(anchor="w")
            self.data_title.configure(text="資料（明文 UTF-8 / HEX，最多 16 bytes）")
            for fr in self.eng_frames:
                fr.pack(fill="x", pady=(0, 8))
            self.right.pack(side="left", fill="both", expand=True)
            self.root.geometry("")  # 依內容自動調整視窗大小
        else:
            self.mode_var.set("產線模式")
            self.mode_label.configure(foreground="#00703c")
            self.mode_btn.configure(text="工程模式")
            # 回到產線模式時，參數一律還原成產線預設值
            self.key_var.set(DEFAULT_KEY_HEX)
            self.kt_var.set(DEFAULT_KEY_TYPE)
            self.block_var.set(PRODUCTION_BLOCK)
            self.fmt_var.set("text")
            self.newuid_var.set("")
            self.pos_eng.pack_forget()
            self.pos_label.pack(anchor="w")
            self.data_title.configure(text="卡號（0~16 碼英數字，與卡號.exe 格式相同）")
            for fr in self.eng_frames:
                fr.pack_forget()
            self.right.pack_forget()
            self.root.geometry("")
        self._on_data_change()
        self.data_entry.focus_set()

    def toggle_mode(self):
        if self.engineer:
            self.engineer = False
            self._apply_mode()
            self.log("切換到產線模式")
            return
        while True:
            pw = simpledialog.askstring("工程模式", "請輸入工程模式密碼：", show="*", parent=self.root)
            if pw is None:  # 取消
                return
            try:
                ok = pn532_auth.verify_password(pw)
            except RuntimeError as e:
                messagebox.showerror("密碼設定檔錯誤", str(e), parent=self.root)
                return
            if ok:
                break
            messagebox.showerror("密碼錯誤", "密碼不正確，請重新輸入。", parent=self.root)
        self.engineer = True
        self._apply_mode()
        self.log("進入工程模式")

    # ================= 執行緒工具 =================

    def _pump(self):
        try:
            while True:
                self.q.get_nowait()()
        except queue.Empty:
            pass
        self.root.after(50, self._pump)

    def ui(self, fn):
        self.q.put(fn)

    def ask_ui(self, title, msg):
        """在 UI 執行緒跳出 Yes/No 對話框，供背景工作等待使用者確認。"""
        box = queue.Queue()
        self.ui(lambda: box.put(messagebox.askyesno(title, msg, parent=self.root)))
        return box.get()

    def log(self, msg):
        DEBUG_LOG.info("UI %s", msg)

        def do():
            self.log_box.configure(state="normal")
            self.log_box.insert("end", "[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        self.ui(do)

    def result(self, msg, ok=None):
        """大字顯示操作結果：ok=True 綠色、False 紅色、None 藍色（進行中）。"""
        color = {True: "#00703c", False: "#c00000", None: "#1f4e9c"}[ok]

        def do():
            self.result_var.set(msg)
            self.result_label.configure(fg=color)
        self.ui(do)
        self.log(msg)

    def bg(self, fn, *args):
        if not self.pn:
            messagebox.showwarning("尚未連線", "請先選擇 COM 埠並連線。")
            return
        if self.busy:
            return  # 上一個操作還沒完成，忽略這次按鍵
        self.busy = True

        def run():
            try:
                with self.lock:
                    fn(*args)
            except (PN532Error, ValueError, serial.SerialException) as e:
                self.result("失敗：%s" % e, False)
            except Exception as e:  # 例如操作中途中斷連線
                DEBUG_LOG.exception("unexpected error")
                if self.pn:
                    self.result("失敗：%s" % e, False)
            finally:
                self.busy = False
        threading.Thread(target=run, daemon=True).start()

    def get_key(self):
        if not self.engineer:
            return bytes.fromhex(DEFAULT_KEY_HEX), DEFAULT_KEY_TYPE
        key = bytes.fromhex(self.key_var.get().replace(" ", ""))
        if len(key) != 6:
            raise ValueError("金鑰必須是 12 個 16 進位字元")
        return key, self.kt_var.get()

    def need_card(self):
        self.result("請把卡片放到讀卡機上...")
        card = self.pn.wait_card(8)
        if not card:
            raise PN532Error("沒有偵測到卡片")
        self.show_card(card)
        return card

    def show_card(self, card):
        uid, atqa, sak = card

        def do():
            self.uid_var.set(hexs(uid))
            self.dec_var.set(uid_to_decimal(uid))
            self.type_var.set(card_type(sak))
        self.ui(do)

    # ================= 連線 =================

    def refresh_ports(self):
        ports = list(serial.tools.list_ports.comports())
        self.port_box["values"] = ["%s  %s" % (p.device, p.description) for p in ports]
        if ports and not self.port_var.get():
            self.port_box.current(0)

    def _set_status(self, text, color):
        def do():
            self.status_var.set(text)
            self.status_label.configure(fg=color)
        self.ui(do)

    def toggle_connect(self):
        if self.pn:
            self.polling = False
            self.poll_var.set(False)
            pn, self.pn = self.pn, None
            self.conn_btn.configure(text="連線")
            self._set_status("未連線", "gray")

            def close():  # 在背景關閉，避免等待中的操作把視窗卡住
                with self.lock:
                    pn.close()
                self.log("已中斷連線")
            threading.Thread(target=close, daemon=True).start()
            return
        if not self.port_var.get():
            messagebox.showwarning("沒有 COM 埠", "找不到 COM 埠，請確認 USB to TTL 已插上。")
            return
        port = self.port_var.get().split()[0]
        self._set_status("連線中...", "#1f4e9c")

        def run():
            try:
                pn = PN532(port, log=DEBUG_LOG.debug)
            except serial.SerialException as e:
                self._set_status("無法開啟 %s" % port, "#c00000")
                self.log("無法開啟 %s：%s" % (port, e))
                return
            try:
                info = pn.begin()
            except PN532Error as e:
                pn.close()
                self._set_status("讀卡機沒有回應", "#c00000")
                self.log("PN532 沒有回應：%s（檢查 TX/RX 交叉接、HSU 模式、供電）" % e)
                return
            self.pn = pn
            self._set_status("已連線 %s，%s" % (port, info), "#00703c")
            self.ui(lambda: self.conn_btn.configure(text="中斷"))
            self.log("已連線 %s，%s" % (port, info))
        threading.Thread(target=run, daemon=True).start()

    # ================= 卡片資訊 =================

    def read_uid(self):
        def job():
            uid, atqa, sak = self.need_card()
            self.result("卡號 %s（UID %s）" % (uid_to_decimal(uid), hexs(uid, "")), True)
        self.bg(job)

    def toggle_poll(self):
        if not self.poll_var.get():
            self.polling = False
            return
        if not self.pn:
            self.poll_var.set(False)
            messagebox.showwarning("尚未連線", "請先連線。")
            return
        self.polling = True

        def loop():
            last = None
            while self.polling and self.pn:
                try:
                    with self.lock:
                        card = self.pn.find_card()
                except (PN532Error, serial.SerialException):
                    card = None
                if card and card[0] != last:
                    self.show_card(card)
                    self.log("刷卡：卡號 %s  UID %s" % (uid_to_decimal(card[0]), hexs(card[0], "")))
                last = card[0] if card else None
                time.sleep(0.3)
        threading.Thread(target=loop, daemon=True).start()
        self.log("連續讀卡開始")

    # ================= 資料讀寫 =================

    def _on_data_change(self):
        s = self.data_var.get()
        if self.fmt_var.get() == "text":
            if len(s) > MAX_TEXT_LEN:  # 超過 16 碼直接截掉，避免輸入錯誤
                s = s[:MAX_TEXT_LEN]
                self.data_var.set(s)
            self.count_var.set("%d / %d" % (len(s), MAX_TEXT_LEN))
        else:
            n = len(s.replace(" ", "")) // 2
            self.count_var.set("%d / 16 bytes" % n)

    def _block(self, for_write=False):
        b = int(self.block_var.get()) if self.engineer else PRODUCTION_BLOCK
        if for_write:
            if b == 0:
                raise ValueError("區塊 0 存放 UID，請用「寫入 UID」")
            if is_trailer(b):
                raise ValueError("區塊 %d 是金鑰/權限區塊（Trailer），寫錯會鎖死扇區，已拒絕" % b)
        return b

    def _decode(self, data):
        """區塊資料轉成要顯示的文字：產線模式用卡號.exe 格式，工程模式顯示原始明文。"""
        return to_plain(data) if self.engineer else exe_decode(data)

    def _payload(self):
        s = self.data_var.get()
        if not self.engineer:
            return exe_encode(s)  # 產線模式：與卡號.exe 相同格式
        if self.fmt_var.get() == "hex":
            raw = bytes.fromhex(s.replace(" ", ""))
        else:
            raw = s.encode("utf-8")
        if len(raw) > 16:
            raise ValueError("資料超過 16 bytes（目前 %d bytes，中文字一個佔 3 bytes）" % len(raw))
        return raw.ljust(16, b"\x00")

    def read_block(self):
        try:
            b = self._block()
            key, kt = self.get_key()
        except ValueError as e:
            messagebox.showerror("輸入錯誤", str(e))
            return

        def job():
            self.need_card()
            self.pn.auth(b, key, kt)
            data = self.pn.read_block(b)
            text = self._decode(data)
            self.result("讀取成功：%s" % (text if text else "（空白）"), True)
            self.log("區塊 %d：%s  |%s|" % (b, hexs(data), to_text(data)))
        self.bg(job)

    def _write(self, b, key, kt, data, label):
        self.need_card()
        self.pn.auth(b, key, kt)
        self.pn.write_block(b, data)
        check = self.pn.read_block(b)
        if check == data:
            text = self._decode(check)
            if label == "清除":
                self.result("清除成功", True)
            else:
                self.result("寫入成功：%s" % (text if text else "（空白）"), True)
        else:
            self.result("%s失敗：讀回資料不一致，請重試" % label, False)
        self.log("%s 區塊 %d（扇區 %d）讀回：%s" % (label, b, sector_of(b), hexs(check)))

    def write_block(self):
        try:
            data = self._payload()
            b = self._block(for_write=True)
            key, kt = self.get_key()
        except ValueError as e:
            messagebox.showerror("無法寫入", str(e))
            return
        self.bg(self._write, b, key, kt, data, "寫入")

    def clear_block(self):
        try:
            b = self._block(for_write=True)
            key, kt = self.get_key()
        except ValueError as e:
            messagebox.showerror("無法清除", str(e))
            return
        if messagebox.askyesno("確認清除", "確定要清除扇區 %d 區塊 %d 的資料嗎？" % (sector_of(b), b)):
            self.bg(self._write, b, key, kt, bytes(16), "清除")

    # ================= 工程模式功能 =================

    def write_uid(self):
        try:
            new_uid = bytes.fromhex(self.newuid_var.get().replace(" ", ""))
            if len(new_uid) != 4:
                raise ValueError
        except ValueError:
            messagebox.showerror("UID 格式錯誤", "UID 必須是 8 個 16 進位字元，例如 1A2B3C4D")
            return
        try:
            key, kt = self.get_key()
        except ValueError as e:
            messagebox.showerror("輸入錯誤", str(e))
            return
        if not messagebox.askyesno("確認寫入 UID",
                                   "只有 CUID 可改號卡才能寫入。\n要把卡片 UID 改成 %s 嗎？" % hexs(new_uid)):
            return

        def job():
            self.need_card()
            self.pn.auth(0, key, kt)
            old = self.pn.read_block(0)
            bcc = new_uid[0] ^ new_uid[1] ^ new_uid[2] ^ new_uid[3]
            self.pn.write_block(0, new_uid + bytes([bcc]) + old[5:])
            time.sleep(1.0)
            card = self.pn.wait_card(5)
            if card and card[0] == new_uid:
                self.show_card(card)
                self.result("UID 修改成功：%s" % hexs(new_uid), True)
            else:
                self.result("UID 沒有改變（這張卡可能不支援改 UID）", False)
        self.bg(job)

    def dump(self):
        try:
            key, kt = self.get_key()
        except ValueError as e:
            messagebox.showerror("輸入錯誤", str(e))
            return

        def job():
            card = self.need_card()
            sectors = 40 if card[2] == 0x18 else 16
            rows = []
            for s in range(sectors):
                first, count = sector_bounds(s)
                try:
                    self.pn.auth(first, key, kt)
                except PN532Error:
                    rows.append((s, "-", "鎖定", "金鑰不對，無法讀取此扇區", "", "locked"))
                    self.pn.find_card()
                    continue
                for b in range(first, first + count):
                    try:
                        data = self.pn.read_block(b)
                    except PN532Error as e:
                        rows.append((s, b, "錯誤", str(e), "", "locked"))
                        continue
                    if b == 0:
                        kind, tag = "UID", ""
                    elif is_trailer(b):
                        kind, tag = "金鑰", "trailer"
                    else:
                        kind = "資料"
                        tag = "data" if data not in (bytes(16), b"\xFF" * 16) else ""
                    rows.append((s, b, kind, hexs(data), to_text(data), tag))
            n = sum(1 for r in rows if r[5] == "data")

            def done():
                self.dump_rows = rows
                self._render_dump()
            self.ui(done)
            self.result("傾印完成，共 %d 個區塊有資料（黃色標示）" % n, True)
        self.bg(job)

    def clone_card(self):
        """複製整張卡（UID＋全部資料）到另一張 CUID/magic 卡。需二次確認。"""
        try:
            key, kt = self.get_key()
        except ValueError as e:
            messagebox.showerror("輸入錯誤", str(e))
            return
        # 第 1 次確認：開始讀取來源卡
        if not messagebox.askyesno(
                "複製卡片 — 步驟 1／2",
                "請先把【來源卡】放在讀卡機上。\n\n"
                "此功能會完整複製整張卡（UID＋資料）。\n"
                "為避免鎖死卡片，金鑰與權限（Trailer）不會被複製。\n\n"
                "按「是」開始讀取來源卡。"):
            return

        def job():
            # ---- 讀取來源卡 ----
            self.result("正在讀取來源卡...", None)
            src = self.need_card()
            suid, _, ssak = src
            sectors = 40 if ssak == 0x18 else 16
            buf = {}  # 區塊編號 -> 16 bytes（只存非 Trailer 區塊，含區塊 0）
            for s in range(sectors):
                first, count = sector_bounds(s)
                try:
                    self.pn.auth(first, key, kt)
                except PN532Error:
                    raise PN532Error("來源卡扇區 %d 驗證失敗（金鑰不符），無法複製" % s)
                for b in range(first, first + count):
                    if is_trailer(b):
                        continue  # 不複製金鑰/權限區塊
                    buf[b] = self.pn.read_block(b)
            self.log("來源卡 %s 讀取完成，共 %d 個資料區塊" % (hexs(suid), len(buf)))

            # ---- 第 2 次確認：寫入目標卡 ----
            self.result("來源卡 %s 已讀取，請換上目標卡" % hexs(suid, ""), None)
            if not self.ask_ui(
                    "複製卡片 — 步驟 2／2（再次確認）",
                    "來源卡 UID：%s\n\n"
                    "請把【目標卡】放在讀卡機上（須為 CUID／magic 可改號卡）。\n\n"
                    "這會「覆蓋目標卡的全部資料，包含 UID」，且無法復原。\n"
                    "確定要寫入嗎？" % hexs(suid)):
                self.result("已取消複製", None)
                return

            # ---- 寫入目標卡 ----
            self.result("正在寫入目標卡...", None)
            dst = self.need_card()
            duid = dst[0]
            if duid == suid:
                self.log("注意：目標卡與來源卡 UID 相同（可能是同一張卡）")
            written = 0
            for s in range(sectors):
                first, count = sector_bounds(s)
                try:
                    self.pn.auth(first, key, kt)
                except PN532Error:
                    raise PN532Error("目標卡扇區 %d 驗證失敗（金鑰不符），已寫入 %d 區塊" % (s, written))
                for b in range(first, first + count):
                    if is_trailer(b) or b == 0:
                        continue  # 區塊 0（UID）最後再寫
                    self.pn.write_block(b, buf[b])
                    written += 1
            # 最後寫入區塊 0（UID）。一般卡會失敗，只有 magic 卡能成功。
            uid_ok = False
            try:
                self.pn.auth(0, key, kt)
                self.pn.write_block(0, buf[0])
                uid_ok = True
            except PN532Error as e:
                self.log("寫入 UID 失敗：%s" % e)

            # ---- 驗證 ----
            time.sleep(0.8)
            check = self.pn.wait_card(5)
            if check:
                self.show_card(check)
            if uid_ok and check and check[0] == suid:
                self.result("複製成功：UID＋%d 個資料區塊已複製為 %s" % (written, hexs(suid, "")), True)
            elif uid_ok:
                self.result("已寫入 UID 與 %d 個資料區塊，但驗證 UID 時讀不到，請拿開再放上確認" % written, False)
            else:
                self.result("資料已複製（%d 區塊），但 UID 未變更：目標卡不是可改 UID 的卡" % written, False)
        self.bg(job)

    def _render_dump(self):
        self.tree.delete(*self.tree.get_children())
        for r in self.dump_rows:
            if self.only_data_var.get() and r[5] != "data":
                continue
            self.tree.insert("", "end", values=r[:5], tags=(r[5],) if r[5] else ())

    def _pick_row(self, _event):
        sel = self.tree.selection()
        if sel:
            b = self.tree.item(sel[0], "values")[1]
            if str(b).isdigit():
                self.block_var.set(int(b))

    def on_close(self):
        self.polling = False
        if self.pn:
            try:
                self.pn.close()
            except Exception:
                pass
        self.root.destroy()


def main():
    try:  # 讓高解析度 / 縮放螢幕上的文字清晰
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
