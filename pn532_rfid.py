# -*- coding: utf-8 -*-
"""
PN532 RFID 讀寫程式（UART / HSU 模式，透過 USB to TTL 連接電腦）

接線：
    PN532 VCC -> USB-TTL 5V（或 3.3V）
    PN532 GND -> USB-TTL GND
    PN532 TXD -> USB-TTL RXD
    PN532 RXD -> USB-TTL TXD
    PN532 模組上的撥碼開關設為 HSU / UART 模式（通常 SEL0=0, SEL1=0）

安裝套件：
    py -m pip install pyserial

執行：
    py pn532_rfid.py            （會列出 COM 埠讓你選）
    py pn532_rfid.py COM3       （直接指定 COM 埠）

支援卡片：MIFARE Classic 1K / 4K（13.56MHz，例如常見的白卡、門禁卡、悠遊卡外型的 M1 卡）
"""

import sys
import time

try:
    import serial
    import serial.tools.list_ports
except ImportError:
    print("找不到 pyserial，請先執行：py -m pip install pyserial")
    sys.exit(1)


DEFAULT_KEY = bytes.fromhex("FFFFFFFFFFFF")

# PN532 指令碼
CMD_GET_FIRMWARE_VERSION = 0x02
CMD_SAM_CONFIGURATION = 0x14
CMD_RF_CONFIGURATION = 0x32
CMD_IN_DATA_EXCHANGE = 0x40
CMD_IN_LIST_PASSIVE_TARGET = 0x4A
CMD_IN_RELEASE = 0x52

ACK_FRAME = b"\x00\x00\xFF\x00\xFF\x00"
WAKEUP = b"\x55\x55" + b"\x00" * 24  # UART(HSU) 喚醒序列

# MIFARE Classic 指令
MIFARE_AUTH_A = 0x60
MIFARE_AUTH_B = 0x61
MIFARE_READ = 0x30
MIFARE_WRITE = 0xA0


class PN532Error(Exception):
    pass


