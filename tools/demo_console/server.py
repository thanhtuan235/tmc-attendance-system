"""Demo Console – giao diện demo TỪNG BƯỚC cho 6 kịch bản CMP-01 (không phải nút "chạy test").

Console là một "người điều khiển sân khấu" đứng NGOÀI hệ thống:
  • tự bật/tắt/khởi động lại tiến trình Cloud (CMP-03 mini, :8001) và Edge (CMP-01, :8000);
  • sinh QR bằng tools.fake_mobile, phát snapshot bằng tools.fake_cmp02 (giống demo tay);
  • chuyển tiếp lượt quét tới POST /scan thật của Edge.
Không sửa một dòng nào trong edge/ hay cloud/ – mọi kết quả hiển thị là phản hồi thật.

Chạy (thư mục gốc repo, đã kích hoạt .venv, cổng 8000/8001 đang trống):
    python -m tools.demo_console.server
rồi mở http://127.0.0.1:8002
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from tools import fake_cmp02, fake_mobile

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
EDGE = "http://127.0.0.1:8000"
CLOUD = "http://127.0.0.1:8001"
# Cửa sổ tuổi QR khi DEMO: mặc định Edge là 30 s (Bảng 3.5). Thao tác môi trường trên Windows
# (khởi động lại Edge, bấm chuyển bước) có thể vượt 30 s, khiến KB5 ra QR_EXPIRED thay vì REPLAY.
# Console chỉ nới tham số này qua biến môi trường TMC_QR_WINDOW_PAST_SEC – không sửa mã Edge.
# Đặt DEMO_QR_WINDOW_SEC=30 trước khi chạy để dùng đúng giá trị thiết kế.
QR_WINDOW = os.environ.get("DEMO_QR_WINDOW_SEC", "180")
EMPLOYEES = {"device_001": "emp_001", "device_002": "emp_002"}


class Proc:
    """Chạy Cloud/Edge NGAY TRONG tiến trình console (uvicorn.Server ở luồng riêng).

    Bật/tắt/khởi động lại chỉ còn ~0,1–0,5 s vì không phải nạp lại Python + FastAPI +
    cryptography như khi mở tiến trình mới. "Khởi động lại Edge" vẫn dựng lại TOÀN BỘ
    đối tượng qua build_app(): ReplayGuard trong RAM mất, StartupRecovery chạy lại trên
    edge_tx.db – đúng ngữ nghĩa Edge sập rồi lên lại của KB5.
    """

    def __init__(self, name: str, factory, port: int, health_url: str):
        self.name, self.factory, self.port, self.health_url = name, factory, port, health_url
        self.server: Optional[uvicorn.Server] = None
        self.thread: Optional[threading.Thread] = None

    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self) -> None:
        if self.running():
            return
        try:
            app = self.factory()
        except Exception as exc:  # thiếu khóa, snapshot hỏng…
            raise HTTPException(500, f"{self.name} không dựng được: {exc}")
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port,
                                                    log_level="warning", lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, name=self.name, daemon=True)
        self.thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            if self.server.started:
                return
            if not self.thread.is_alive():
                raise HTTPException(500, f"{self.name} không mở được cổng {self.port} (cổng đang bận?)")
            time.sleep(0.05)
        raise HTTPException(500, f"{self.name} không lên sau 10 giây")

    def stop(self) -> None:
        if self.running():
            self.server.should_exit = True
            self.thread.join(5)
        self.server = self.thread = None


def _edge_factory():
    os.environ.update(TMC_SYNC_INTERVAL_SEC="1", TMC_CLOUD_EVENTS_URL=f"{CLOUD}/events",
                      TMC_QR_WINDOW_PAST_SEC=QR_WINDOW)
    from edge.cmp01_kiosk_control.main import build_app
    return build_app()


def _cloud_factory():
    from cloud.cmp03_attendance_mini.main import create_app
    return create_app(ROOT / "cmp03_events.db")


cloud = Proc("cloud", _cloud_factory, 8001, f"{CLOUD}/events/count")
edge = Proc("edge", _edge_factory, 8000, f"{EDGE}/health")
lock = threading.Lock()
state = {"snapshot_version": 0, "qr_counter": 0}


def publish_snapshot(revoke: list[str], hours_ago: float, devices: list[str]) -> dict:
    state["snapshot_version"] += 1
    issued = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).replace(microsecond=0)
    argv = []
    for did in devices:
        argv += ["--device", did, EMPLOYEES[did]]
    argv += ["--version", str(state["snapshot_version"]), "--issued-at", issued.isoformat()]
    for did in revoke:
        argv += ["--revoke-device", did]
    cwd = os.getcwd()
    os.chdir(ROOT)
    try:
        if fake_cmp02.main(argv) != 0:
            raise HTTPException(500, "fake_cmp02 lỗi")
    finally:
        os.chdir(cwd)
    return {"version": state["snapshot_version"], "issued_at": issued.isoformat(), "revoked": revoke}


def reload_edge() -> dict:
    return httpx.post(f"{EDGE}/admin/snapshot/reload", timeout=3).json()


app = FastAPI(title="TMC Demo Console")
http = httpx.Client(timeout=0.5)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(HERE / "index.html")


@app.post("/api/reset")
def reset() -> dict:
    """Bước 'Chuẩn bị' của demo tay: xóa runtime, tạo khóa thiết bị, snapshot v1, bật Cloud + Edge."""
    with lock:
        edge.stop()
        cloud.stop()
        for p in ["runtime-files", "tools/devices"]:
            shutil.rmtree(ROOT / p, ignore_errors=True)
        for f in ["snapshot.json", "cmp03_events.db"]:
            (ROOT / f).unlink(missing_ok=True)
        for did in EMPLOYEES:
            fake_mobile.load_or_create_private_key(did)
        state.update(snapshot_version=0, qr_counter=0)
        snap = publish_snapshot([], 0, list(EMPLOYEES))
        cloud.start()
        edge.start()
        return {"ok": True, "snapshot": snap}


class QrIn(BaseModel):
    did: str = "device_001"
    tamper: bool = False


@app.post("/api/qr")
def make_qr(body: QrIn) -> dict:
    if body.did not in EMPLOYEES:
        raise HTTPException(400, "did không hợp lệ")
    qr, payload = fake_mobile.generate_qr(body.did, tamper_sig=body.tamper)
    state["qr_counter"] += 1
    return {"label": f"QR#{state['qr_counter']}", "qr": qr, "did": body.did, "seq": payload["seq"],
            "iat": payload["iat"], "tampered": body.tamper}


class ScanIn(BaseModel):
    qr: str
    direction: str = "IN"
    station_id: str = "BD-01"


@app.post("/api/scan")
def scan(body: ScanIn) -> dict:
    if not edge.running():
        raise HTTPException(503, "Edge đang tắt")
    t0 = time.perf_counter()
    try:
        r = httpx.post(f"{EDGE}/scan", json={"station_id": body.station_id, "gate_id": "G1",
                                              "direction": body.direction, "qr": body.qr}, timeout=5)
    except httpx.HTTPError:
        raise HTTPException(503, "Edge không phản hồi (đang tắt/khởi động lại?)")
    out = r.json()
    out["latency_ms"] = round((time.perf_counter() - t0) * 1000)
    return out


@app.get("/api/state")
def get_state() -> dict:
    """Chỉ gọi HTTP tới tiến trình ĐANG chạy, một client dùng chung, timeout ngắn.

    Trên Windows, kết nối tới cổng đã đóng không bị từ chối ngay mà treo tới hết timeout
    (TCP thử lại SYN), nên tuyệt đối không gọi Cloud/Edge khi biết chúng đang tắt.
    """
    s: dict = {"qr_window_sec": int(QR_WINDOW), "edge_up": edge.running(), "cloud_up": cloud.running(),
               "snapshot_version": state["snapshot_version"], "cloud_count": None}
    if edge.running():
        try:
            st = http.get(f"{EDGE}/status").json()
            s.update(pending=st["pending_sync"], cloud_failures=st["cloud_consecutive_failures"])
            s["gate_mode"] = http.get(f"{EDGE}/admin/turnstile-mode").json()["mode"]
            snap = http.get(f"{EDGE}/admin/snapshot")
            if snap.status_code == 200:
                j = snap.json()
                s["snapshot"] = {"version": j["version"], "issued_at": j["issued_at"], "devices": j["devices"]}
        except (httpx.HTTPError, KeyError):
            pass
    if cloud.running():
        try:
            s["cloud_count"] = http.get(f"{CLOUD}/events/count").json()["count"]
        except httpx.HTTPError:
            pass
    return s


@app.post("/api/{target}/{action}")
def control(target: str, action: str) -> dict:
    procs = {"cloud": cloud, "edge": edge}
    if target not in procs or action not in {"start", "stop", "restart"}:
        raise HTTPException(404)
    with lock:
        p = procs[target]
        if action in {"stop", "restart"}:
            p.stop()
        if action == "restart":
            # sàn replay tính theo giây nguyên: QR sinh cùng giây với lúc Edge lên lại sẽ lọt.
            time.sleep(max(0.0, 1.05 - (time.time() % 1)))
        if action in {"start", "restart"}:
            p.start()
    return {"target": target, "running": p.running()}


class SnapIn(BaseModel):
    revoke: list[str] = []
    hours_ago: float = 0
    devices: list[str] = list(EMPLOYEES)


@app.post("/api/snapshot")
def snapshot(body: SnapIn) -> dict:
    snap = publish_snapshot(body.revoke, body.hours_ago, body.devices)
    snap["reload"] = reload_edge()
    return snap


class GateIn(BaseModel):
    mode: str


@app.put("/api/gate")
def gate(body: GateIn) -> dict:
    return httpx.put(f"{EDGE}/admin/turnstile-mode", json={"mode": body.mode}, timeout=2).json()


@app.on_event("shutdown")
def _shutdown() -> None:
    edge.stop()
    cloud.stop()


if __name__ == "__main__":
    os.chdir(ROOT)
    print("Demo Console: http://127.0.0.1:8002")
    uvicorn.run(app, host="127.0.0.1", port=8002)
