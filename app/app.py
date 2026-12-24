import os
import re
import json
import time
import threading
from urllib.request import urlopen
from urllib.error import URLError

from flask import Flask, jsonify, request, Response

try:
    import serial
    import serial.tools.list_ports
except ImportError:
    serial = None

try:
    from huawei_lte_api.Client import Client
    from huawei_lte_api.Connection import Connection
except ImportError:
    Client = None
    Connection = None

app = Flask(__name__)

# Global modem state & lock
state_lock = threading.Lock()
modem_state = {
    "mode": "none",          # "stick", "hilink", or "none"
    "port": None,            # e.g. "COM5"
    "hilink_ip": None,       # e.g. "192.168.8.1"
    "last_error": None,
}

HILINK_CANDIDATES = ["192.168.8.1", "192.168.1.1", "192.168.0.1", "192.168.100.1"]
BAUD_RATE = 115200
SERIAL_TIMEOUT = 2

OPERATOR_MAP = {
    "41301": "Mobitel",
    "41302": "Dialog",
    "41308": "Hutch",
    "41305": "Airtel",
}

LEADERBOARD_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "coverage_leaderboard.json")


def signal_quality_label(dbm):
    if dbm is None:
        return "Unknown"
    if dbm > -70:
        return "Excellent"
    if dbm >= -85:
        return "Good"
    if dbm >= -100:
        return "Weak"
    return "Poor"


