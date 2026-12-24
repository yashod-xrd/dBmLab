import socket
import threading
import time

import webview
from app import app, auto_detect_modem

HOST = "127.0.0.1"
PORT = 5000
URL = f"http://{HOST}:{PORT}"


def is_port_open(host, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def start_server():
    auto_detect_modem()
    app.run(host=HOST, port=PORT, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    if not is_port_open(HOST, PORT):
        t = threading.Thread(target=start_server, daemon=True)
        t.start()
        for _ in range(30):
            if is_port_open(HOST, PORT):
                break
            time.sleep(0.1)

    webview.create_window(
        "Project dBmLab — Huawei E3131 Dashboard",
        URL,
        width=1120,
        height=780,
        min_size=(860, 600),
        background_color="#0b1020",
    )
    webview.start()