class PN532:
    """以 UART (HSU) 與 PN532 溝通的精簡驅動。"""

    def __init__(self, port, baudrate=115200, log=None):
        self.log = log or (lambda msg: None)  # 除錯紀錄用的 callback
        self.ser = serial.Serial(port, baudrate, timeout=0.05)
        # 部分 USB-TTL (CP2102/CH340) 開啟時會拉動 DTR/RTS，先固定住
        self.ser.dtr = False
        self.ser.rts = False
        self.uid = None  # 目前選到的卡片 UID

    def close(self):
        self.ser.close()

    # ---------- 底層通訊 ----------

    def _write_frame(self, payload, prefix=b""):
        data = bytes([0xD4]) + payload
        length = len(data)
        lcs = (-length) & 0xFF
        dcs = (-sum(data)) & 0xFF
        frame = b"\x00\x00\xFF" + bytes([length, lcs]) + data + bytes([dcs, 0x00])
        self.log("TX %s" % payload.hex(" "))
        self.ser.write(prefix + frame)

    def _read_exact(self, n, deadline):
        buf = bytearray()
        while len(buf) < n:
            if time.time() > deadline:
                raise PN532Error("等待 PN532 回應逾時")
            chunk = self.ser.read(n - len(buf))
            if chunk:
                buf.extend(chunk)
        return bytes(buf)

    def _read_frame(self, timeout):
        """讀一個 frame。回傳 None 表示 ACK，否則回傳資料（不含 TFI）。"""
        deadline = time.time() + timeout
        # 找起始碼 00 FF
        prev = None
        while True:
            b = self._read_exact(1, deadline)[0]
            if prev == 0x00 and b == 0xFF:
                break
            prev = b
        length, lcs = self._read_exact(2, deadline)
        if length == 0x00 and lcs == 0xFF:
            self._read_exact(1, deadline)  # postamble
            return None  # ACK
        if length == 0xFF and lcs == 0x00:
            raise PN532Error("PN532 回傳 NACK")
        if (length + lcs) & 0xFF != 0:
            raise PN532Error("Frame 長度檢查碼錯誤")
        body = self._read_exact(length + 2, deadline)
        data, dcs = body[:length], body[length]
        if (sum(data) + dcs) & 0xFF != 0:
            raise PN532Error("Frame 資料檢查碼錯誤")
        if data[0] == 0x7F:
            raise PN532Error("PN532 回報應用層錯誤")
        if data[0] != 0xD5:
            raise PN532Error("非預期的回應 TFI: %02X" % data[0])
        return data[1:]

    def _call_once(self, cmd, params, timeout, prefix):
        self.ser.reset_input_buffer()
        self._write_frame(bytes([cmd]) + bytes(params), prefix)
        ack = self._read_frame(0.5)
        if ack is not None:
            raise PN532Error("沒有收到 ACK")
        resp = self._read_frame(timeout)
        if resp is None or resp[0] != cmd + 1:
            raise PN532Error("回應指令碼不符")
        self.log("RX %s" % resp.hex(" "))
        return resp[1:]

    def call(self, cmd, params=b"", timeout=1.0, prefix=b"", recover=True):
        """送指令並等回應。通訊失敗時自動重新初始化讀卡機，再重送一次。"""
        try:
            return self._call_once(cmd, params, timeout, prefix)
        except PN532Error as e:
            self.log("ERR cmd %02X: %s" % (cmd, e))
            if not recover:
                raise
            self.recover()
            return self._call_once(cmd, params, timeout, b"")

    def recover(self):
        """中止 PN532 目前的指令並重新初始化（讀卡機卡住時使用）。"""
        self.log("RECOVER")
        try:
            self.ser.write(ACK_FRAME)  # 送 ACK 會讓 PN532 中止正在執行的指令
            time.sleep(0.05)
            self.ser.reset_input_buffer()
            self._init()
        except PN532Error as e:
            self.log("RECOVER failed: %s" % e)
            raise PN532Error("讀卡機沒有回應，請檢查接線或重新連線")
        self.uid = None

    # ---------- PN532 指令 ----------

    def _init(self):
        # UART(HSU) 喚醒：0x55 0x55 + 一串 0x00，要緊接著送第一個指令（SAM 設定）
        last_err = None
        for _ in range(3):
            try:
                self._call_once(CMD_SAM_CONFIGURATION, b"\x01\x14\x01", 1.0, WAKEUP)
                break
            except PN532Error as e:
                last_err = e
                self.ser.write(ACK_FRAME)
                time.sleep(0.2)
                self.ser.reset_input_buffer()
        else:
            raise last_err
        # 設定偵測卡片的重試次數，避免沒有卡片時一直卡住
        self._call_once(CMD_RF_CONFIGURATION, b"\x05\xFF\x01\x10", 1.0, b"")

    def begin(self):
        time.sleep(0.1)
        self._init()
        ic, ver, rev, _support = self.call(CMD_GET_FIRMWARE_VERSION)
        return "PN5%02X 韌體 v%d.%d" % (ic, ver, rev)

    def find_card(self):
        """偵測一張 ISO14443A 卡片，有卡回傳 (uid, atqa, sak)，沒卡回傳 None。"""
        # 先釋放上一張卡，讓換卡後一定能重新選到新卡
        if self.uid is not None:
            try:
                self.call(CMD_IN_RELEASE, b"\x00", recover=False)
            except PN532Error:
                pass
            self.uid = None
        try:
            # 有卡時通常 < 0.1 秒就回應。
            # 這片模組在沒有卡時不會回應、而且之後所有指令都不理，必須重新喚醒；
            # 所以等不到回應就直接 recover()，下一次偵測才會正常。
            r = self.call(CMD_IN_LIST_PASSIVE_TARGET, b"\x01\x00", timeout=0.5, recover=False)
        except PN532Error:
            self.recover()
            return None
        if not r or r[0] == 0:
            return None
        # r: NbTg, Tg, SENS_RES(2), SEL_RES, NFCIDLength, NFCID...
        atqa = r[2:4]
        sak = r[4]
        uid_len = r[5]
        uid = bytes(r[6:6 + uid_len])
        self.uid = uid
        return uid, atqa, sak

    def wait_card(self, seconds=10):
        end = time.time() + seconds
        while time.time() < end:
            card = self.find_card()
            if card:
                return card
            time.sleep(0.1)
        return None

    def _exchange(self, data):
        r = self.call(CMD_IN_DATA_EXCHANGE, b"\x01" + bytes(data), timeout=1.0)
        status = r[0] & 0x3F
        if status != 0:
            raise PN532Error("卡片操作失敗 (狀態碼 0x%02X)" % status)
        return r[1:]

    def auth(self, block, key=DEFAULT_KEY, key_type="A"):
        if self.uid is None:
            raise PN532Error("尚未偵測到卡片")
        cmd = MIFARE_AUTH_A if key_type.upper() == "A" else MIFARE_AUTH_B
        uid4 = self.uid[-4:]  # 7-byte UID 的卡取最後 4 bytes
        try:
            self._exchange(bytes([cmd, block]) + key + uid4)
        except PN532Error:
            raise PN532Error("區塊 %d 驗證失敗（金鑰錯誤或不是 MIFARE Classic 卡）" % block)

    def read_block(self, block):
        data = self._exchange(bytes([MIFARE_READ, block]))
        if len(data) < 16:
            raise PN532Error("讀取資料長度不足")
        return data[:16]

    def write_block(self, block, data16):
        if len(data16) != 16:
            raise ValueError("一個區塊必須剛好 16 bytes")
        self._exchange(bytes([MIFARE_WRITE, block]) + bytes(data16))