def load_leaderboard():
    try:
        if os.path.exists(LEADERBOARD_FILE):
            with open(LEADERBOARD_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    data.setdefault("tested", {})
                    data.setdefault("available", [])
                    return data
    except Exception:
        pass
    return {"tested": {}, "available": []}


def save_leaderboard(data):
    try:
        with open(LEADERBOARD_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


def build_leaderboard_response():
    data = load_leaderboard()
    tested = list(data.get("tested", {}).values())
    tested.sort(key=lambda x: x.get("avg_dbm", -999), reverse=True)
    for idx, item in enumerate(tested, start=1):
        item["rank"] = idx
        item["rating"] = signal_quality_label(item.get("avg_dbm"))

    tested_names = {t.get("operator", "").lower() for t in tested}
    tested_codes = {str(t.get("mcc_mnc", "")).strip() for t in tested if t.get("mcc_mnc")}
    not_tested = []
    seen = set()
    for av in data.get("available", []):
        op_name = map_operator_name(av.get("operator"), av.get("mcc_mnc"))
        code = str(av.get("mcc_mnc", "")).strip()
        key = (op_name.lower(), code)
        if key in seen:
            continue
        seen.add(key)
        if op_name.lower() not in tested_names and (not code or code not in tested_codes):
            not_tested.append({
                "operator": op_name,
                "mcc_mnc": code,
                "mode": av.get("mode", "Unknown"),
                "status": "Not Tested Yet",
            })
    return {"ok": True, "tested": tested, "not_tested": not_tested}


def map_operator_name(name, mcc_mnc=None):
    if mcc_mnc and str(mcc_mnc).strip() in OPERATOR_MAP:
        return OPERATOR_MAP[str(mcc_mnc).strip()]
    if name and str(name).strip() in OPERATOR_MAP:
        return OPERATOR_MAP[str(name).strip()]
    return name or "Unknown"


def csq_to_dbm_pct(csq):
    if csq is None or csq < 0 or csq == 99:
        return None, 0
    dbm = -113 + (2 * csq)
    pct = max(0, min(100, int(round((csq / 31.0) * 100))))
    return dbm, pct


def dbm_to_pct(dbm):
    if dbm is None:
        return 0
    # Typical cellular range: -113 dBm (0%) to -51 dBm (100%)
    return max(0, min(100, int(round(((dbm + 113) / 62.0) * 100))))


def rat_to_mode(rat):
    mapping = {
        0: "2G (GSM)",
        1: "2G (GSM Compact)",
        2: "3G (UMTS/WCDMA)",
        3: "2G (EGPRS/EDGE)",
        4: "3G (HSDPA)",
        5: "3G (HSUPA)",
        6: "3G (HSPA+)",
        7: "4G (LTE)",
    }
    try:
        return mapping.get(int(rat), f"Unknown ({rat})")
    except (TypeError, ValueError):
        return str(rat) if rat else "Unknown"


def hilink_net_type_to_mode(net_type):
    mapping = {
        "1": "2G (GSM)",
        "2": "2G (GPRS)",
        "3": "2G (EDGE)",
        "4": "3G (WCDMA)",
        "5": "3G (HSDPA)",
        "6": "3G (HSUPA)",
        "7": "3G (HSPA)",
        "8": "3G (TDSCDMA)",
        "9": "3G (HSPA+)",
        "10": "3G (EVDO Rev 0)",
        "11": "3G (EVDO Rev A)",
        "12": "3G (EVDO Rev B)",
        "13": "2G (1xRTT)",
        "14": "3G (UMB)",
        "15": "3G (1xEVDV)",
        "16": "3G (3xRTT)",
        "17": "3G (HSPA+ 64QAM)",
        "18": "3G (HSPA+ MIMO)",
        "19": "4G (LTE)",
        "41": "3G (WCDMA)",
        "44": "3G (HSPA)",
        "45": "3G (HSPA+)",
        "46": "3G (DC-HSPA+)",
        "101": "4G (LTE)",
    }
    s = str(net_type) if net_type is not None else ""
    return mapping.get(s, f"Unknown ({s})" if s else "Unknown")


def list_serial_ports():
    if not serial:
        return []
    ports = []
    for p in serial.tools.list_ports.comports():
        ports.append({
            "device": p.device,
            "description": p.description or "",
            "hwid": p.hwid or "",
            "vid": f"{p.vid:04x}" if p.vid is not None else "",
            "pid": f"{p.pid:04x}" if p.pid is not None else "",
        })
    return ports


def send_at_command(port, cmd, timeout=3, read_until_ok=True):
    with serial.Serial(port, BAUD_RATE, timeout=timeout, write_timeout=timeout) as ser:
        ser.reset_input_buffer()
        ser.write((cmd + "\r\n").encode("ascii", errors="ignore"))
        deadline = time.time() + timeout
        buf = b""
        while time.time() < deadline:
            chunk = ser.read(ser.in_waiting or 1)
            if chunk:
                buf += chunk
                if read_until_ok and (b"\r\nOK\r\n" in buf or b"\r\nERROR\r\n" in buf or b"+CME ERROR:" in buf or b"+CMS ERROR:" in buf):
                    break
            else:
                if buf and not read_until_ok:
                    break
        return buf.decode("utf-8", errors="ignore")


def probe_hilink_ip(ip, timeout=1.5):
    try:
        url = f"http://{ip}/api/webserver/SesTokInfo"
        with urlopen(url, timeout=timeout) as resp:
            if resp.status == 200:
                body = resp.read().decode("utf-8", errors="ignore")
                if "SesInfo" in body or "TokInfo" in body:
                    return True
    except (URLError, OSError, ValueError):
        pass
    return False


def auto_detect_modem(preferred_port=None, preferred_ip=None):
    # 1. Manual overrides if provided
    if preferred_ip:
        if probe_hilink_ip(preferred_ip):
            with state_lock:
                modem_state.update({"mode": "hilink", "hilink_ip": preferred_ip, "port": None, "last_error": None})
            return dict(modem_state)

    if preferred_port and serial:
        try:
            resp = send_at_command(preferred_port, "AT", timeout=2)
            if "OK" in resp:
                with state_lock:
                    modem_state.update({"mode": "stick", "port": preferred_port, "hilink_ip": None, "last_error": None})
                return dict(modem_state)
        except Exception as exc:
            with state_lock:
                modem_state["last_error"] = f"COM port {preferred_port}: {exc}"

    # 2. Check HiLink mode first (fast HTTP probe)
    for ip in HILINK_CANDIDATES:
        if probe_hilink_ip(ip):
            with state_lock:
                modem_state.update({"mode": "hilink", "hilink_ip": ip, "port": None, "last_error": None})
            return dict(modem_state)

    # 3. Check Stick mode (Huawei USB COM ports prioritized)
    if serial:
        ports = list_serial_ports()
        huawei_ports = [
            p for p in ports
            if p["vid"] == "12d1"
            or "huawei" in p["description"].lower()
            or "e3131" in p["description"].lower()
            or "pc ui" in p["description"].lower()
            or "mobile connect" in p["description"].lower()
        ]
        # Prefer PC UI Interface if multiple Huawei ports exist
        huawei_ports.sort(key=lambda p: 0 if "pc ui" in p["description"].lower() else 1)

        for p in huawei_ports:
            try:
                resp = send_at_command(p["device"], "AT", timeout=1.5)
                if "OK" in resp:
                    with state_lock:
                        modem_state.update({"mode": "stick", "port": p["device"], "hilink_ip": None, "last_error": None})
                    return dict(modem_state)
            except Exception:
                continue

    with state_lock:
        modem_state.update({"mode": "none", "port": None, "hilink_ip": None})
        if not modem_state["last_error"]:
            modem_state["last_error"] = "Huawei E3131 not detected in Stick Mode (COM) or HiLink Mode (192.168.x.x)."
    return dict(modem_state)


def parse_stick_status(port):
    result = {
        "mode": "stick",
        "port": port,
        "connected": True,
        "operator": "Unknown",
        "network_mode": "Unknown",
        "signal_dbm": None,
        "signal_pct": 0,
        "csq": None,
        "lac_hex": None,
        "lac_dec": None,
        "cell_id_hex": None,
        "cell_id_dec": None,
        "raw": {},
    }

    with serial.Serial(port, BAUD_RATE, timeout=SERIAL_TIMEOUT, write_timeout=SERIAL_TIMEOUT) as ser:
        def cmd(c, wait=1.5):
            ser.reset_input_buffer()
            ser.write((c + "\r\n").encode("ascii", errors="ignore"))
            deadline = time.time() + wait
            buf = b""
            while time.time() < deadline:
                chunk = ser.read(ser.in_waiting or 1)
                if chunk:
                    buf += chunk
                    if b"\r\nOK\r\n" in buf or b"\r\nERROR\r\n" in buf or b"+CME ERROR:" in buf:
                        break
            return buf.decode("utf-8", errors="ignore")

        # Signal quality
        csq_resp = cmd("AT+CSQ")
        result["raw"]["CSQ"] = csq_resp.strip()
        m = re.search(r"\+CSQ:\s*(\d+),(\d+)", csq_resp)
        if m:
            csq = int(m.group(1))
            dbm, pct = csq_to_dbm_pct(csq)
            result["csq"] = csq
            result["signal_dbm"] = dbm
            result["signal_pct"] = pct

        # Operator & RAT
        cops_resp = cmd("AT+COPS?")
        result["raw"]["COPS"] = cops_resp.strip()
        m = re.search(r'\+COPS:\s*\d+,\d+,"([^"]*)"(?:,(\d+))?', cops_resp)
        if m:
            result["operator"] = map_operator_name(m.group(1))
            if m.group(2) is not None:
                result["network_mode"] = rat_to_mode(m.group(2))

        # LAC & Cell ID via AT+CREG=2;+CREG?
        cmd("AT+CREG=2")
        creg_resp = cmd("AT+CREG?")
        result["raw"]["CREG"] = creg_resp.strip()
        m = re.search(r'\+CREG:\s*\d+,\d+,"([0-9A-Fa-f]+)","([0-9A-Fa-f]+)"(?:,(\d+))?', creg_resp)
        if not m:
            cmd("AT+CGREG=2")
            cgreg_resp = cmd("AT+CGREG?")
            result["raw"]["CGREG"] = cgreg_resp.strip()
            m = re.search(r'\+CGREG:\s*\d+,\d+,"([0-9A-Fa-f]+)","([0-9A-Fa-f]+)"(?:,(\d+))?', cgreg_resp)

        if m:
            lac_hex = m.group(1).upper()
            cid_hex = m.group(2).upper()
            result["lac_hex"] = f"0x{lac_hex}"
            result["lac_dec"] = int(lac_hex, 16)
            result["cell_id_hex"] = f"0x{cid_hex}"
            result["cell_id_dec"] = int(cid_hex, 16)
            if m.group(3) is not None and result["network_mode"] == "Unknown":
                result["network_mode"] = rat_to_mode(m.group(3))

    return result


def parse_hilink_status(ip):
    if not Client or not Connection:
        raise RuntimeError("huawei-lte-api is not installed.")

    result = {
        "mode": "hilink",
        "hilink_ip": ip,
        "connected": True,
        "operator": "Unknown",
        "network_mode": "Unknown",
        "signal_dbm": None,
        "signal_pct": 0,
        "csq": None,
        "lac_hex": None,
        "lac_dec": None,
        "cell_id_hex": None,
        "cell_id_dec": None,
        "raw": {},
    }

    with Connection(f"http://{ip}/", timeout=5) as connection:
        client = Client(connection)

        try:
            plmn = client.net.current_plmn()
            result["raw"]["current_plmn"] = plmn
            result["operator"] = plmn.get("FullName") or plmn.get("ShortName") or "Unknown"
            if plmn.get("Rat") is not None:
                result["network_mode"] = rat_to_mode(plmn.get("Rat"))
        except Exception as exc:
            result["raw"]["current_plmn_error"] = str(exc)

        try:
            mon = client.monitoring.status()
            result["raw"]["monitoring_status"] = mon
            if mon.get("CurrentNetworkType") and result["network_mode"] == "Unknown":
                result["network_mode"] = hilink_net_type_to_mode(mon.get("CurrentNetworkType"))
            sig_icon = mon.get("SignalIcon")
            if sig_icon is not None and str(sig_icon).isdigit():
                result["signal_pct"] = max(0, min(100, int(sig_icon) * 20))
        except Exception as exc:
            result["raw"]["monitoring_status_error"] = str(exc)

        try:
            sig = client.device.signal()
            result["raw"]["signal"] = sig
            rssi_str = sig.get("rssi") or sig.get("rsrp") or ""
            m = re.search(r"(-?\d+)", str(rssi_str))
            if m:
                dbm = int(m.group(1))
                result["signal_dbm"] = dbm
                result["signal_pct"] = dbm_to_pct(dbm)

            cell_id = sig.get("cell_id")
            if cell_id:
                result["cell_id_dec"] = int(cell_id) if str(cell_id).isdigit() else None
                result["cell_id_hex"] = f"0x{int(cell_id):X}" if str(cell_id).isdigit() else str(cell_id)
            lac = sig.get("lac")
            if lac:
                result["lac_dec"] = int(lac) if str(lac).isdigit() else None
                result["lac_hex"] = f"0x{int(lac):X}" if str(lac).isdigit() else str(lac)
        except Exception as exc:
            result["raw"]["signal_error"] = str(exc)

    return result


@app.route("/api/ports")
def api_ports():
    return jsonify({"ports": list_serial_ports(), "hilink_candidates": HILINK_CANDIDATES})


@app.route("/api/detect", methods=["POST"])
def api_detect():
    data = request.get_json(silent=True) or {}
    state = auto_detect_modem(preferred_port=data.get("port"), preferred_ip=data.get("hilink_ip"))
    return jsonify(state)


@app.route("/api/status")
def api_status():
    with state_lock:
        state = dict(modem_state)

    if state["mode"] == "none":
        state = auto_detect_modem()

    if state["mode"] == "stick" and state["port"]:
        try:
            return jsonify(parse_stick_status(state["port"]))
        except Exception as exc:
            with state_lock:
                modem_state["last_error"] = str(exc)
            return jsonify({"mode": "stick", "port": state["port"], "connected": False, "error": str(exc)}), 200

    if state["mode"] == "hilink" and state["hilink_ip"]:
        try:
            return jsonify(parse_hilink_status(state["hilink_ip"]))
        except Exception as exc:
            with state_lock:
                modem_state["last_error"] = str(exc)
            return jsonify({"mode": "hilink", "hilink_ip": state["hilink_ip"], "connected": False, "error": str(exc)}), 200

    return jsonify({
        "mode": "none",
        "connected": False,
        "operator": "Disconnected",
        "network_mode": "--",
        "signal_dbm": None,
        "signal_pct": 0,
        "lac_hex": None,
        "lac_dec": None,
        "cell_id_hex": None,
        "cell_id_dec": None,
        "error": state.get("last_error") or "No Huawei E3131 detected.",
    })


@app.route("/api/scan", methods=["POST"])
def api_scan():
    with state_lock:
        state = dict(modem_state)

    if state["mode"] == "none":
        state = auto_detect_modem()

    if state["mode"] == "stick" and state["port"]:
        try:
            raw = send_at_command(state["port"], "AT+COPS=?", timeout=45)
            towers = []
            # Parse entries like (2,"Dialog","Dialog","41302",2)
            for m in re.finditer(r'\((\d+),"([^"]*)","([^"]*)","([^"]*)"(?:,(\d+))?\)', raw):
                status_map = {"0": "Unknown", "1": "Available", "2": "Current", "3": "Forbidden"}
                towers.append({
                    "status": status_map.get(m.group(1), m.group(1)),
                    "operator": map_operator_name(m.group(2) or m.group(3), m.group(4)),
                    "short_name": m.group(3),
                    "mcc_mnc": m.group(4),
                    "mode": rat_to_mode(m.group(5)) if m.group(5) is not None else "Unknown",
                })
            # Persist visible operators to leaderboard file
            lb = load_leaderboard()
            lb["available"] = [
                {"operator": t["operator"], "mcc_mnc": t["mcc_mnc"], "mode": t["mode"]}
                for t in towers if t["status"] != "Forbidden"
            ]
            save_leaderboard(lb)
            return jsonify({"ok": True, "mode": "stick", "towers": towers, "raw": raw.strip()})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

    if state["mode"] == "hilink" and state["hilink_ip"]:
        try:
            with Connection(f"http://{state['hilink_ip']}/", timeout=45) as connection:
                client = Client(connection)
                plmn_list = client.net.plmn_list()
                networks = plmn_list.get("Networks", {}).get("Network", [])
                if isinstance(networks, dict):
                    networks = [networks]
                status_map = {"0": "Unknown", "1": "Available", "2": "Current", "3": "Forbidden"}
                towers = []
                for n in networks:
                    towers.append({
                        "status": status_map.get(str(n.get("State", "")), str(n.get("State", ""))),
                        "operator": n.get("FullName") or n.get("ShortName") or "Unknown",
                        "short_name": n.get("ShortName") or "",
                        "mcc_mnc": n.get("Numeric") or "",
                        "mode": rat_to_mode(n.get("Rat")) if n.get("Rat") is not None else "Unknown",
                    })
                return jsonify({"ok": True, "mode": "hilink", "towers": towers})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

    return jsonify({"ok": False, "error": "No Huawei E3131 detected. Connect the modem and click Auto-Detect."}), 400


@app.route("/api/sms", methods=["POST"])
def api_sms():
    data = request.get_json(silent=True) or {}
    phone = str(data.get("phone", "")).strip()
    message = str(data.get("message", "")).strip()

    if not phone or not message:
        return jsonify({"ok": False, "error": "Phone number and message are required."}), 400

    with state_lock:
        state = dict(modem_state)

    if state["mode"] == "none":
        state = auto_detect_modem()

    if state["mode"] == "stick" and state["port"]:
        try:
            with serial.Serial(state["port"], BAUD_RATE, timeout=5, write_timeout=5) as ser:
                def send_wait(b, wait=2.5):
                    ser.reset_input_buffer()
                    ser.write(b)
                    deadline = time.time() + wait
                    buf = b""
                    while time.time() < deadline:
                        chunk = ser.read(ser.in_waiting or 1)
                        if chunk:
                            buf += chunk
                            if b">" in buf or b"\r\nOK\r\n" in buf or b"\r\nERROR\r\n" in buf or b"+CMS ERROR:" in buf:
                                break
                    return buf.decode("utf-8", errors="ignore")

                resp_mode = send_wait(b"AT+CMGF=1\r\n")
                if "OK" not in resp_mode:
                    return jsonify({"ok": False, "error": f"Failed to set SMS text mode: {resp_mode.strip()}"}), 500

                prompt = send_wait(f'AT+CMGS="{phone}"\r\n'.encode("ascii", errors="ignore"), wait=3)
                if ">" not in prompt:
                    return jsonify({"ok": False, "error": f"Modem did not accept recipient: {prompt.strip()}"}), 500

                final_resp = send_wait(message.encode("utf-8", errors="replace") + b"\x1a", wait=12)
                if "+CMGS:" in final_resp or "OK" in final_resp:
                    return jsonify({"ok": True, "mode": "stick", "response": final_resp.strip()})
                return jsonify({"ok": False, "error": f"SMS send failed: {final_resp.strip()}"}), 500
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

    if state["mode"] == "hilink" and state["hilink_ip"]:
        try:
            with Connection(f"http://{state['hilink_ip']}/", timeout=10) as connection:
                client = Client(connection)
                res = client.sms.send_sms([phone], message)
                return jsonify({"ok": True, "mode": "hilink", "response": str(res)})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

    return jsonify({"ok": False, "error": "No Huawei E3131 detected. Connect the modem and click Auto-Detect."}), 400


@app.route("/api/sms/inbox")
def api_sms_inbox():
    with state_lock:
        state = dict(modem_state)

    if state["mode"] == "none":
        state = auto_detect_modem()

    if state["mode"] == "stick" and state["port"]:
        try:
            with serial.Serial(state["port"], BAUD_RATE, timeout=5, write_timeout=5) as ser:
                def send_wait(b, wait=4.0):
                    ser.reset_input_buffer()
                    ser.write(b)
                    deadline = time.time() + wait
                    buf = b""
                    while time.time() < deadline:
                        chunk = ser.read(ser.in_waiting or 1)
                        if chunk:
                            buf += chunk
                            if b"\r\nOK\r\n" in buf or b"\r\nERROR\r\n" in buf or b"+CMS ERROR:" in buf or b"+CME ERROR:" in buf:
                                break
                    return buf.decode("utf-8", errors="ignore")

                send_wait(b"AT+CMGF=1\r\n", wait=2.0)
                raw = send_wait(b'AT+CMGL="ALL"\r\n', wait=5.0)
                if "+CMS ERROR:" in raw or "+CME ERROR:" in raw:
                    return jsonify({"ok": False, "error": raw.strip(), "messages": []})

                messages = []
                pattern = re.compile(
                    r'\+CMGL:\s*(\d+),"([^"]*)","([^"]*)",[^,]*,"([^"]*)"\r?\n(.*?)(?=\r?\n\+CMGL:|\r?\nOK\r?\n|\Z)',
                    re.DOTALL,
                )
                for m in pattern.finditer(raw):
                    messages.append({
                        "index": int(m.group(1)),
                        "status": m.group(2),
                        "sender": m.group(3),
                        "timestamp": m.group(4),
                        "text": m.group(5).strip(),
                    })
                messages.sort(key=lambda x: x["index"], reverse=True)
                return jsonify({"ok": True, "mode": "stick", "messages": messages})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc), "messages": []}), 500

    return jsonify({"ok": False, "error": "Inbox requires Stick Mode (COM port).", "messages": []}), 400


