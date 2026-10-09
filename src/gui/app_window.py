import sys
import time
import threading
import urllib.request
import uvicorn
import webview
from src.config import DEFAULT_PORT, DEFAULT_HOST
from src.api.server import app

from pathlib import Path

def start_server():
    uvicorn.run(app, host=DEFAULT_HOST, port=DEFAULT_PORT, log_level="warning")

def wait_for_server(host: str, port: int, max_retries: int = 100, delay: float = 0.1) -> bool:
    """
    Polls /api/health until FastAPI/Uvicorn is fully started and ready to serve requests.
    Prevents WebView2 from displaying ERR_CONNECTION_REFUSED on startup.
    """
    url = f"http://{host}:{port}/api/health"
    for _ in range(max_retries):
        try:
            with urllib.request.urlopen(url, timeout=0.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(delay)
    return False

def run_app():
    # Set Windows AppUserModelID for taskbar icon grouping
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("focuslooplabs.studio.pro")
    except Exception:
        pass

    # Start API server in background thread
    server_thread = threading.Thread(target=start_server, daemon=True)
    server_thread.start()
    
    # Wait until Uvicorn server is actively accepting connections
    ready = wait_for_server(DEFAULT_HOST, DEFAULT_PORT)
    if not ready:
        print("[WARNING] Focusloop API server took longer than expected to report ready.")

    # Resolve application icon path for native Windows window & taskbar
    base_dir = Path(__file__).resolve().parent.parent.parent
    icon_path = base_dir / "ui" / "icons" / "app_icon.ico"
    if not icon_path.exists():
        icon_path = base_dir / "FocusloopLabs.ico"

    # Launch PyWebView native Windows desktop window
    url = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"
    window = webview.create_window(
        title="Focusloop Studio — Studio Assistant & Media Manager",
        url=url,
        width=1400,
        height=900,
        min_size=(1050, 720),
        background_color="#0b0f19",
        text_select=True
    )
    webview.start(icon=str(icon_path) if icon_path.exists() else None, debug=False)

if __name__ == "__main__":
    run_app()
