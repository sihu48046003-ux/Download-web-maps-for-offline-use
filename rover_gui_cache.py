
import http.server, socketserver, tempfile, re, urllib.parse, json
from concurrent.futures import ThreadPoolExecutor
from PySide6.QtWidgets import QDialog, QDoubleSpinBox, QSpinBox, QProgressBar
from PySide6.QtCore import QUrl, QThread
import sys
import time
import socket
import threading
import os
import math
import urllib.request

from PySide6.QtWidgets import (
    QApplication, QWidget, QPushButton, QLabel,
    QTextEdit, QGridLayout, QVBoxLayout, QHBoxLayout,
    QLineEdit
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtCore import Signal, QObject, Qt

# =====================
# 오프라인 지도 / 타일 캐시
# ==========================================================
TILE_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tile_cache")
TILE_URL = "https://mt1.google.com/vt/lyrs=s&x={x}&y={y}&z={z}"
TILE_SERVER_PORT = 8765
DEFAULT_LAT = 0.000000
DEFAULT_LON = 0.000000

LEAFLET_DIR = os.path.join(TILE_CACHE_DIR, "assets")
LEAFLET_JS = os.path.join(LEAFLET_DIR, "leaflet.js")
LEAFLET_CSS = os.path.join(LEAFLET_DIR, "leaflet.css")
LEAFLET_JS_URL = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
LEAFLET_CSS_URL = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"

os.makedirs(TILE_CACHE_DIR, exist_ok=True)


def ensure_leaflet_assets():
    """캐시가 비었거나 깨진 Leaflet 파일을 다시 받는다."""
    os.makedirs(LEAFLET_DIR, exist_ok=True)
    ok = True
    for path, url, minimum in ((LEAFLET_JS, LEAFLET_JS_URL, 10000),
                               (LEAFLET_CSS, LEAFLET_CSS_URL, 1000)):
        if os.path.isfile(path) and os.path.getsize(path) >= minimum:
            continue
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = resp.read()
            if len(data) < minimum:
                raise ValueError("받은 파일 크기가 비정상적입니다")
            atomic_write(path, data)
        except Exception as e:
            ok = False
            print(f"[MAP] Leaflet 리소스 다운로드 실패 ({os.path.basename(path)}): {e}")
    return ok


def atomic_write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tile_", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def valid_png(data):
    # 구글 위성 타일은 URL 확장자가 PNG여도 실제 데이터는 JPEG일 수 있다.
    return len(data) > 100 and (data.startswith(b"\x89PNG\r\n\x1a\n")
                                or data.startswith(b"\xff\xd8\xff")
                                or data.startswith(b"RIFF") and data[8:12] == b"WEBP")


def tile_mime(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF"):
        return "image/webp"
    return "image/png"


def start_tile_server():
    """로컬 캐시를 우선 사용하고 없는 타일은 요청 시 다운로드하여 저장한다."""
    global TILE_SERVER_PORT

    class ReusableTCPServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    class TileHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=TILE_CACHE_DIR, **kwargs)

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            match = re.fullmatch(r"/(\d{1,2})/(\d+)/(\d+)\.png", path)
            if not match:
                if path in ("/assets/leaflet.css", "/assets/leaflet.js"):
                    return super().do_GET()
                return self.send_error(404)
            z, x, y = map(int, match.groups())
            if not (1 <= z <= 22 and 0 <= x < (1 << z) and 0 <= y < (1 << z)):
                self.send_error(404)
                return
            tile_path = get_tile_path(z, x, y)
            data = None
            if os.path.isfile(tile_path):
                try:
                    with open(tile_path, "rb") as f:
                        candidate = f.read()
                    if valid_png(candidate):
                        data = candidate
                except OSError:
                    pass
            if data is None:
                data = fetch_tile_bytes(z, x, y)
                if data is not None:
                    try:
                        atomic_write(tile_path, data)
                    except OSError as exc:
                        print(f"[MAP] 타일 저장 실패: {exc}")
            if data is None:
                self.send_error(404, "Offline tile unavailable")
                return
            self.send_response(200)
            self.send_header("Content-Type", tile_mime(data))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    # 고정 8765 포트가 이미 점유된 경우 자동으로 다른 포트를 선택한다.
    try:
        httpd = ReusableTCPServer(("127.0.0.1", TILE_SERVER_PORT), TileHandler)
    except OSError:
        httpd = ReusableTCPServer(("127.0.0.1", 0), TileHandler)
    TILE_SERVER_PORT = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f"[*] Tile server: http://127.0.0.1:{TILE_SERVER_PORT}")
    return httpd