@app.route("/api/sms/delete", methods=["POST"])
def api_sms_delete():
    data = request.get_json(silent=True) or {}
    index = data.get("index")
    if index is None or not str(index).isdigit():
        return jsonify({"ok": False, "error": "Valid SMS index is required."}), 400

    with state_lock:
        state = dict(modem_state)

    if state["mode"] == "none":
        state = auto_detect_modem()

    if state["mode"] == "stick" and state["port"]:
        try:
            raw = send_at_command(state["port"], f"AT+CMGD={int(index)}", timeout=5)
            if "OK" in raw:
                return jsonify({"ok": True})
            return jsonify({"ok": False, "error": raw.strip()}), 500
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

    return jsonify({"ok": False, "error": "Delete requires Stick Mode (COM port)."}), 400


@app.route("/api/ussd", methods=["POST"])
def api_ussd():
    data = request.get_json(silent=True) or {}
    code = str(data.get("code", "")).strip()
    if not code:
        return jsonify({"ok": False, "error": "USSD code is required."}), 400

    with state_lock:
        state = dict(modem_state)

    if state["mode"] == "none":
        state = auto_detect_modem()

    if state["mode"] == "stick" and state["port"]:
        try:
            with serial.Serial(state["port"], BAUD_RATE, timeout=12, write_timeout=5) as ser:
                ser.reset_input_buffer()
                ser.write(f'AT+CUSD=1,"{code}",15\r\n'.encode("ascii", errors="ignore"))
                deadline = time.time() + 12
                buf = b""
                while time.time() < deadline:
                    chunk = ser.read(ser.in_waiting or 1)
                    if chunk:
                        buf += chunk
                        if b"+CUSD:" in buf:
                            # Read briefly to ensure closing quote/line finishes
                            time.sleep(0.3)
                            if ser.in_waiting:
                                buf += ser.read(ser.in_waiting)
                            break
                        if b"\r\nERROR\r\n" in buf or b"+CME ERROR:" in buf:
                            break
                raw = buf.decode("utf-8", errors="ignore")
                m = re.search(r'\+CUSD:\s*\d+,"(.*?)"(?:,\d+)?', raw, re.DOTALL)
                if m:
                    return jsonify({"ok": True, "response": m.group(1).strip(), "raw": raw.strip()})
                if "ERROR" in raw:
                    return jsonify({"ok": False, "error": raw.strip()}), 500
                return jsonify({"ok": True, "response": raw.strip() or "No USSD response received.", "raw": raw.strip()})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

    return jsonify({"ok": False, "error": "USSD requires Stick Mode (COM port)."}), 400