# ---------- 小工具 ----------

def hexs(b, sep=" "):
    return sep.join("%02X" % x for x in b)


def uid_to_decimal(uid):
    """常見讀卡機顯示的 10 碼十進位卡號（小端序，前 4 bytes）。"""
    return "%010d" % int.from_bytes(uid[:4], "little")


def card_type(sak):
    return {
        0x08: "MIFARE Classic 1K",
        0x18: "MIFARE Classic 4K",
        0x09: "MIFARE Mini",
        0x00: "MIFARE Ultralight / NTAG",
        0x20: "CPU 卡 / DESFire (ISO14443-4)",
        0x28: "MIFARE Classic 1K + CPU",
    }.get(sak, "未知 (SAK=0x%02X)" % sak)


def ask(prompt, default=None):
    s = input(prompt).strip()
    return s if s else default


def ask_key():
    s = ask("金鑰（12 位 16 進位，直接 Enter 用預設 FFFFFFFFFFFF）：", "FFFFFFFFFFFF")
    s = s.replace(" ", "")
    key = bytes.fromhex(s)
    if len(key) != 6:
        raise ValueError("金鑰必須是 6 bytes（12 個 16 進位字元）")
    kt = ask("金鑰類型 A 或 B（預設 A）：", "A").upper()
    return key, kt


def print_card(card):
    uid, atqa, sak = card
    print("  UID (HEX)   : %s" % hexs(uid))
    print("  UID (連續)  : %s" % hexs(uid, ""))
    print("  卡號 (10 碼): %s" % uid_to_decimal(uid))
    print("  類型        : %s   ATQA=%s SAK=%02X" % (card_type(sak), hexs(atqa), sak))


def need_card(pn):
    print("請把卡片放到讀卡機上...")
    card = pn.wait_card(10)
    if not card:
        raise PN532Error("10 秒內沒有偵測到卡片")
    return card


# ---------- 功能選單 ----------

