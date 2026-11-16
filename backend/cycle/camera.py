"""
摄像头服务

通过 V4L2 ioctl 过滤真正的视频捕获设备，再用 OpenCV 拍照。
"""

import base64
import fcntl
import glob
import logging
import os
import re
import struct
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import cv2
import numpy as np

from backend.config import CameraConfig, get_config


logger = logging.getLogger(__name__)

# ---- V4L2 constants ----
VIDIOC_QUERYCAP = 0x80685600
VIDIOC_ENUM_FMT = 0xC0405602
VIDIOC_ENUM_FRAMESIZES = 0xC02C564A
VIDIOC_G_CTRL = 0xC008561B
VIDIOC_S_CTRL = 0xC008561C
VIDIOC_QUERYCTRL = 0xC0445624
VIDIOC_QUERYMENU = 0xC02C5625
V4L2_CAP_VIDEO_CAPTURE = 0x00000001
V4L2_CAP_DEVICE_CAPS = 0x80000000
V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
V4L2_FRMSIZE_TYPE_DISCRETE = 1
V4L2_CTRL_TYPE_BOOLEAN = 2
V4L2_CTRL_TYPE_MENU = 3
V4L2_CTRL_TYPE_BUTTON = 4
V4L2_CTRL_FLAG_DISABLED = 0x0001
V4L2_CTRL_FLAG_GRABBED = 0x0002
V4L2_CTRL_FLAG_READ_ONLY = 0x0004
V4L2_CTRL_FLAG_INACTIVE = 0x0010
V4L2_CID_AUTO_WHITE_BALANCE = 0x0098090C
V4L2_CID_DO_WHITE_BALANCE = 0x0098090D
V4L2_CID_AUTOGAIN = 0x00980912
V4L2_CID_EXPOSURE_AUTO = 0x009A0901
V4L2_CID_FOCUS_AUTO = 0x009A090C
V4L2_CID_AUTO_N_PRESET_WHITE_BALANCE = 0x009A0914
V4L2_CID_AUTO_FOCUS_START = 0x009A091C
V4L2_EXPOSURE_AUTO = 0
V4L2_EXPOSURE_APERTURE_PRIORITY = 3
V4L2_EXPOSURE_SHUTTER_PRIORITY = 2
V4L2_WHITE_BALANCE_AUTO = 1


@dataclass(frozen=True)
class CameraIdentity:
    device: str
    name: str
    bus: str