@app.route("/api/leaderboard")
def api_leaderboard():
    return jsonify(build_leaderboard_response())


@app.route("/api/leaderboard/test", methods=["POST"])
def api_leaderboard_test():
    with state_lock:
        state = dict(modem_state)

    if state["mode"] == "none":
        state = auto_detect_modem()

    if state["mode"] != "stick" or not state["port"]:
        return jsonify({"ok": False, "error": "Coverage test requires Stick Mode (COM port)."}), 400

    try:
        samples_dbm = []
        samples_csq = []
        operator = "Unknown"
        mcc_mnc = ""
        network_mode = "Unknown"

        with serial.Serial(state["port"], BAUD_RATE, timeout=2, write_timeout=2) as ser:
            def cmd(c, wait=1.5):
                ser.reset_input_buffer()
                ser.write((c + "\r\n").encode("ascii", errors="ignore"))
                deadline = time.time() + wait
                buf = b""
                while time.time() < deadline:
                    chunk = ser.read(ser.in_waiting or 1)
                    if chunk:
                        buf += chunk
                        if b"\r\nOK\r\n" in buf or b"\r\nERROR\r\n" in buf or b"+CME ERROR:" in buf:
                            break
                return buf.decode("utf-8", errors="ignore")

            cops_resp = cmd("AT+COPS?")
            m = re.search(r'\+COPS:\s*\d+,\d+,"([^"]*)"(?:,(\d+))?', cops_resp)
            if m:
                raw_op = m.group(1) or ""
                if raw_op.isdigit():
                    mcc_mnc = raw_op
                operator = map_operator_name(raw_op, mcc_mnc)
                if m.group(2) is not None:
                    network_mode = rat_to_mode(m.group(2))

            end_time = time.time() + 10.0
            while time.time() < end_time:
                csq_resp = cmd("AT+CSQ", wait=1.2)
                m_csq = re.search(r"\+CSQ:\s*(\d+),(\d+)", csq_resp)
                if m_csq:
                    csq = int(m_csq.group(1))
                    dbm, _ = csq_to_dbm_pct(csq)
                    if dbm is not None:
                        samples_dbm.append(dbm)
                        samples_csq.append(csq)
                time.sleep(0.8)

        if not samples_dbm:
            return jsonify({"ok": False, "error": "No valid signal samples (AT+CSQ) received over 10 seconds."}), 500

        avg_dbm = round(sum(samples_dbm) / len(samples_dbm), 1)
        entry = {
            "operator": operator,
            "mcc_mnc": mcc_mnc,
            "avg_dbm": avg_dbm,
            "min_dbm": min(samples_dbm),
            "max_dbm": max(samples_dbm),
            "avg_csq": round(sum(samples_csq) / len(samples_csq), 1),
            "network_mode": network_mode,
            "samples": len(samples_dbm),
            "rating": signal_quality_label(avg_dbm),
            "tested_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

        lb = load_leaderboard()
        lb["tested"][operator] = entry
        save_leaderboard(lb)
        return jsonify({"ok": True, "entry": entry, "leaderboard": build_leaderboard_response()})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/leaderboard/clear", methods=["POST"])
def api_leaderboard_clear():
    save_leaderboard({"tested": {}, "available": []})
    return jsonify({"ok": True, "leaderboard": build_leaderboard_response()})


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Project dBmLab — Huawei E3131 Cell Tower Scanner &amp; SMS Dashboard</title>
<style>
  :root {
    --bg: #0b0f17;
    --card: #131a26;
    --card-border: #232f45;
    --text: #e6edf7;
    --muted: #8ea0b8;
    --accent: #38bdf8;
    --accent-2: #22c55e;
    --warn: #f59e0b;
    --danger: #ef4444;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    min-height: 100vh;
    padding: 20px;
  }
  .container { max-width: 1120px; margin: 0 auto; }
  header {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    margin-bottom: 20px;
    padding-bottom: 16px;
    border-bottom: 1px solid var(--card-border);
  }
  header h1 { font-size: 1.45rem; font-weight: 700; letter-spacing: -0.02em; }
  header p { color: var(--muted); font-size: 0.88rem; margin-top: 2px; }
  .badge {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 6px 12px;
    border-radius: 999px;
    font-size: 0.82rem;
    font-weight: 600;
    background: #1b2537;
    border: 1px solid var(--card-border);
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--danger); }
  .dot.ok { background: var(--accent-2); box-shadow: 0 0 8px var(--accent-2); }
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
    gap: 14px;
    margin-bottom: 18px;
  }
  .card {
    background: var(--card);
    border: 1px solid var(--card-border);
    border-radius: 12px;
    padding: 16px 18px;
  }
  .label { color: var(--muted); font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.06em; margin-bottom: 8px; }
  .value { font-size: 1.4rem; font-weight: 700; color: var(--text); }
  .sub { font-size: 0.82rem; color: var(--muted); margin-top: 4px; }
  .bar-bg {
    height: 10px;
    background: #1e293b;
    border-radius: 999px;
    overflow: hidden;
    margin-top: 10px;
  }
  .bar-fill {
    height: 100%;
    width: 0%;
    border-radius: 999px;
    background: linear-gradient(90deg, var(--danger), var(--warn), var(--accent-2));
    transition: width 0.4s ease;
  }
  .two-col {
    display: grid;
    grid-template-columns: 1.25fr 1fr;
    gap: 16px;
    margin-bottom: 18px;
  }
  @media (max-width: 820px) {
    .two-col { grid-template-columns: 1fr; }
  }
  .section-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    margin-bottom: 12px;
  }
  .section-head h2 { font-size: 1.05rem; font-weight: 600; }
  button {
    background: var(--accent);
    color: #06131f;
    border: none;
    border-radius: 8px;
    padding: 8px 14px;
    font-weight: 600;
    font-size: 0.86rem;
    cursor: pointer;
    transition: opacity 0.15s ease;
  }
  button:hover { opacity: 0.9; }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  button.secondary { background: #223047; color: var(--text); border: 1px solid var(--card-border); }
  button.success { background: var(--accent-2); color: #052210; }
  button.danger { background: rgba(239, 68, 68, 0.16); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.4); padding: 4px 10px; font-size: 0.78rem; }
  .ussd-box {
    background: #0d1420;
    border: 1px solid var(--card-border);
    border-radius: 8px;
    padding: 10px 12px;
    min-height: 76px;
    font-size: 0.86rem;
    white-space: pre-wrap;
    color: var(--text);
    margin-top: 10px;
  }
  .preset-row { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
  canvas#sigChart { width: 100%; height: 180px; display: block; }
  input, textarea, select {
    width: 100%;
    background: #0d1420;
    color: var(--text);
    border: 1px solid var(--card-border);
    border-radius: 8px;
    padding: 9px 11px;
    font-size: 0.9rem;
    font-family: inherit;
    margin-bottom: 10px;
  }
  textarea { min-height: 92px; resize: vertical; }
  table { width: 100%; border-collapse: collapse; font-size: 0.86rem; }
  th, td { text-align: left; padding: 9px 8px; border-bottom: 1px solid var(--card-border); }
  th { color: var(--muted); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; }
  .pill {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.75rem;
    background: #1e2d44;
    color: var(--accent);
  }
  .pill.current { background: rgba(34, 197, 94, 0.16); color: var(--accent-2); }
  .pill.forbidden { background: rgba(239, 68, 68, 0.16); color: var(--danger); }
  .alert {
    padding: 10px 14px;
    border-radius: 8px;
    font-size: 0.85rem;
    margin-bottom: 14px;
    background: rgba(245, 158, 11, 0.12);
    border: 1px solid rgba(245, 158, 11, 0.35);
    color: #fde68a;
    display: none;
  }
  .alert.show { display: block; }
  .msg-status { font-size: 0.84rem; margin-top: 8px; min-height: 20px; }
  .toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .settings-row { display: grid; grid-template-columns: 1fr 1fr auto; gap: 10px; align-items: end; }
  @media (max-width: 680px) { .settings-row { grid-template-columns: 1fr; } }
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>Project dBmLab</h1>
      <p>Huawei E3131 Cell Tower Scanner, Coverage Leaderboard &amp; SMS Dashboard</p>
    </div>
    <div class="toolbar">
      <span class="badge" id="modeBadge"><span class="dot" id="modeDot"></span><span id="modeText">Detecting...</span></span>
      <button class="secondary" onclick="detectModem()">Auto-Detect</button>
      <button class="secondary" onclick="refreshStatus()">Refresh</button>
    </div>
  </header>

  <div class="alert" id="alertBox"></div>

  <div class="grid">
    <div class="card">
      <div class="label">Signal Strength</div>
      <div class="value" id="sigDbm">-- dBm</div>
      <div class="sub" id="sigPct">0% signal</div>
      <div class="bar-bg"><div class="bar-fill" id="sigBar"></div></div>
    </div>
    <div class="card">
      <div class="label">Operator</div>
      <div class="value" id="operator">--</div>
      <div class="sub" id="connInfo">Waiting for modem</div>
    </div>
    <div class="card">
      <div class="label">Network Mode</div>
      <div class="value" id="netMode">--</div>
      <div class="sub">2G / 3G / 4G RAT</div>
    </div>
    <div class="card">
      <div class="label">LAC (Location Area)</div>
      <div class="value" id="lacHex">--</div>
      <div class="sub" id="lacDec">Decimal: --</div>
    </div>
    <div class="card">
      <div class="label">Cell ID</div>
      <div class="value" id="cidHex">--</div>
      <div class="sub" id="cidDec">Decimal: --</div>
    </div>
  </div>

  <div class="card" style="margin-bottom:18px;">
    <div class="section-head">
      <h2>Live Signal Strength History (dBm)</h2>
      <span class="sub" id="chartSummary">Waiting for readings...</span>
    </div>
    <canvas id="sigChart" width="1040" height="180"></canvas>
  </div>

  <div class="card" style="margin-bottom:18px;">
    <div class="section-head">
      <h2>Best Coverage Leaderboard</h2>
      <div class="toolbar">
        <button class="success" id="lbTestBtn" onclick="testCurrentSim()">Test Current SIM (10s)</button>
        <button class="secondary" id="lbClearBtn" onclick="clearLeaderboard()">Clear / New Location</button>
      </div>
    </div>
    <div class="msg-status" id="lbStatus" style="margin-top:0; margin-bottom:8px;"></div>
    <div style="overflow-x:auto;">
      <table>
        <thead>
          <tr>
            <th>Rank</th>
            <th>Operator</th>
            <th>Avg dBm</th>
            <th>Min / Max</th>
            <th>CSQ</th>
            <th>Mode</th>
            <th>Quality</th>
            <th>Status</th>
          </tr>
        </thead>
        <tbody id="lbBody">
          <tr><td colspan="8" style="color:var(--muted);">No providers tested yet. Click "Test Current SIM (10s)" to benchmark this SIM.</td></tr>
        </tbody>
      </table>
    </div>
  </div>

  <div class="two-col">
    <div class="card">
      <div class="section-head">
        <h2>Nearby Cell Tower Scan (AT+COPS=?)</h2>
        <button id="scanBtn" onclick="scanTowers()">Scan Nearby Towers</button>
      </div>
      <p class="sub" style="margin-bottom:10px;">Scans available operators &amp; radio technologies. May take 10–30 seconds in Stick Mode.</p>
      <div style="overflow-x:auto;">
        <table>
          <thead>
            <tr>
              <th>Status</th>
              <th>Operator</th>
              <th>MCC/MNC</th>
              <th>Mode</th>
            </tr>
          </thead>
          <tbody id="towerBody">
            <tr><td colspan="4" style="color:var(--muted);">Click "Scan Nearby Towers" to start.</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="section-head">
        <h2>Send SMS (Any SIM)</h2>
      </div>
      <label class="label" for="smsPhone">Recipient Number</label>
      <input id="smsPhone" type="text" placeholder="+94771234567" />
      <label class="label" for="smsText">Message</label>
      <textarea id="smsText" placeholder="Type your SMS message here..." oninput="updateCount()"></textarea>
      <div style="display:flex; justify-content:space-between; align-items:center;">
        <span class="sub" id="charCount">0 / 160 chars</span>
        <button class="success" id="smsBtn" onclick="sendSMS()">Send SMS</button>
      </div>
      <div class="msg-status" id="smsStatus"></div>
    </div>
  </div>

  <div class="two-col">
    <div class="card">
      <div class="section-head">
        <h2>Incoming SMS Inbox (AT+CMGL="ALL")</h2>
        <button class="secondary" id="inboxBtn" onclick="loadInbox()">Refresh Inbox</button>
      </div>
      <div style="overflow-x:auto; max-height:300px; overflow-y:auto;">
        <table>
          <thead>
            <tr>
              <th>From</th>
              <th>Message</th>
              <th>Time</th>
              <th></th>
            </tr>
          </thead>
          <tbody id="inboxBody">
            <tr><td colspan="4" style="color:var(--muted);">Click "Refresh Inbox" to load SMS.</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="section-head">
        <h2>USSD Balance / Code Sender (AT+CUSD)</h2>
      </div>
      <label class="label" for="ussdCode">USSD Code</label>
      <input id="ussdCode" type="text" placeholder="*100# or #100#" />
      <div class="preset-row">
        <button class="secondary" onclick="setUssd('*100#')">*100#</button>
        <button class="secondary" onclick="setUssd('#100#')">#100#</button>
        <button class="secondary" onclick="setUssd('*456#')">*456#</button>
        <button class="secondary" onclick="setUssd('*#06#')">*#06#</button>
      </div>
      <button id="ussdBtn" onclick="sendUssd()">Send USSD</button>
      <div class="ussd-box" id="ussdResult">Response will appear here...</div>
    </div>
  </div>

  <div class="card">
    <div class="section-head">
      <h2>Manual Connection Override (Optional)</h2>
    </div>
    <div class="settings-row">
      <div>
        <label class="label" for="portSelect">Stick Mode COM Port</label>
        <select id="portSelect"><option value="">Auto-detect</option></select>
      </div>
      <div>
        <label class="label" for="ipInput">HiLink Mode IP</label>
        <input id="ipInput" type="text" placeholder="192.168.8.1" style="margin-bottom:0;" />
      </div>
      <button class="secondary" onclick="applyOverride()">Connect</button>
    </div>
  </div>
</div>

<script>
async function loadPorts() {
  try {
    const r = await fetch('/api/ports');
    const data = await r.json();
    const sel = document.getElementById('portSelect');
    sel.innerHTML = '<option value="">Auto-detect</option>';
    (data.ports || []).forEach(p => {
      const opt = document.createElement('option');
      opt.value = p.device;
      opt.textContent = `${p.device} — ${p.description}`;
      sel.appendChild(opt);
    });
  } catch (e) {}
}

function showAlert(msg) {
  const el = document.getElementById('alertBox');
  if (msg) {
    el.textContent = msg;
    el.classList.add('show');
  } else {
    el.classList.remove('show');
  }
}

async function refreshStatus() {
  try {
    const r = await fetch('/api/status');
    const d = await r.json();
    const dot = document.getElementById('modeDot');
    const modeText = document.getElementById('modeText');

    if (d.connected && d.mode === 'stick') {
      dot.classList.add('ok');
      modeText.textContent = `Stick Mode (${d.port})`;
      document.getElementById('connInfo').textContent = `COM Port: ${d.port}`;
      showAlert('');
    } else if (d.connected && d.mode === 'hilink') {
      dot.classList.add('ok');
      modeText.textContent = `HiLink Mode (${d.hilink_ip})`;
      document.getElementById('connInfo').textContent = `Gateway: http://${d.hilink_ip}`;
      showAlert('');
    } else {
      dot.classList.remove('ok');
      modeText.textContent = 'No Modem Detected';
      document.getElementById('connInfo').textContent = 'Plug in Huawei E3131';
      showAlert(d.error || 'Huawei E3131 not detected in Stick Mode or HiLink Mode.');
    }

    document.getElementById('sigDbm').textContent = d.signal_dbm !== null && d.signal_dbm !== undefined ? `${d.signal_dbm} dBm` : '-- dBm';
    document.getElementById('sigPct').textContent = `${d.signal_pct || 0}% signal` + (d.csq !== null && d.csq !== undefined ? ` (CSQ ${d.csq})` : '');
    document.getElementById('sigBar').style.width = `${d.signal_pct || 0}%`;
    document.getElementById('operator').textContent = d.operator || '--';
    document.getElementById('netMode').textContent = d.network_mode || '--';
    document.getElementById('lacHex').textContent = d.lac_hex || '--';
    document.getElementById('lacDec').textContent = d.lac_dec !== null && d.lac_dec !== undefined ? `Decimal: ${d.lac_dec}` : 'Decimal: --';
    document.getElementById('cidHex').textContent = d.cell_id_hex || '--';
    document.getElementById('cidDec').textContent = d.cell_id_dec !== null && d.cell_id_dec !== undefined ? `Decimal: ${d.cell_id_dec}` : 'Decimal: --';
    if (d.signal_dbm !== null && d.signal_dbm !== undefined) {
      pushSignalPoint(d.signal_dbm);
    }
  } catch (e) {
    showAlert('Failed to reach backend API: ' + e.message);
  }
}

async function detectModem() {
  document.getElementById('modeText').textContent = 'Detecting...';
  await fetch('/api/detect', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({}) });
  await loadPorts();
  await refreshStatus();
}

async function applyOverride() {
  const port = document.getElementById('portSelect').value || null;
  const hilink_ip = document.getElementById('ipInput').value.trim() || null;
  await fetch('/api/detect', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ port, hilink_ip })
  });
  await refreshStatus();
}