def menu_read_uid(pn):
    print_card(need_card(pn))


def menu_continuous(pn):
    print("連續讀卡中，按 Ctrl+C 停止。")
    last = None
    try:
        while True:
            card = pn.find_card()
            if card and card[0] != last:
                print("[%s] 卡號 %s  (UID %s)" % (time.strftime("%H:%M:%S"),
                                                uid_to_decimal(card[0]), hexs(card[0], "")))
            last = card[0] if card else None
            time.sleep(0.2)
    except KeyboardInterrupt:
        print("\n已停止。")


def menu_read_block(pn):
    block = int(ask("要讀第幾個區塊（0~63）：", "4"))
    key, kt = ask_key()
    need_card(pn)
    pn.auth(block, key, kt)
    data = pn.read_block(block)
    print("  區塊 %d HEX : %s" % (block, hexs(data)))
    print("  區塊 %d 文字: %s" % (block, "".join(chr(c) if 32 <= c < 127 else "." for c in data)))


def menu_write_block(pn):
    block = int(ask("要寫入第幾個區塊（建議 4 以後，不可為 0 或 3、7、11...）：", "4"))
    if block == 0:
        print("區塊 0 存放 UID，請改用選單「寫入 UID」。")
        return
    if block % 4 == 3 or (block >= 128 and block % 16 == 15):
        print("這是 Sector Trailer（存放金鑰與權限），寫錯會讓整個扇區鎖死，已拒絕。")
        return
    mode = ask("輸入格式：1=文字/卡號  2=16 進位（預設 1）：", "1")
    if mode == "2":
        raw = bytes.fromhex(ask("16 進位資料（最多 32 字元）：", "").replace(" ", ""))
    else:
        raw = ask("要寫入的文字或卡號（最多 16 字元）：", "").encode("utf-8")
    if len(raw) > 16:
        print("資料超過 16 bytes，請縮短。")
        return
    data = raw.ljust(16, b"\x00")
    key, kt = ask_key()
    need_card(pn)
    pn.auth(block, key, kt)
    pn.write_block(block, data)
    check = pn.read_block(block)
    print("寫入完成，讀回驗證：%s  %s" % (hexs(check), "[OK] 正確" if check == data else "[X] 不一致"))


def menu_write_uid(pn):
    print("注意：只有「可改 UID 的卡」（CUID / Gen2 卡）才能寫入 UID，一般 M1 卡區塊 0 是唯讀的。")
    s = ask("新的 UID（8 位 16 進位，例如 1A2B3C4D）：", "").replace(" ", "")
    new_uid = bytes.fromhex(s)
    if len(new_uid) != 4:
        print("UID 必須是 4 bytes（8 個 16 進位字元）")
        return
    key, kt = ask_key()
    card = need_card(pn)
    print("目前卡片：")
    print_card(card)
    pn.auth(0, key, kt)
    old = pn.read_block(0)
    bcc = new_uid[0] ^ new_uid[1] ^ new_uid[2] ^ new_uid[3]
    # 保留原本的 SAK/ATQA/廠商資料，只改 UID 與 BCC
    new_block0 = new_uid + bytes([bcc]) + old[5:]
    print("原區塊 0：%s" % hexs(old))
    print("新區塊 0：%s" % hexs(new_block0))
    if ask("確定寫入？(y/N)：", "n").lower() != "y":
        print("已取消。")
        return
    pn.write_block(0, new_block0)
    print("寫入指令已送出，請把卡片拿開再放上確認新 UID...")
    time.sleep(1.5)
    card = pn.wait_card(10)
    if card:
        print_card(card)
        print("[OK] UID 修改成功" if card[0] == new_uid else "[X] UID 沒有改變（這張卡可能不支援改 UID）")