def _check_v4l2_capture(device_path: str) -> tuple[bool, str, str]:
    """
    Open *device_path* and issue VIDIOC_QUERYCAP.

    Returns
        (is_capture_device, card_name, bus_info)

    *bus_info* identifies the physical connection (e.g. ``usb-0000:00:14.0-1``).
    The same physical camera may expose multiple ``/dev/video*`` nodes (raw,
    compressed, metadata); they all share the same *bus_info*.

    Raises OSError on any failure (caller decides how to handle).
    """
    fd = os.open(device_path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        return _v4l2_capture_info(fd)
    finally:
        os.close(fd)


def _v4l2_capture_info(fd: int) -> tuple[bool, str, str]:
    buf = bytearray(104)
    fcntl.ioctl(fd, VIDIOC_QUERYCAP, buf)
    # card and bus_info are 32-byte NUL-padded strings.
    card = buf[16:48].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    bus = buf[48:80].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    capabilities, device_caps = struct.unpack_from("=II", buf, 84)
    if capabilities & V4L2_CAP_DEVICE_CAPS:
        capabilities = device_caps
    return bool(capabilities & V4L2_CAP_VIDEO_CAPTURE), card, bus


def _enable_v4l2_control(fd: int, control: int, kind: int, *values: int) -> bool:
    query = bytearray(68)  # struct v4l2_queryctrl
    struct.pack_into("=I", query, 0, control)
    try:
        fcntl.ioctl(fd, VIDIOC_QUERYCTRL, query)
    except OSError:
        return False
    reported_kind = struct.unpack_from("=I", query, 4)[0]
    minimum, maximum, _, _, flags = struct.unpack_from("=iiiiI", query, 40)
    if reported_kind != kind or flags & (V4L2_CTRL_FLAG_DISABLED | V4L2_CTRL_FLAG_INACTIVE):
        return False

    data = bytearray(struct.pack("=Ii", control, 0))  # struct v4l2_control
    current = None
    if kind != V4L2_CTRL_TYPE_BUTTON:
        try:
            fcntl.ioctl(fd, VIDIOC_G_CTRL, data)
            current = struct.unpack_from("=i", data, 4)[0]
        except OSError:
            pass
    if flags & (V4L2_CTRL_FLAG_GRABBED | V4L2_CTRL_FLAG_READ_ONLY):
        return current in values

    for value in values:
        if not minimum <= value <= maximum:
            continue
        if kind == V4L2_CTRL_TYPE_MENU:
            menu = bytearray(44)  # struct v4l2_querymenu
            struct.pack_into("=II", menu, 0, control, value)
            try:
                fcntl.ioctl(fd, VIDIOC_QUERYMENU, menu)
            except OSError:
                continue  # A driver may omit menu entries inside the advertised range.
        if value == current:
            return True
        struct.pack_into("=Ii", data, 0, control, value)
        try:
            fcntl.ioctl(fd, VIDIOC_S_CTRL, data)
            return True
        except OSError as exc:
            logger.debug("V4L2 control %#x rejected value %d: %s", control, value, exc)
    return False


def _enable_camera_auto_controls(camera: CameraIdentity) -> None:
    """Enable auto modes on the selected node without making them capture requirements."""
    try:
        # V4L2 controls are device-wide. Use a separate handle for controls
        # because OpenCV does not expose its capture file descriptor.
        fd = os.open(camera.device, os.O_RDWR | os.O_NONBLOCK)
        try:
            if _v4l2_capture_info(fd) != (True, camera.name, camera.bus):
                return
            _enable_v4l2_control(
                fd, V4L2_CID_EXPOSURE_AUTO, V4L2_CTRL_TYPE_MENU,
                V4L2_EXPOSURE_AUTO, V4L2_EXPOSURE_APERTURE_PRIORITY, V4L2_EXPOSURE_SHUTTER_PRIORITY,
            )
            white_balance = _enable_v4l2_control(
                fd, V4L2_CID_AUTO_WHITE_BALANCE, V4L2_CTRL_TYPE_BOOLEAN, 1,
            ) or _enable_v4l2_control(
                fd, V4L2_CID_AUTO_N_PRESET_WHITE_BALANCE, V4L2_CTRL_TYPE_MENU, V4L2_WHITE_BALANCE_AUTO,
            )
            if not white_balance:
                _enable_v4l2_control(fd, V4L2_CID_DO_WHITE_BALANCE, V4L2_CTRL_TYPE_BUTTON, 0)
            if not _enable_v4l2_control(fd, V4L2_CID_FOCUS_AUTO, V4L2_CTRL_TYPE_BOOLEAN, 1):
                _enable_v4l2_control(fd, V4L2_CID_AUTO_FOCUS_START, V4L2_CTRL_TYPE_BUTTON, 0)
            _enable_v4l2_control(fd, V4L2_CID_AUTOGAIN, V4L2_CTRL_TYPE_BOOLEAN, 1)
        finally:
            os.close(fd)
    except OSError as exc:
        logger.debug("无法配置 %s 的自动摄像头控制: %s", camera.device, exc)


def _v4l2_modes(device: str) -> list[tuple[int, int, int]]:
    """Read the capture node's discrete (fourcc, width, height) modes."""
    modes = []
    try:
        fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return modes
    try:
        for format_index in range(256):
            fmt = bytearray(64)
            struct.pack_into("=II", fmt, 0, format_index, V4L2_BUF_TYPE_VIDEO_CAPTURE)
            try:
                fcntl.ioctl(fd, VIDIOC_ENUM_FMT, fmt)
            except OSError:
                break
            fourcc = struct.unpack_from("=I", fmt, 44)[0]
            for size_index in range(256):
                size = bytearray(44)
                struct.pack_into("=II", size, 0, size_index, fourcc)
                try:
                    fcntl.ioctl(fd, VIDIOC_ENUM_FRAMESIZES, size)
                except OSError:
                    break
                size_type, width, height = struct.unpack_from("=III", size, 8)
                if size_type != V4L2_FRMSIZE_TYPE_DISCRETE:
                    break
                if width > 0 and height > 0:
                    modes.append((fourcc, width, height))
    finally:
        os.close(fd)
    return modes


def _select_mode(modes: list[tuple[int, int, int]], limit: int, current: int):
    mjpg = cv2.VideoWriter_fourcc(*"MJPG")

    def preference(mode):
        fourcc, width, height = mode
        edge = max(width, height)
        # Largest mode within the requested limit. If all modes are larger,
        # choose the nearest one and resize the actual frame after reading it.
        return edge > limit, abs(edge - limit), -(width * height), fourcc != current, fourcc != mjpg

    return min(modes, key=preference)


def _apply_mode(cap, mode: tuple[int, int, int], *, previous_fourcc: int) -> None:
    fourcc, width, height = mode
    if fourcc != previous_fourcc:
        cap.set(cv2.CAP_PROP_FOURCC, fourcc)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)