async function scanTowers() {
  const btn = document.getElementById('scanBtn');
  const tbody = document.getElementById('towerBody');
  btn.disabled = true;
  btn.textContent = 'Scanning...';
  tbody.innerHTML = '<tr><td colspan="4" style="color:var(--muted);">Scanning nearby cell towers, please wait...</td></tr>';
  try {
    const r = await fetch('/api/scan', { method: 'POST' });
    const d = await r.json();
    if (!d.ok) {
      tbody.innerHTML = `<tr><td colspan="4" style="color:var(--danger);">${d.error || 'Scan failed'}</td></tr>`;
    } else if (!d.towers || d.towers.length === 0) {
      tbody.innerHTML = '<tr><td colspan="4" style="color:var(--muted);">No networks returned.</td></tr>';
    } else {
      tbody.innerHTML = d.towers.map(t => {
        const cls = t.status === 'Current' ? 'current' : (t.status === 'Forbidden' ? 'forbidden' : '');
        return `<tr>
          <td><span class="pill ${cls}">${t.status}</span></td>
          <td>${t.operator}</td>
          <td>${t.mcc_mnc || '--'}</td>
          <td>${t.mode}</td>
        </tr>`;
      }).join('');
    }
    loadLeaderboard();
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="4" style="color:var(--danger);">Error: ${e.message}</td></tr>`;
  } finally {
    btn.disabled = false;
    btn.textContent = 'Scan Nearby Towers';
  }
}

function updateCount() {
  const len = document.getElementById('smsText').value.length;
  document.getElementById('charCount').textContent = `${len} / 160 chars`;
}

async function sendSMS() {
  const phone = document.getElementById('smsPhone').value.trim();
  const message = document.getElementById('smsText').value.trim();
  const statusEl = document.getElementById('smsStatus');
  const btn = document.getElementById('smsBtn');

  if (!phone || !message) {
    statusEl.style.color = 'var(--warn)';
    statusEl.textContent = 'Enter both recipient number and message.';
    return;
  }

  btn.disabled = true;
  statusEl.style.color = 'var(--muted)';
  statusEl.textContent = 'Sending SMS...';
  try {
    const r = await fetch('/api/sms', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ phone, message })
    });
    const d = await r.json();
    if (d.ok) {
      statusEl.style.color = 'var(--accent-2)';
      statusEl.textContent = `SMS sent via ${d.mode.toUpperCase()} mode.`;
      document.getElementById('smsText').value = '';
      updateCount();
    } else {
      statusEl.style.color = 'var(--danger)';
      statusEl.textContent = d.error || 'Failed to send SMS.';
    }
  } catch (e) {
    statusEl.style.color = 'var(--danger)';
    statusEl.textContent = 'Error: ' + e.message;
  } finally {
    btn.disabled = false;
  }
}

const sigHistory = [];
const MAX_SIG_POINTS = 40;

function pushSignalPoint(dbm) {
  const now = new Date();
  const label = now.toTimeString().slice(0, 8);
  sigHistory.push({ dbm, label });
  if (sigHistory.length > MAX_SIG_POINTS) sigHistory.shift();
  drawSignalChart();
}

function drawSignalChart() {
  const canvas = document.getElementById('sigChart');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const w = canvas.width;
  const h = canvas.height;
  ctx.clearRect(0, 0, w, h);

  const padL = 52, padR = 16, padT = 16, padB = 26;
  const minDbm = -115, maxDbm = -50;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;

  ctx.strokeStyle = '#232f45';
  ctx.lineWidth = 1;
  ctx.fillStyle = '#8ea0b8';
  ctx.font = '11px system-ui, sans-serif';
  [-50, -70, -90, -110].forEach(val => {
    const y = padT + ((maxDbm - val) / (maxDbm - minDbm)) * plotH;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(w - padR, y);
    ctx.stroke();
    ctx.fillText(`${val} dBm`, 4, y + 4);
  });

  if (sigHistory.length === 0) return;

  const summary = document.getElementById('chartSummary');
  const latest = sigHistory[sigHistory.length - 1];
  summary.textContent = `Latest: ${latest.dbm} dBm (${sigHistory.length} samples)`;

  const pts = sigHistory.map((p, i) => {
    const x = padL + (sigHistory.length === 1 ? plotW / 2 : (i / (sigHistory.length - 1)) * plotW);
    const clamped = Math.max(minDbm, Math.min(maxDbm, p.dbm));
    const y = padT + ((maxDbm - clamped) / (maxDbm - minDbm)) * plotH;
    return { x, y, label: p.label };
  });

  const grad = ctx.createLinearGradient(0, padT, 0, h - padB);
  grad.addColorStop(0, 'rgba(56, 189, 248, 0.35)');
  grad.addColorStop(1, 'rgba(56, 189, 248, 0.02)');
  ctx.beginPath();
  ctx.moveTo(pts[0].x, h - padB);
  pts.forEach(p => ctx.lineTo(p.x, p.y));
  ctx.lineTo(pts[pts.length - 1].x, h - padB);
  ctx.closePath();
  ctx.fillStyle = grad;
  ctx.fill();

  ctx.beginPath();
  pts.forEach((p, i) => i === 0 ? ctx.moveTo(p.x, p.y) : ctx.lineTo(p.x, p.y));
  ctx.strokeStyle = '#38bdf8';
  ctx.lineWidth = 2.5;
  ctx.stroke();

  ctx.fillStyle = '#22c55e';
  const last = pts[pts.length - 1];
  ctx.beginPath();
  ctx.arc(last.x, last.y, 4, 0, Math.PI * 2);
  ctx.fill();

  ctx.fillStyle = '#8ea0b8';
  ctx.fillText(pts[0].label, padL, h - 6);
  if (pts.length > 1) {
    ctx.fillText(last.label, w - padR - 54, h - 6);
  }
}

function escapeHtml(s) {
  return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

async function loadInbox() {
  const btn = document.getElementById('inboxBtn');
  const tbody = document.getElementById('inboxBody');
  btn.disabled = true;
  btn.textContent = 'Loading...';
  tbody.innerHTML = '<tr><td colspan="4" style="color:var(--muted);">Reading SMS from SIM...</td></tr>';
  try {
    const r = await fetch('/api/sms/inbox');
    const d = await r.json();
    if (!d.ok) {
      tbody.innerHTML = `<tr><td colspan="4" style="color:var(--danger);">${escapeHtml(d.error || 'Failed to read inbox')}</td></tr>`;
    } else if (!d.messages || d.messages.length === 0) {
      tbody.innerHTML = '<tr><td colspan="4" style="color:var(--muted);">No SMS messages found.</td></tr>';
    } else {
      tbody.innerHTML = d.messages.map(m => `<tr>
        <td>${escapeHtml(m.sender)}<div class="sub">${escapeHtml(m.status)}</div></td>
        <td>${escapeHtml(m.text)}</td>
        <td style="white-space:nowrap; font-size:0.78rem; color:var(--muted);">${escapeHtml(m.timestamp)}</td>
        <td><button class="danger" onclick="deleteSms(${m.index})">Delete</button></td>
      </tr>`).join('');
    }
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="4" style="color:var(--danger);">Error: ${escapeHtml(e.message)}</td></tr>`;
  } finally {
    btn.disabled = false;
    btn.textContent = 'Refresh Inbox';
  }
}