def menu_dump(pn):
    key, kt = ask_key()
    card = need_card(pn)
    print_card(card)
    sak = card[2]
    sectors = 40 if sak == 0x18 else 16
    found = []    # 有寫入資料的區塊
    locked = []   # 金鑰不對、讀不到的扇區
    print("\n區塊說明：區塊 0 = 廠商/UID，每個扇區最後一塊 = 金鑰與權限（Trailer），其餘為資料區塊")
    for s in range(sectors):
        if s < 32:
            first, count = s * 4, 4
        else:
            first, count = 128 + (s - 32) * 16, 16
        trailer = first + count - 1
        try:
            pn.auth(first, key, kt)
        except PN532Error:
            print("扇區 %2d: 驗證失敗（金鑰不對）" % s)
            locked.append(s)
            pn.find_card()  # 驗證失敗後卡片會進入 HALT，需重新選卡
            continue
        for b in range(first, first + count):
            try:
                data = pn.read_block(b)
            except PN532Error as e:
                print("扇區 %2d 區塊 %3d: 讀取失敗 %s" % (s, b, e))
                continue
            tag = "UID " if b == 0 else ("金鑰" if b == trailer else "資料")
            mark = ""
            if tag == "資料" and data not in (b"\x00" * 16, b"\xFF" * 16):
                found.append((s, b, data))
                mark = "  <== 有資料"
            print("扇區 %2d 區塊 %3d [%s]: %s%s" % (s, b, tag, hexs(data), mark))

    print("\n===== 有寫入資料的區塊 =====")
    if not found:
        print("  沒有找到（所有資料區塊都是空的）")
    for s, b, data in found:
        text = "".join(chr(c) if 32 <= c < 127 else "." for c in data)
        print("  扇區 %2d 區塊 %3d: %s  |%s|" % (s, b, hexs(data), text))
    if locked:
        print("  使用金鑰 %s 無法讀取的扇區：%s" % (hexs(key, ""), ", ".join(str(x) for x in locked)))


def choose_port():
    if len(sys.argv) > 1:
        return sys.argv[1]
    ports = list(serial.tools.list_ports.comports())
    if not ports:
        print("找不到任何 COM 埠，請確認 USB to TTL 已插上並安裝驅動（CH340 / CP2102 / PL2303）。")
        sys.exit(1)
    print("可用的 COM 埠：")
    for i, p in enumerate(ports, 1):
        print("  %d. %s  %s" % (i, p.device, p.description))
    sel = ask("選擇編號（預設 1）：", "1")
    return ports[int(sel) - 1].device


def main():
    port = choose_port()
    try:
        pn = PN532(port)
    except serial.SerialException as e:
        print("無法開啟 %s：%s" % (port, e))
        sys.exit(1)
    try:
        print("已連線 %s，%s" % (port, pn.begin()))
    except PN532Error as e:
        print("PN532 沒有回應：%s" % e)
        print("請檢查：TX/RX 是否交叉接、模組是否切到 HSU(UART) 模式、供電是否正常。")
        pn.close()
        sys.exit(1)

    actions = {
        "1": ("讀取卡號 (UID)", menu_read_uid),
        "2": ("連續讀卡", menu_continuous),
        "3": ("讀取區塊資料", menu_read_block),
        "4": ("寫入資料 / 自訂卡號到區塊", menu_write_block),
        "5": ("寫入 UID（限 CUID 可改號卡）", menu_write_uid),
        "6": ("傾印整張卡", menu_dump),
    }
    try:
        while True:
            print("\n===== PN532 RFID 讀寫 =====")
            for k, (name, _) in actions.items():
                print("  %s. %s" % (k, name))
            print("  0. 離開")
            c = ask("請選擇：", "")
            if c == "0":
                break
            if c not in actions:
                continue
            try:
                actions[c][1](pn)
            except (PN532Error, ValueError) as e:
                print("錯誤：%s" % e)
    except (KeyboardInterrupt, EOFError):
        print()
    finally:
        pn.close()


if __name__ == "__main__":
    main()