def deg2tile(lat, lon, zoom):
    lat = max(min(float(lat), 85.05112878), -85.05112878)
    lat_r = math.radians(lat)
    n = 2 ** zoom
    x = int((float(lon) + 180.0) / 360.0 * n)
    y = int((1.0 - math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi) / 2.0 * n)
    return min(n-1,max(0,x)), min(n-1,max(0,y))


def get_tile_path(z, x, y):
    return os.path.join(TILE_CACHE_DIR, str(z), str(x), str(y) + ".png")


def fetch_tile_bytes(z, x, y):
    try:
        req = urllib.request.Request(
            TILE_URL.format(x=x, y=y, z=z),
            headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = resp.read()
        return data if valid_png(data) else None
    except Exception:
        return None


def download_tile(z, x, y):
    if not (1 <= z <= 22 and 0 <= x < (1 << z) and 0 <= y < (1 << z)):
        return False
    path = get_tile_path(z, x, y)
    if os.path.isfile(path):
        try:
            with open(path, "rb") as f:
                if valid_png(f.read()):
                    return True
        except OSError:
            pass
    data = fetch_tile_bytes(z, x, y)
    if data is None:
        return False
    try:
        atomic_write(path, data)
        return True
    except OSError:
        return False


class TileDownloadWorker(QObject):
    progress = Signal(int, int, str)
    finished = Signal(int, int, str)

    def __init__(self, lat, lon, radius, zooms):
        super().__init__()
        self.lat = lat
        self.lon = lon
        self.radius = radius
        self.zooms = zooms

    def run(self):
        try:
            self.download()
        except Exception as exc:
            self.finished.emit(0, 0, f"지도 다운로드 오류 · {exc}")

    def download(self):
        assets_ok = ensure_leaflet_assets()
        tasks = []
        for zoom in self.zooms:
            cx, cy = deg2tile(self.lat, self.lon, zoom)
            for dx in range(-self.radius, self.radius + 1):
                for dy in range(-self.radius, self.radius + 1):
                    x, y = cx + dx, cy + dy
                    if 0 <= x < (1 << zoom) and 0 <= y < (1 << zoom):
                        tasks.append((zoom, x, y))

        total = len(tasks)
        done = 0
        saved = 0

        def fetch(args):
            return download_tile(*args)

        with ThreadPoolExecutor(max_workers=8) as executor:
            for ok in executor.map(fetch, tasks):
                done += 1
                if ok:
                    saved += 1
                self.progress.emit(done, total, f"{done}/{total} ({saved}개 저장/확인)")

        self.finished.emit(saved, total, "" if assets_ok else "지도 리소스 다운로드 실패")


class TileCacheDialog(QDialog):
    def __init__(self, parent=None, lat=None, lon=None):
        super().__init__(parent)
        self.setWindowTitle("오프라인 지도 다운로드")
        self.resize(380, 310)
        self.download_ok = False
        self.worker = None
        self.thread = None

        layout = QVBoxLayout(self)

        layout.addWidget(QLabel("중심 위도 (LAT):"))
        self.lat_input = QDoubleSpinBox()
        self.lat_input.setRange(-85.051128, 85.051128)
        self.lat_input.setDecimals(6)
        self.lat_input.setValue(DEFAULT_LAT if lat is None else lat)
        layout.addWidget(self.lat_input)

        layout.addWidget(QLabel("중심 경도 (LON):"))
        self.lon_input = QDoubleSpinBox()
        self.lon_input.setRange(-180, 180)
        self.lon_input.setDecimals(6)
        self.lon_input.setValue(DEFAULT_LON if lon is None else lon)
        layout.addWidget(self.lon_input)

        layout.addWidget(QLabel("반경 (타일 수, 1=3x3 / 3=7x7):"))
        self.radius_input = QSpinBox()
        self.radius_input.setRange(1, 10)
        self.radius_input.setValue(3)
        layout.addWidget(self.radius_input)

        layout.addWidget(QLabel("줌 레벨:"))
        zoom_layout = QHBoxLayout()
        self.zoom_min = QSpinBox()
        self.zoom_min.setRange(1, 22)
        self.zoom_min.setValue(15)
        self.zoom_max = QSpinBox()
        self.zoom_max.setRange(1, 22)
        self.zoom_max.setValue(18)
        zoom_layout.addWidget(self.zoom_min)
        zoom_layout.addWidget(QLabel("~"))
        zoom_layout.addWidget(self.zoom_max)
        layout.addLayout(zoom_layout)

        self.progress_bar = QProgressBar()
        layout.addWidget(self.progress_bar)
        self.status_label = QLabel("준비됨")
        layout.addWidget(self.status_label)

        self.btn_start = QPushButton("다운로드 시작")
        self.btn_start.clicked.connect(self.start_download)
        layout.addWidget(self.btn_start)

        self.btn_close = QPushButton("닫기")
        self.btn_close.clicked.connect(self.accept)
        layout.addWidget(self.btn_close)

    def start_download(self):
        zmin = min(self.zoom_min.value(), self.zoom_max.value())
        zmax = max(self.zoom_min.value(), self.zoom_max.value())
        zooms = list(range(zmin, zmax + 1))
        radius = self.radius_input.value()
        total = (radius * 2 + 1) ** 2 * len(zooms)

        self.progress_bar.setMaximum(total)
        self.progress_bar.setValue(0)
        self.status_label.setText(f"총 {total}개 타일 준비 중...")
        self.btn_start.setEnabled(False)
        self.download_ok = False

        self.worker = TileDownloadWorker(
            self.lat_input.value(), self.lon_input.value(), radius, zooms
        )
        for field in (self.lat_input,self.lon_input,self.zoom_min,self.zoom_max,self.radius_input):
            field.setEnabled(False)
        self.thread = QThread(self)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.progress.connect(self.on_progress)
        self.worker.finished.connect(self.on_finished)
        self.worker.finished.connect(self.thread.quit)
        self.thread.finished.connect(self.download_stopped)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.finished.connect(self.thread.deleteLater)
        self.thread.start()

    def on_progress(self, current, total, msg):
        self.progress_bar.setMaximum(total)
        self.progress_bar.setValue(current)
        self.status_label.setText(msg)

    def on_finished(self, saved, total, error):
        self.download_ok = not error and total > 0 and saved == total
        message = error or (f"지도 타일 {saved}/{total}개 저장·확인 완료" if self.download_ok
                            else f"타일 {saved}/{total}개 저장·확인 · 연결 확인 후 다시 시도하세요.")
        self.status_label.setText(message)
        if hasattr(self.parent(), "append_status"):
            self.parent().append_status("[MAP] " + message)

    def download_stopped(self):
        self.thread = None
        for field in (self.lat_input,self.lon_input,self.zoom_min,self.zoom_max,self.radius_input):
            field.setEnabled(True)
        self.btn_start.setEnabled(True)
        if self.download_ok:
            self.parent().show_cached(self.lat_input.value(),self.lon_input.value(),max(self.zoom_min.value(),self.zoom_max.value()))
        if self.download_ok and self.isVisible():
            self.accept()


def tile_layer_js():
    return f"""
        var OfflineTileLayer = L.TileLayer.extend({{
            createTile: function(coords, done) {{
                var tile = document.createElement('img');
                var localUrl = 'http://127.0.0.1:{TILE_SERVER_PORT}/' + coords.z + '/' + coords.x + '/' + coords.y + '.png';
                var onlineUrl = 'https://mt1.google.com/vt/lyrs=s&x=' + coords.x + '&y=' + coords.y + '&z=' + coords.z;
                tile.onload = function() {{ done(null, tile); }};
                tile.onerror = function() {{
                    tile.onerror = function() {{ done(new Error('tile load failed'), tile); }};
                    tile.src = onlineUrl;
                }};
                tile.src = localUrl;
                return tile;
            }}
        }});
        new OfflineTileLayer('', {{maxZoom: 22, minZoom: 1, attribution: "&copy; Google Maps"}}).addTo(map);
    """

# Pico AP 접속 정보
# =====================
PICO_IP = "192.168.4.1"   # Pico AP의 고정 IP
PICO_PORT = 8080


class TcpSignals(QObject):
    line_received = Signal(str)
    connected = Signal()
    disconnected = Signal()


class RoverGUI(QWidget):
    def __init__(self):
        super().__init__()

        self.setWindowTitle("EXP Rover GUI - WiFi AP Mode")
        self.resize(1200, 750)

        self.lat = None
        self.lon = None
        self.sock = None
        self.connected = False
        self.map_initialized = False

        self.signals = TcpSignals()
        self.signals.line_received.connect(self.handle_line)
        self.signals.connected.connect(self.on_connected)
        self.signals.disconnected.connect(self.on_disconnected)

        self.tile_server = start_tile_server()
        self.cache_dialog = None
        self.view_path = os.path.join(TILE_CACHE_DIR, "last_view.json")
        self.view = (DEFAULT_LAT,DEFAULT_LON,18)
        try:
            with open(self.view_path,encoding="utf-8") as f:
                lat,lon,z = json.load(f)
            if -85.051129 <= float(lat) <= 85.051129 and -180 <= float(lon) <= 180 and 1 <= int(z) <= 22:
                self.view = float(lat),float(lon),int(z)
        except (OSError,TypeError,ValueError,OverflowError):
            pass
        self.init_ui()

    def init_ui(self):
        main_layout = QHBoxLayout()
        control_layout = QVBoxLayout()

        # 타이틀
        title = QLabel("EXP Rover Control")
        title.setStyleSheet("font-size: 24px; font-weight: bold;")

        # 상태 표시
        self.status_label = QLabel("상태: 연결 안 됨")
        self.motor_label = QLabel("모터: -")
        self.gps_label = QLabel("GPS: 대기 중")
        self.time_label = QLabel("시간: -")

        control_layout.addWidget(title)
        control_layout.addWidget(self.status_label)
        control_layout.addWidget(self.motor_label)
        control_layout.addWidget(self.gps_label)
        control_layout.addWidget(self.time_label)

        # TCP 접속 행
        conn_layout = QHBoxLayout()
        self.ip_input = QLineEdit(PICO_IP)
        self.ip_input.setPlaceholderText("Pico IP")
        self.port_input = QLineEdit(str(PICO_PORT))
        self.port_input.setPlaceholderText("Port")
        self.port_input.setFixedWidth(60)
        self.btn_connect = QPushButton("접속")
        self.btn_disconnect = QPushButton("끊기")
        self.btn_connect.clicked.connect(self.do_connect)
        self.btn_disconnect.clicked.connect(self.do_disconnect)
        self.btn_disconnect.setEnabled(False)

        conn_layout.addWidget(QLabel("IP:"))
        conn_layout.addWidget(self.ip_input)
        conn_layout.addWidget(QLabel("Port:"))
        conn_layout.addWidget(self.port_input)
        conn_layout.addWidget(self.btn_connect)
        conn_layout.addWidget(self.btn_disconnect)
        control_layout.addLayout(conn_layout)

        # 방향 버튼 그리드
        grid = QGridLayout()

        btn_forward = QPushButton("전진 ▲")
        btn_backward = QPushButton("▼ 후진")
        btn_left = QPushButton("◀ 좌회전")
        btn_right = QPushButton("우회전 ▶")
        btn_stop = QPushButton("■ 정지")
        btn_gps = QPushButton("GPS 요청")
        btn_status = QPushButton("상태 요청")
        btn_raw = QPushButton("RAW 요청")
        btn_reload_map = QPushButton("지도 새로고침")

        btn_stop.setStyleSheet("background-color: #e74c3c; color: white; font-weight: bold;")
        btn_forward.setStyleSheet("background-color: #2ecc71; color: white;")

        btn_forward.clicked.connect(lambda: self.send_cmd("FORWARD"))
        btn_backward.clicked.connect(lambda: self.send_cmd("BACKWARD"))
        btn_left.clicked.connect(lambda: self.send_cmd("LEFT"))
        btn_right.clicked.connect(lambda: self.send_cmd("RIGHT"))
        btn_stop.clicked.connect(lambda: self.send_cmd("STOP"))
        btn_gps.clicked.connect(lambda: self.send_cmd("GPS"))
        btn_status.clicked.connect(lambda: self.send_cmd("STATUS"))
        btn_raw.clicked.connect(lambda: self.send_cmd("RAW"))
        btn_reload_map.clicked.connect(self.reload_map)
        btn_cache = QPushButton("타일 캐시")
        btn_cache.clicked.connect(self.cache_tiles)

        grid.addWidget(btn_forward, 0, 1)
        grid.addWidget(btn_left, 1, 0)
        grid.addWidget(btn_stop, 1, 1)
        grid.addWidget(btn_right, 1, 2)
        grid.addWidget(btn_backward, 2, 1)
        grid.addWidget(btn_gps, 3, 0)
        grid.addWidget(btn_status, 3, 1)
        grid.addWidget(btn_raw, 3, 2)
        grid.addWidget(btn_reload_map, 4, 1)
        grid.addWidget(btn_cache, 4, 2)

        control_layout.addLayout(grid)

        # 로그
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        control_layout.addWidget(self.log)

        # 지도
        self.map_view = QWebEngineView()
        self.init_map(*self.view)

        main_layout.addLayout(control_layout, 1)
        main_layout.addWidget(self.map_view, 2)

        self.setLayout(main_layout)

    # =====================
    # TCP 연결
    # =====================
    def do_connect(self):
        ip = self.ip_input.text().strip()
        port = int(self.port_input.text().strip())
        self.log.append(f"접속 시도: {ip}:{port}")
        threading.Thread(target=self._connect_thread, args=(ip, port), daemon=True).start()

    def _connect_thread(self, ip, port):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(5)
            s.connect((ip, port))
            s.settimeout(None)
            self.sock = s
            self.connected = True
            self.signals.connected.emit()
            self._recv_loop()
        except Exception as e:
            self.signals.line_received.emit(f"접속 실패: {e}")

    def _recv_loop(self):
        buf = ""
        while self.connected:
            try:
                data = self.sock.recv(1024)
                if not data:
                    break
                buf += data.decode("utf-8", errors="ignore")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    line = line.strip()
                    if line:
                        self.signals.line_received.emit(line)
            except Exception as e:
                self.signals.line_received.emit(f"수신 오류: {e}")
                break

        self.connected = False
        self.sock = None
        self.signals.disconnected.emit()

    def do_disconnect(self):
        self.connected = False
        if self.sock:
            try:
                self.sock.close()
            except:
                pass
            self.sock = None
        self.on_disconnected()

    def on_connected(self):
        self.status_label.setText("상태: WiFi 연결됨 ✅")
        self.btn_connect.setEnabled(False)
        self.btn_disconnect.setEnabled(True)
        self.log.append("✅ Pico에 연결되었습니다.")

    def on_disconnected(self):
        self.status_label.setText("상태: 연결 끊김")
        self.btn_connect.setEnabled(True)
        self.btn_disconnect.setEnabled(False)
        self.log.append("❌ 연결이 끊겼습니다.")

    # =====================
    # 명령 전송
    # =====================
    def send_cmd(self, cmd):
        if not self.sock or not self.connected:
            self.log.append("연결되지 않은 상태입니다.")
            return
        try:
            self.sock.sendall((cmd + "\n").encode("utf-8"))
            self.log.append(f">> {cmd}")
        except Exception as e:
            self.log.append(f"전송 오류: {e}")

    # =====================
    # 수신 데이터 처리
    # =====================
    def handle_line(self, line):
        self.log.append(line)

        if "GOING" in line:
            self.motor_label.setText("모터: " + line.replace("GOING ", ""))

        if line.startswith("MOTOR"):
            self.motor_label.setText(line)

        if line.startswith("LAT"):
            try:
                self.lat = float(line.split(":")[-1].strip())
                self.update_gps_label()
            except Exception as e:
                self.log.append(f"LAT 파싱 실패: {e}")

        if line.startswith("LON"):
            try:
                self.lon = float(line.split(":")[-1].strip())
                self.update_gps_label()
            except Exception as e:
                self.log.append(f"LON 파싱 실패: {e}")

        if line.startswith("KST"):
            self.time_label.setText("시간: " + line.split(":", 1)[1].strip())

        if self.lat is not None and self.lon is not None:
            self.load_map(self.lat, self.lon)

    def update_gps_label(self):
        if self.lat is not None and self.lon is not None:
            self.gps_label.setText(f"GPS: {self.lat:.6f}, {self.lon:.6f}")
        elif self.lat is not None:
            self.gps_label.setText(f"위도: {self.lat:.6f}")
        elif self.lon is not None:
            self.gps_label.setText(f"경도: {self.lon:.6f}")

    def append_status(self, msg):
        self.log.append(msg)

    def reload_map(self):
        if self.lat is not None and self.lon is not None:
            self.init_map(self.lat,self.lon,self.view[2])
        else:
            self.init_map(*self.view)

    def cache_tiles(self):
        if self.cache_dialog is None:
            self.cache_dialog = TileCacheDialog(self,self.lat,self.lon)
        dialog = self.cache_dialog
        if dialog.thread is None:
            has_gps = self.lat is not None and self.lon is not None
            dialog.lat_input.setValue(self.lat if has_gps else self.view[0])
            dialog.lon_input.setValue(self.lon if has_gps else self.view[1])
        dialog.exec()

    def show_cached(self,lat,lon,z):
        self.view = lat,lon,z
        try:
            atomic_write(self.view_path,json.dumps(self.view).encode())
        except OSError as exc:
            self.append_status(f"지도 위치 기록 실패 · {exc}")
        self.init_map(*self.view)

    def closeEvent(self,event):
        if self.cache_dialog and self.cache_dialog.thread is not None:
            self.append_status("지도 다운로드 완료 후 종료해 주세요.")
            event.ignore()
            return
        self.tile_server.shutdown()
        self.tile_server.server_close()
        super().closeEvent(event)

    def init_map(self,lat,lon,zoom=18):
        caption = "EXP Rover" if (lat,lon)==(self.lat,self.lon) else "지도 중심"
        leaflet_css = (f"http://127.0.0.1:{TILE_SERVER_PORT}/assets/leaflet.css"
                       if os.path.isfile(LEAFLET_CSS) and os.path.getsize(LEAFLET_CSS) >= 1000
                       else LEAFLET_CSS_URL)
        leaflet_js = (f"http://127.0.0.1:{TILE_SERVER_PORT}/assets/leaflet.js"
                      if os.path.isfile(LEAFLET_JS) and os.path.getsize(LEAFLET_JS) >= 10000
                      else LEAFLET_JS_URL)
        html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8" />
            <style>
                html, body, #map {{
                    height: 100%;
                    width: 100%;
                    margin: 0;
                    padding: 0;
                }}
            </style>
            <link rel="stylesheet" href="{leaflet_css}" />
            <script src="{leaflet_js}"></script>
        </head>
        <body>
            <div id="map"></div>
            <script>
                var map = L.map('map').setView([{lat}, {lon}], {zoom});

                {tile_layer_js()}

                var marker = L.circleMarker([{lat}, {lon}], {{radius:7, weight:3, color:'white',fillColor:'#1976d2',fillOpacity:1}}).addTo(map);
                marker.bindPopup('{caption}<br>LAT: {lat}<br>LON: {lon}').openPopup();

                function updateMarker(lat, lon) {{
                    marker.setLatLng([lat, lon]);
                    marker.setPopupContent('EXP Rover<br>LAT: ' + lat.toFixed(6) + '<br>LON: ' + lon.toFixed(6));
                    map.panTo([lat, lon]);
                }}
            </script>
        </body>
        </html>
        """
        self.map_view.setHtml(html,QUrl(f"http://127.0.0.1:{TILE_SERVER_PORT}/"))
        self.map_initialized = True

    def load_map(self, lat, lon):
        if not self.map_initialized:
            self.init_map(lat, lon)
        else:
            # 지도 재로드 없이 마커만 JS로 업데이트
            js = f"updateMarker({lat}, {lon});"
            self.map_view.page().runJavaScript(js)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    gui = RoverGUI()
    gui.show()
    sys.exit(app.exec())