async function deleteSms(index) {
  try {
    const r = await fetch('/api/sms/delete', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ index })
    });
    const d = await r.json();
    if (d.ok) {
      await loadInbox();
    } else {
      alert('Failed to delete SMS: ' + (d.error || 'Unknown error'));
    }
  } catch (e) {
    alert('Error deleting SMS: ' + e.message);
  }
}

function setUssd(code) {
  document.getElementById('ussdCode').value = code;
}

async function sendUssd() {
  const code = document.getElementById('ussdCode').value.trim();
  const btn = document.getElementById('ussdBtn');
  const box = document.getElementById('ussdResult');
  if (!code) {
    box.style.color = 'var(--warn)';
    box.textContent = 'Please enter a USSD code (e.g. *100#).';
    return;
  }
  btn.disabled = true;
  box.style.color = 'var(--muted)';
  box.textContent = `Sending ${code}...`;
  try {
    const r = await fetch('/api/ussd', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ code })
    });
    const d = await r.json();
    if (d.ok) {
      box.style.color = 'var(--accent-2)';
      box.textContent = d.response || 'No response.';
    } else {
      box.style.color = 'var(--danger)';
      box.textContent = d.error || 'USSD request failed.';
    }
  } catch (e) {
    box.style.color = 'var(--danger)';
    box.textContent = 'Error: ' + e.message;
  } finally {
    btn.disabled = false;
  }
}

