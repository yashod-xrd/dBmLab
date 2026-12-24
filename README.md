# Project dBmLab

**Project dBmLab** is a dark-mode **Huawei E3131 Cell Tower Scanner, Coverage Leaderboard & SMS Dashboard**. It auto-detects Huawei E3131 USB modems in both **Stick Mode** (COM port / AT commands, e.g. `COM12` / `COM13`) and **HiLink Mode** (`192.168.x.x` HTTP API).

![Project dBmLab Dashboard](screenshots/dashboard.jpeg)

*(Blurred dashboard preview.)*
![Project dBmLab Dashboard](screenshots/dashboard.png)
![Nearby Tower Scan & SMS](screenshots/scanner.png)
---

## Features

- **Auto-Detection (Stick & HiLink)** — Automatically finds Huawei `VID_12D1` / `PC UI Interface` COM ports or HiLink gateways.
- **Operator Name Mapping** — Translates MCC/MNC codes in the top card and tower scan (`41301=Mobitel`, `41302=Dialog`, `41308=Hutch`, `41305=Airtel`).
- **Live Signal Strength History (dBm)** — Real-time dark-mode `<canvas>` line chart tracking signal readings (last 40 samples, `-115` to `-50 dBm`).
- **Best Coverage Leaderboard** — 10-second `AT+CSQ` benchmark (`Test Current SIM (10s)`) calculating average/min/max dBm, CSQ, and network mode, saved locally in `coverage_leaderboard.json` with a `#1 Best Coverage` badge, quality rating (`Excellent`, `Good`, `Weak`, `Poor`), visible-but-untested operators from `AT+COPS=?`, and a `Clear / New Location` button.
- **Nearby Cell Tower Scan** — Scans available networks and radio modes via `AT+COPS=?` (Stick) or HiLink API.
- **Send SMS & Incoming SMS Inbox** — Send SMS via `AT+CMGS` (or HiLink), read all messages via `AT+CMGL="ALL"`, and delete messages via `AT+CMGD`.
- **USSD Balance / Code Sender** — Send USSD codes via `AT+CUSD` with quick preset buttons (`*100#`, `#100#`, `*456#`, `*#06#`).
- **Offline / Portable Ready** — No external CDN dependencies required.

---

## Requirements

- **Python 3.10+**
- **Huawei E3131** USB modem (Stick Mode or HiLink Mode)
- On Windows (Stick Mode): install **HUAWEI DataCard Driver 6.00.08.00** (`ew_cdcacm.inf`) so the `3G PC UI Interface` COM port is exposed. *(Included in `driver\`.)*

---

## Installation

### Option 1: Using `git clone`

```bash
git clone https://github.com/euyashod-create/dBmLab.git
cd dBmLab
```

### Option 2: Download ZIP

1. Go to [https://github.com/euyashod-create/dBmLab](https://github.com/euyashod-create/dBmLab).
2. Click **Code → Download ZIP**.
3. Extract the ZIP archive and open the folder.

---

## Running Project dBmLab

### Windows (CMD or PowerShell)

Double-click **`run.bat`**, or run:

```powershell
.\run.bat
```

> **Note:** `run.bat` automatically requests **Administrator privileges (UAC)**, switches to its own folder (`%~dp0`), creates `.venv` only once, and installs `requirements.txt` only once (tracked with a `.venv\.installed` marker file so future launches skip `pip` and open instantly).

### Linux / macOS

```bash
chmod +x run.sh
./run.sh
```

It automatically creates `.venv`, installs `requirements.txt`, and starts the dashboard at `http://127.0.0.1:5000`.

---

## Folder Structure

```text
dBmLab/
├── app/
│   ├── app.py              # Flask backend + dark-mode web UI
│   ├── desktop_app.py      # Optional native desktop window (pywebview)
│   └── start.bat           # Desktop window launcher (Windows)
├── driver/                 # Huawei DataCard Driver (Windows)
├── screenshots/
│   └── dashboard.jpeg      # Blurred dashboard screenshot
├── requirements.txt
├── run.bat                 # Smart Windows launcher (auto-UAC + .venv marker)
├── run.sh                  # Linux/macOS launcher
├── .gitignore
└── README.md
```

---

## License

MIT