class CameraService:
    """摄像头管理与拍照服务"""

    @staticmethod
    def _camera_nodes() -> list[CameraIdentity]:
        devices = []
        for device in glob.glob("/dev/video*"):
            match = re.fullmatch(r"/dev/video(\d+)", device)
            if match:
                devices.append((int(match[1]), device))
        cameras = []
        seen_buses: set[str] = set()
        for _, path in sorted(devices):
            try:
                is_capture, name, bus = _check_v4l2_capture(path)
            except OSError:
                logger.debug("跳过 %s: V4L2 查询失败", path)
                continue
            if not is_capture or (bus and bus in seen_buses):
                continue
            cameras.append(CameraIdentity(path, name, bus))
            if bus:
                seen_buses.add(bus)
        return cameras

    def list_cameras(self) -> list[dict]:
        return [
            {"index": index, "device": camera.device, "name": camera.name}
            for index, camera in enumerate(self._camera_nodes())
        ]

    def bind_indices(self, indices: Iterable[int]) -> dict[int, CameraIdentity | None]:
        cameras = dict(enumerate(self._camera_nodes()))
        return {index: cameras.get(index) for index in indices}

    def capture(
        self,
        indices: list[int],
        *,
        bindings: Mapping[int, CameraIdentity | None] | None = None,
    ) -> list[dict]:
        """Capture using one device and configuration snapshot for the batch."""
        config = get_config()
        cameras = self._camera_nodes()
        requested = dict(enumerate(cameras)) if bindings is None else bindings
        available = set(cameras)
        results = []
        for index in indices:
            camera = requested.get(index)
            if camera is None or camera not in available:
                results.append({"camera_index": index, "error": f"摄像头 {index} 不可用或已变更"})
                continue
            results.append(self._capture_one(index, camera, config.camera, config.model.camera_max_dimension))
        return results

    @staticmethod
    def _capture_one(index: int, camera: CameraIdentity, config: CameraConfig, output_limit: int | None) -> dict:
        builtin = bool(camera.bus) and "usb-" not in camera.bus.lower()
        device_delay = config.builtin_device_open_delay if builtin else config.usb_device_open_delay
        warmup_frames = config.builtin_warmup_frames if builtin else config.usb_warmup_frames
        modes = list(dict.fromkeys(_v4l2_modes(camera.device))) if config.capture_dimension else []
        failed_modes = set()
        error = "读取失败"
        for attempt in range(1, config.max_capture_attempts + 1):
            cap = None
            delay = device_delay * attempt
            selected_mode = None
            try:
                cap = cv2.VideoCapture(camera.device)
                if not cap.isOpened():
                    error = "无法打开"
                    if attempt < config.max_capture_attempts:
                        time.sleep(delay)
                    continue

                if modes:
                    current = (
                        int(cap.get(cv2.CAP_PROP_FOURCC)),
                        round(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                        round(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),
                    )
                    remaining_modes = [mode for mode in modes if mode not in failed_modes]
                    if remaining_modes and (not failed_modes or attempt < config.max_capture_attempts):
                        selected_mode = _select_mode(remaining_modes, config.capture_dimension, current[0])
                        if selected_mode != current:
                            _apply_mode(cap, selected_mode, previous_fourcc=current[0])
                try:
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                except cv2.error:
                    pass

                _enable_camera_auto_controls(camera)
                time.sleep(delay)
                for _ in range(warmup_frames * attempt):
                    cap.grab()

                ok, frame = cap.read()
                if not ok or frame is None or frame.size == 0:
                    error = "读取失败"
                    if selected_mode is not None:
                        failed_modes.add(selected_mode)
                    continue

                brightness = float(np.mean(frame))
                if brightness <= 0 or brightness < config.min_brightness:
                    error = f"画面亮度过低 ({brightness:.1f})"
                    if selected_mode is not None:
                        failed_modes.add(selected_mode)
                    continue

                height, width = frame.shape[:2]
                limit = min((value for value in (config.capture_dimension, output_limit) if value and value > 0), default=max(width, height))
                if max(width, height) > limit:
                    scale = limit / max(width, height)
                    frame = cv2.resize(
                        frame,
                        (max(1, int(width * scale)), max(1, int(height * scale))),
                        interpolation=cv2.INTER_LANCZOS4,
                    )
                success, buffer = cv2.imencode(".jpg", frame)
                if not success:
                    error = "JPEG 编码失败"
                    continue

                image_base64 = base64.b64encode(buffer.tobytes()).decode("ascii")
                logger.info(
                    "摄像头 %d (%s) 采集 %dx%d，输出 %dx%d，亮度 %.1f，第 %d 次",
                    index, camera.device, width, height, frame.shape[1], frame.shape[0], brightness, attempt,
                )
                return {
                    "camera_index": index,
                    "image_base64": f"data:image/jpeg;base64,{image_base64}",
                }
            except (cv2.error, OSError) as exc:
                logger.warning("摄像头 %d (%s) 第 %d 次拍摄失败: %s", index, camera.device, attempt, exc)
                error = str(exc)
                if selected_mode is not None:
                    failed_modes.add(selected_mode)
            finally:
                if cap is not None:
                    cap.release()

        return {"camera_index": index, "error": f"摄像头 {index} {error}"}