function qualityPillClass(rating) {
  if (rating === 'Excellent' || rating === 'Good') return 'current';
  if (rating === 'Poor') return 'forbidden';
  return '';
}

async function loadLeaderboard() {
  try {
    const r = await fetch('/api/leaderboard');
    const d = await r.json();
    const tbody = document.getElementById('lbBody');
    const tested = d.tested || [];
    const notTested = d.not_tested || [];

    if (tested.length === 0 && notTested.length === 0) {
      tbody.innerHTML = '<tr><td colspan="8" style="color:var(--muted);">No providers tested yet. Click "Test Current SIM (10s)" or scan nearby towers.</td></tr>';
      return;
    }

    const rows = tested.map(t => {
      const rankBadge = t.rank === 1
        ? '<span class="pill current">#1 Best Coverage</span>'
        : `#${t.rank}`;
      return `<tr>
        <td>${rankBadge}</td>
        <td><strong>${escapeHtml(t.operator)}</strong>${t.mcc_mnc ? `<div class="sub">${escapeHtml(t.mcc_mnc)}</div>` : ''}</td>
        <td><strong>${t.avg_dbm} dBm</strong></td>
        <td style="color:var(--muted);">${t.min_dbm} / ${t.max_dbm}</td>
        <td>${t.avg_csq}</td>
        <td>${escapeHtml(t.network_mode)}</td>
        <td><span class="pill ${qualityPillClass(t.rating)}">${escapeHtml(t.rating)}</span></td>
        <td><span class="sub">Tested (${t.samples}x)</span></td>
      </tr>`;
    });

    notTested.forEach(nt => {
      rows.push(`<tr style="opacity:0.75;">
        <td>--</td>
        <td>${escapeHtml(nt.operator)}${nt.mcc_mnc ? `<div class="sub">${escapeHtml(nt.mcc_mnc)}</div>` : ''}</td>
        <td>--</td>
        <td>--</td>
        <td>--</td>
        <td>${escapeHtml(nt.mode)}</td>
        <td>--</td>
        <td><span class="pill">Available — Not Tested Yet</span></td>
      </tr>`);
    });

    tbody.innerHTML = rows.join('');
  } catch (e) {}
}

