# PN532 RFID 讀寫工具

透過 USB to TTL 連接 PN532 模組（UART / HSU 模式），在 Windows 上讀寫 13.56 MHz MIFARE Classic 卡片。提供命令列版與圖形介面版。

| 檔案 | 說明 |
|---|---|
| `pn532_rfid.py` | PN532 精簡驅動（UART/HSU）＋ 命令列選單 |
| `pn532_gui.py` | Tkinter 圖形介面，底層沿用 `pn532_rfid.py` |
| `pn532_password.py` | 修改工程模式密碼的小程式 |
| `pn532_auth.py` | 密碼驗證與儲存（GUI 與修改密碼程式共用） |

## 支援卡片

- MIFARE Classic 1K / 4K（常見白卡、門禁卡等 M1 卡）
- 可辨識 UID 的其他 ISO14443A 卡（Ultralight / NTAG、DESFire 等），但資料讀寫僅支援 MIFARE Classic
- 寫入 UID / 複製卡片需使用 CUID（Gen2）可改號卡

## 硬體接線

| PN532 | USB to TTL |
|---|---|
| VCC | 5V（或 3.3V） |
| GND | GND |
| TXD | RXD |
| RXD | TXD |

- TX / RX 要**交叉接**
- PN532 模組上的撥碼開關設為 **HSU / UART** 模式（通常 SEL0=0, SEL1=0）
- 電腦需安裝 USB to TTL 晶片驅動（CH340 / CP2102 / PL2303）

## 安裝

需要 Python 3（開發時使用 3.13），Tkinter 隨 Windows 版 Python 內建。

```powershell
py -m pip install pyserial
```

## 使用方式

### 圖形介面版

```powershell
py pn532_gui.py
```

選擇 COM 埠 → 按「連線」，狀態列顯示韌體版本即表示連線成功。

**產線模式（預設）**

- 讀取卡號：顯示 UID（HEX）、10 碼十進位卡號、卡片類型
- 連續讀卡：刷卡即自動顯示
- 對固定位置（扇區 1 區塊 4）讀取 / 寫入 / 清除卡號，最多 16 碼英數字
- 使用預設金鑰 `FFFFFFFFFFFF`（Key A）
- 卡號格式與舊版「萬用 RFID開卡器」（卡號.exe）相同，兩者開的卡可以互相讀取：
  卡號以 ASCII **倒序、靠右**放進 16 bytes，前面補字元 `0`（0x30）。
  例：`12345678` → `30 30 30 30 30 30 30 30 38 37 36 35 34 33 32 31`（文字 `0000000087654321`）
- 此格式無法區分卡號「結尾的 0」與補位的 0，讀取時結尾的 0 會被省略（例如 `1230` 讀出為 `123`）；開頭的 0 不受影響
- 「清除」會把區塊寫成全 `00`（空白）

**工程模式（需輸入密碼）**

- 自訂金鑰與 Key A / Key B
- 任意區塊讀寫，可切換文字 / HEX 格式（原始資料，不套用卡號.exe 格式；文字以 UTF-8 靠左、補 `00`）
- 寫入 UID（限 CUID 卡）
- 複製卡片：完整複製 UID＋資料區塊到 CUID 卡（不複製 Trailer 金鑰/權限區塊，以免鎖卡）
- 傾印整張卡：以表格顯示所有區塊，有資料的區塊以黃色標示；點兩下可帶入區塊編號
- 操作紀錄

回到產線模式時，所有參數會還原成產線預設值。

### 命令列版

```powershell
py pn532_rfid.py          # 列出 COM 埠讓你選
py pn532_rfid.py COM3     # 直接指定 COM 埠
```

選單功能：

1. 讀取卡號（UID）
2. 連續讀卡
3. 讀取區塊資料
4. 寫入資料 / 自訂卡號到區塊
5. 寫入 UID（限 CUID 可改號卡）
6. 傾印整張卡

## 工程模式密碼

- 初始密碼：`00000000`
- 修改密碼：執行修改密碼程式，輸入目前密碼與新密碼（至少 4 個字元）

```powershell
py pn532_password.py
```

- 新密碼以 PBKDF2-SHA256 加鹽雜湊存在程式旁的 `pn532_password.json`，不會以明文保存，也不會上傳到 Git
- 每台電腦的密碼各自獨立；忘記密碼時刪除 `pn532_password.json` 即恢復初始密碼 `00000000`
- 打包成 exe 時，`PN532_RFID.exe` 與修改密碼程式需放在同一個資料夾，才會讀到同一份密碼設定

## 安全保護

- 拒絕寫入區塊 0（UID）與 Sector Trailer（每個扇區最後一塊），避免寫錯導致扇區鎖死；改 UID 請使用專用功能
- 寫入後自動讀回比對驗證
- 寫入 UID、清除、複製卡片等破壞性操作皆需確認

## 打包成 exe

使用 PyInstaller 打包圖形介面版：

```powershell
py -m pip install pyinstaller
py -m PyInstaller --noconsole --name PN532_RFID pn532_gui.py
```

輸出位於 `dist\PN532_RFID\`，整個資料夾複製到目標電腦即可執行 `PN532_RFID.exe`。

修改密碼程式可打包成單一 exe，再放進同一個資料夾：

```powershell
py -m PyInstaller --noconsole --onefile --name PN532_Password pn532_password.py
copy dist\PN532_Password.exe dist\PN532_RFID\
```

## 除錯紀錄

圖形介面版會在程式（或 exe）旁產生 `pn532_debug.log`，記錄與 PN532 的收發封包與操作，檔案上限約 1 MB 並自動輪替。

## 常見問題

**找不到 COM 埠**：確認 USB to TTL 已插上，並安裝 CH340 / CP2102 / PL2303 驅動。

**PN532 沒有回應**：檢查 TX/RX 是否交叉接、撥碼開關是否為 HSU 模式、供電是否正常。

**區塊驗證失敗**：金鑰不正確，或卡片不是 MIFARE Classic。

**UID 沒有改變**：該卡不是可改 UID 的 CUID 卡，一般 M1 卡的區塊 0 是唯讀的。