async function testCurrentSim() {
  const btn = document.getElementById('lbTestBtn');
  const statusEl = document.getElementById('lbStatus');
  btn.disabled = true;
  btn.textContent = 'Testing (10s)...';
  statusEl.style.color = 'var(--muted)';
  statusEl.textContent = 'Sampling AT+CSQ for 10 seconds, please wait...';
  try {
    const r = await fetch('/api/leaderboard/test', { method: 'POST' });
    const d = await r.json();
    if (d.ok) {
      statusEl.style.color = 'var(--accent-2)';
      statusEl.textContent = `Saved ${d.entry.operator}: ${d.entry.avg_dbm} dBm avg (${d.entry.rating}, ${d.entry.samples} samples).`;
      await loadLeaderboard();
    } else {
      statusEl.style.color = 'var(--danger)';
      statusEl.textContent = d.error || 'Coverage test failed.';
    }
  } catch (e) {
    statusEl.style.color = 'var(--danger)';
    statusEl.textContent = 'Error: ' + e.message;
  } finally {
    btn.disabled = false;
    btn.textContent = 'Test Current SIM (10s)';
  }
}

async function clearLeaderboard() {
  const statusEl = document.getElementById('lbStatus');
  try {
    await fetch('/api/leaderboard/clear', { method: 'POST' });
    statusEl.style.color = 'var(--muted)';
    statusEl.textContent = 'Leaderboard cleared for new location.';
    await loadLeaderboard();
  } catch (e) {
    statusEl.style.color = 'var(--danger)';
    statusEl.textContent = 'Error: ' + e.message;
  }
}

loadPorts();
refreshStatus();
loadLeaderboard();
drawSignalChart();
setInterval(refreshStatus, 4000);
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return Response(HTML_PAGE, mimetype="text/html")


if __name__ == "__main__":
    print("=" * 60)
    print("Project dBmLab — Huawei E3131 Cell Tower Scanner & SMS Dashboard")
    print("=" * 60)
    detected = auto_detect_modem()
    print(f"Auto-detect result: {detected}")
    print("Starting server at http://127.0.0.1:5000")
    print("=" * 60)
    app.run(host="0.0.0.0", port=5000, debug=False)
