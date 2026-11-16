"""
Tests for backend/cycle/camera.py
"""

import base64
import struct
from dataclasses import replace
from unittest.mock import patch, MagicMock
import cv2
import numpy as np
import pytest

from backend.config import get_config
from backend.cycle import camera
from backend.cycle.camera import CameraService


@pytest.fixture(autouse=True)
def no_real_camera_io(monkeypatch, request):
    if request.node.name != 'test_capture_requests_a_native_mode_and_encodes_its_real_pixels':
        monkeypatch.setattr(camera, '_v4l2_modes', lambda _path: [])
    if request.node.originalname not in {
        'test_capture_enables_supported_camera_modes_before_warmup',
        'test_camera_auto_controls_only_use_buttons_without_continuous_modes',
    }:
        monkeypatch.setattr(camera, '_enable_camera_auto_controls', lambda _device: None)
    monkeypatch.setattr(camera.time, 'sleep', lambda _seconds: None)


def test_querycap_respects_node_capabilities():
    def query(_fd, _request, data):
        struct.pack_into('=II', data, 84, 0x80000001, 0x00800000)

    with patch.object(camera.os, 'open', return_value=2), patch.object(camera.os, 'close'), patch.object(camera.fcntl, 'ioctl', side_effect=query):
        assert not camera._check_v4l2_capture('/dev/video3')[0]


def test_cameras_sort_numerically_and_empty_bus_ids_are_distinct():
    with patch.object(camera.glob, 'glob', return_value=['/dev/video10', '/dev/video2', '/dev/video1']), patch.object(camera, '_check_v4l2_capture', side_effect=lambda path: (True, path, '')):
        assert [item['device'] for item in CameraService().list_cameras()] == ['/dev/video1', '/dev/video2', '/dev/video10']


def test_capture_refuses_a_substituted_bound_camera():
    service = CameraService()
    with patch.object(camera.glob, 'glob', return_value=['/dev/video0']), patch.object(camera, '_check_v4l2_capture', return_value=(True, 'Original', 'usb-a')):
        bindings = service.bind_indices([0])
    with patch.object(camera.glob, 'glob', return_value=['/dev/video0']), patch.object(camera, '_check_v4l2_capture', return_value=(True, 'Replacement', 'usb-b')), patch.object(camera.cv2, 'VideoCapture') as open_capture:
        assert 'error' in service.capture([0], bindings=bindings)[0]
        open_capture.assert_not_called()


def test_capture_requests_a_native_mode_and_encodes_its_real_pixels():
    def camera_ioctl(_fd, request, data):
        index = struct.unpack_from('=I', data)[0]
        if request == 0xC0405602 and index == 0:
            struct.pack_into('=I', data, 44, cv2.VideoWriter_fourcc(*'MJPG'))
        elif request == 0xC02C564A and index < 2:
            width, height = [(1920, 1080), (640, 480)][index]
            struct.pack_into('=III', data, 8, 1, width, height)
        else:
            raise OSError(22, 'No more modes')

    def fake_read():
        return True, np.full((dimensions[1], dimensions[0], 3), 128, dtype=np.uint8)

    def set_property(prop, value):
        if prop == cv2.CAP_PROP_FRAME_WIDTH:
            dimensions[0] = value
        if prop == cv2.CAP_PROP_FRAME_HEIGHT:
            dimensions[1] = value
        return True

    service = CameraService()
    cap = MagicMock()
    cap.get.side_effect = lambda prop: {cv2.CAP_PROP_FRAME_WIDTH: dimensions[0], cv2.CAP_PROP_FRAME_HEIGHT: dimensions[1], cv2.CAP_PROP_FOURCC: cv2.VideoWriter_fourcc(*'MJPG')}[prop]
    cap.set.side_effect = set_property
    cap.read.side_effect = fake_read
    dimensions = [640, 480]
    with patch.object(camera.glob, 'glob', return_value=['/dev/video0']), patch.object(camera, '_check_v4l2_capture', return_value=(True, 'Camera', 'usb-0000:a')), patch.object(camera.os, 'open', return_value=2), patch.object(camera.os, 'close'), patch.object(camera.fcntl, 'ioctl', side_effect=camera_ioctl), patch.object(camera.cv2, 'VideoCapture', return_value=cap), patch.object(camera.time, 'sleep'):
        result = service.capture([0])[0]
    im = cv2.imdecode(np.frombuffer(base64.b64decode(result['image_base64'].split(',')[1]), dtype=np.uint8), cv2.IMREAD_COLOR)
    assert dimensions == [1920, 1080]
    assert im.shape == (900, 1600, 3)
    assert cap.grab.call_count == 2
    cap.release.assert_called_once()


def test_capture_tries_another_native_format_after_a_black_preferred_frame():
    yuyv = cv2.VideoWriter_fourcc(*'YUYV')
    mjpg = cv2.VideoWriter_fourcc(*'MJPG')
    captures = []

    def open_camera(_path):
        props = {cv2.CAP_PROP_FOURCC: yuyv, cv2.CAP_PROP_FRAME_WIDTH: 640, cv2.CAP_PROP_FRAME_HEIGHT: 480}
        cap = MagicMock()
        cap.get.side_effect = props.__getitem__
        cap.set.side_effect = lambda prop, value: props.update({prop: value}) or True
        cap.read.side_effect = lambda: (True, np.full((720, 1280, 3), 128 if props[cv2.CAP_PROP_FOURCC] == mjpg else 0, dtype=np.uint8))
        captures.append(props)
        return cap

    config = get_config().camera
    device = camera.CameraIdentity('/dev/video0', 'Camera', 'usb-1')
    with (
        patch.object(camera, '_v4l2_modes', return_value=[(yuyv, 1280, 720), (mjpg, 1280, 720)]),
        patch.object(camera, '_enable_camera_auto_controls') as enable_controls,
        patch.object(cv2, 'VideoCapture', side_effect=open_camera),
    ):
        result = CameraService._capture_one(0, device, config, 1600)
    assert 'image_base64' in result
    assert [props[cv2.CAP_PROP_FOURCC] for props in captures] == [yuyv, mjpg]
    assert enable_controls.call_count == 2
    enable_controls.assert_called_with(device)


@pytest.mark.parametrize('exposure_menu,focus_flags,rejected,expected', [
    ({0, 1, 3}, 0, set(), {0x009A0901: 0, 0x0098090C: 1, 0x009A090C: 1}),
    ({1, 3}, 0x0004, set(), {0x009A0901: 3, 0x0098090C: 1}),
    ({0, 1, 3}, 0, {(0x009A0901, 0)}, {0x009A0901: 3, 0x0098090C: 1, 0x009A090C: 1}),
    ({1}, 0, {(0x0098090C, 1)}, {0x009A090C: 1}),
])
def test_capture_enables_supported_camera_modes_before_warmup(
    monkeypatch, exposure_menu, focus_flags, rejected, expected,
):
    device = camera.CameraIdentity('/dev/video0', 'Camera', 'usb-1')
    fourcc = cv2.VideoWriter_fourcc(*'MJPG')
    events = []
    applied = {}
    control_types = {0x009A0901: (3, 3, 0), 0x0098090C: (2, 1, 0), 0x009A090C: (2, 1, focus_flags)}

    def ioctl(_fd, request, data):
        if request == 0x80685600:
            data[16:23] = b'Camera\0'
            data[48:54] = b'usb-1\0'
            struct.pack_into('=I', data, 84, 1)
            return
        control = struct.unpack_from('=I', data)[0]
        if request == 0xC0445624 and control in control_types:
            kind, maximum, flags = control_types[control]
            struct.pack_into('=I', data, 4, kind)
            struct.pack_into('=ii', data, 40, 0, maximum)
            struct.pack_into('=I', data, 56, flags)
            events.append(('query', control))
        elif request == 0xC02C5625 and struct.unpack_from('=I', data, 4)[0] in exposure_menu:
            assert control == 0x009A0901
        elif request == 0xC008561B:
            struct.pack_into('=i', data, 4, int(control == 0x009A0901))
        elif request == 0xC008561C:
            events.append(('apply', control))
            value = struct.unpack_from('=i', data, 4)[0]
            if (control, value) in rejected:
                raise OSError(5, 'Camera rejected the setting')
            applied[control] = value
        else:
            raise OSError(22, 'Unsupported control or menu value')

    cap = MagicMock()
    cap.get.side_effect = {cv2.CAP_PROP_FOURCC: fourcc, cv2.CAP_PROP_FRAME_WIDTH: 640, cv2.CAP_PROP_FRAME_HEIGHT: 480}.__getitem__
    cap.set.side_effect = lambda prop, value: events.append(('configure', prop)) or True
    cap.grab.side_effect = lambda: events.append(('warmup', None)) or True
    cap.read.return_value = (True, np.full((720, 1280, 3), 128, dtype=np.uint8))
    monkeypatch.setattr(camera, '_v4l2_modes', lambda _path: [(fourcc, 1280, 720)])
    monkeypatch.setattr(camera.cv2, 'VideoCapture', lambda _path: cap)
    with (
        patch.object(camera.os, 'open', return_value=9) as open_control,
        patch.object(camera.os, 'close') as close_control,
        patch.object(camera.fcntl, 'ioctl', side_effect=ioctl),
    ):
        result = CameraService._capture_one(0, device, get_config().camera, 1600)

    assert 'image_base64' in result
    assert applied == expected
    assert events.index(('configure', cv2.CAP_PROP_FRAME_HEIGHT)) < events.index(('query', 0x009A0901))
    assert all(index < events.index(('warmup', None)) for index, (event, _) in enumerate(events) if event == 'apply')
    open_control.assert_called_once_with(device.device, camera.os.O_RDWR | camera.os.O_NONBLOCK)
    close_control.assert_called_once_with(9)
    cap.release.assert_called_once()


@pytest.mark.parametrize('continuous_flags, expected', [
    (None, {0x0098090D: 0, 0x009A091C: 0}),
    (0x0004, {}),  # A read-only continuous mode that is already enabled.
])
def test_camera_auto_controls_only_use_buttons_without_continuous_modes(continuous_flags, expected):
    device = camera.CameraIdentity('/dev/video0', 'Camera', 'usb-1')
    buttons = {0x0098090D, 0x009A091C}
    continuous = {0x0098090C, 0x009A090C}
    applied = {}

    def ioctl(_fd, request, data):
        control = struct.unpack_from('=I', data)[0]
        if request == 0xC0445624:
            if control in buttons:
                kind, maximum, flags = 4, 0, 0x0240
            elif control in continuous and continuous_flags is not None:
                kind, maximum, flags = 2, 1, continuous_flags
            else:
                raise OSError(22, 'Unsupported control')
            struct.pack_into('=I', data, 4, kind)
            struct.pack_into('=ii', data, 40, 0, maximum)
            struct.pack_into('=I', data, 56, flags)
        elif request == 0xC008561B:
            assert control not in buttons
            struct.pack_into('=i', data, 4, 1)
        elif request == 0xC008561C:
            applied[control] = struct.unpack_from('=i', data, 4)[0]
        else:
            raise AssertionError(f'unexpected ioctl: {request:#x}')

    with (
        patch.object(camera.os, 'open', return_value=9),
        patch.object(camera.os, 'close'),
        patch.object(camera, '_v4l2_capture_info', return_value=(True, device.name, device.bus)),
        patch.object(camera.fcntl, 'ioctl', side_effect=ioctl),
    ):
        camera._enable_camera_auto_controls(device)

    assert applied == expected


# ---------------------------------------------------------------------------
# New: V4L2 filtering tests
# ---------------------------------------------------------------------------


class TestListCamerasV4L2:
    """测试 V4L2 能力过滤"""

    @patch("backend.cycle.camera.glob.glob")
    @patch("backend.cycle.camera._check_v4l2_capture")
    def test_filters_non_capture_devices(self, mock_check, mock_glob):
        """mock 4 devices, only 2 have VIDEO_CAPTURE → only 2 returned"""
        mock_glob.return_value = [
            "/dev/video0",
            "/dev/video1",
            "/dev/video2",
            "/dev/video3",
        ]
        mock_check.side_effect = [
            (True, "Camera A", "usb-0000:00:14.0-1"),  # video0 – capture
            (False, "Metadata", "usb-0000:00:14.0-1"),  # video1 – not capture
            (True, "Camera B", "usb-0000:00:14.0-2"),  # video2 – capture
            (False, "Metadata", "usb-0000:00:14.0-2"),  # video3 – not capture
        ]

        service = CameraService()
        cameras = service.list_cameras()

        assert len(cameras) == 2
        assert cameras[0] == {"index": 0, "device": "/dev/video0", "name": "Camera A"}
        assert cameras[1] == {"index": 1, "device": "/dev/video2", "name": "Camera B"}

    @patch("backend.cycle.camera.glob.glob")
    @patch("backend.cycle.camera._check_v4l2_capture")
    def test_handles_ioctl_failure(self, mock_check, mock_glob):
        """When _check_v4l2_capture raises OSError, device is skipped → empty list"""
        mock_glob.return_value = ["/dev/video0"]
        mock_check.side_effect = OSError("Permission denied")

        service = CameraService()
        cameras = service.list_cameras()

        assert cameras == []

    @patch("backend.cycle.camera.glob.glob")
    @patch("backend.cycle.camera._check_v4l2_capture")
    def test_reindexes_cameras(self, mock_check, mock_glob):
        """/dev/video0,2,4 all capture-capable → indices are 0,1,2"""
        mock_glob.return_value = ["/dev/video0", "/dev/video2", "/dev/video4"]
        mock_check.side_effect = [
            (True, "Cam0", "usb-0000:00:14.0-1"),
            (True, "Cam2", "usb-0000:00:14.0-2"),
            (True, "Cam4", "usb-0000:00:14.0-3"),
        ]

        service = CameraService()
        cameras = service.list_cameras()

        assert len(cameras) == 3
        assert [c["index"] for c in cameras] == [0, 1, 2]
        assert [c["device"] for c in cameras] == [
            "/dev/video0",
            "/dev/video2",
            "/dev/video4",
        ]
        assert [c["name"] for c in cameras] == ["Cam0", "Cam2", "Cam4"]

    @patch("backend.cycle.camera.glob.glob")
    @patch("backend.cycle.camera._check_v4l2_capture")
    def test_deduplicates_by_bus_info(self, mock_check, mock_glob):
        """Same bus_info → same physical camera; only first node is kept."""
        mock_glob.return_value = [
            "/dev/video0",
            "/dev/video1",
            "/dev/video2",
            "/dev/video3",
        ]
        mock_check.side_effect = [
            (True, "Camera A", "usb-0000:00:14.0-1"),  # video0 – cam A raw
            (
                True,
                "Camera A",
                "usb-0000:00:14.0-1",
            ),  # video1 – cam A compressed (dup!)
            (True, "Camera B", "usb-0000:00:14.0-2"),  # video2 – cam B raw
            (
                True,
                "Camera B",
                "usb-0000:00:14.0-2",
            ),  # video3 – cam B compressed (dup!)
        ]

        service = CameraService()
        cameras = service.list_cameras()

        assert len(cameras) == 2
        assert cameras[0] == {"index": 0, "device": "/dev/video0", "name": "Camera A"}
        assert cameras[1] == {"index": 1, "device": "/dev/video2", "name": "Camera B"}


# ---------------------------------------------------------------------------
# Updated: existing list_cameras tests (mock _check_v4l2_capture)
# ---------------------------------------------------------------------------


class TestListCameras:
    """测试摄像头枚举"""

    @patch("backend.cycle.camera.glob.glob")
    @patch("backend.cycle.camera._check_v4l2_capture")
    def test_list_cameras_found(self, mock_check, mock_glob):
        mock_glob.return_value = ["/dev/video0", "/dev/video1"]
        mock_check.side_effect = [
            (True, "Camera 0", "usb-0000:00:14.0-1"),
            (True, "Camera 1", "usb-0000:00:14.0-2"),
        ]
        service = CameraService()
        cameras = service.list_cameras()
        assert len(cameras) == 2
        assert cameras[0]["index"] == 0
        assert cameras[1]["index"] == 1

    @patch("backend.cycle.camera.glob.glob")
    @patch("backend.cycle.camera._check_v4l2_capture")
    def test_list_cameras_empty(self, mock_check, mock_glob):
        mock_glob.return_value = []
        service = CameraService()
        cameras = service.list_cameras()
        assert cameras == []

    @patch("backend.cycle.camera.glob.glob")
    @patch("backend.cycle.camera._check_v4l2_capture")
    def test_list_cameras_filters_non_numeric(self, mock_check, mock_glob):
        mock_glob.return_value = ["/dev/video0", "/dev/video1", "/dev/videoX"]
        mock_check.side_effect = [
            (True, "Cam0", "usb-0000:00:14.0-1"),
            (True, "Cam1", "usb-0000:00:14.0-2"),
            # videoX is filtered by regex before _check_v4l2_capture is called
        ]
        service = CameraService()
        cameras = service.list_cameras()
        assert len(cameras) == 2


# ---------------------------------------------------------------------------
# Capture tests
# ---------------------------------------------------------------------------


class TestCapture:
    """测试摄像头拍照"""

    @patch("backend.cycle.camera.cv2")
    @patch.object(CameraService, "_camera_nodes", return_value=[camera.CameraIdentity("/dev/video0", "Camera", "usb-0000:a")])
    def test_capture_single(self, mock_nodes, mock_cv2):
        mock_cap = MagicMock()
        mock_cap.isOpened.return_value = True
        # 使用亮度足够的帧（> MIN_BRIGHTNESS=10.0），避免触发重试
        fake_frame = np.ones((100, 100, 3), dtype=np.uint8) * 128
        mock_cap.read.return_value = (True, fake_frame)
        mock_cv2.VideoCapture.return_value = mock_cap
        mock_cv2.imencode.return_value = (True, np.array([0xFF, 0xD8], dtype=np.uint8))

        service = CameraService()
        results = service.capture([0])

        assert len(results) == 1
        assert "image_base64" in results[0]
        assert results[0]["camera_index"] == 0
        mock_cv2.VideoCapture.assert_called_with("/dev/video0")
        mock_cap.release.assert_called_once()

    @patch("backend.cycle.camera.cv2")
    @patch.object(CameraService, "_camera_nodes", return_value=[camera.CameraIdentity("/dev/video0", "Camera", "usb-0000:a")])
    def test_capture_multiple(self, mock_nodes, mock_cv2):
        mock_cap = MagicMock()
        mock_cap.isOpened.return_value = True
        fake_frame = np.zeros((100, 100, 3), dtype=np.uint8)
        mock_cap.read.return_value = (True, fake_frame)
        mock_cv2.VideoCapture.return_value = mock_cap
        mock_cv2.imencode.return_value = (True, np.array([0xFF, 0xD8], dtype=np.uint8))

        service = CameraService()
        results = service.capture([0, 1])
        assert len(results) == 2

    @patch("backend.cycle.camera.cv2")
    @patch.object(CameraService, "_camera_nodes", return_value=[camera.CameraIdentity("/dev/video0", "Camera", "usb-0000:a")])
    def test_capture_failed_open(self, mock_nodes, mock_cv2):
        mock_cap = MagicMock()
        mock_cap.isOpened.return_value = False
        mock_cv2.VideoCapture.return_value = mock_cap

        service = CameraService()
        results = service.capture([0])
        assert len(results) == 1
        assert "error" in results[0]

    @patch('backend.cycle.camera.time.sleep')
    @patch('backend.cycle.camera.cv2.VideoCapture')
    @patch.object(CameraService, '_camera_nodes', return_value=[camera.CameraIdentity('/dev/video0', 'Camera', 'usb-0000:a')])
    def test_capture_retries_open_and_releases_each_attempt(self, mock_nodes, mock_open, mock_sleep):
        unavailable = MagicMock()
        unavailable.isOpened.return_value = False
        ready = MagicMock()
        ready.read.return_value = True, np.full((4, 4, 3), 128, dtype=np.uint8)
        mock_open.side_effect = [unavailable, ready]

        assert 'image_base64' in CameraService().capture([0])[0]
        assert mock_open.call_count == 2
        unavailable.release.assert_called_once()
        ready.release.assert_called_once()

    @patch('backend.cycle.camera.time.sleep')
    @patch('backend.cycle.camera.cv2.VideoCapture')
    @patch.object(CameraService, '_camera_nodes', return_value=[camera.CameraIdentity('/dev/video0', 'Camera', 'usb-0000:a')])
    def test_capture_never_returns_a_frame_below_the_brightness_threshold(self, mock_nodes, mock_open, mock_sleep):
        cap = mock_open.return_value
        cap.read.return_value = True, np.zeros((4, 4, 3), dtype=np.uint8)

        assert 'error' in CameraService().capture([0])[0]
        assert cap.read.call_count == 3
        assert cap.release.call_count == 3

    @patch("backend.cycle.camera.cv2")
    @patch.object(CameraService, "_camera_nodes", return_value=[camera.CameraIdentity("/dev/video0", "Camera", "usb-0000:a")])
    def test_capture_failed_read(self, mock_nodes, mock_cv2):
        mock_cap = MagicMock()
        mock_cap.isOpened.return_value = True
        mock_cap.read.return_value = (False, None)
        mock_cv2.VideoCapture.return_value = mock_cap

        service = CameraService()
        results = service.capture([0])
        assert len(results) == 1
        assert "error" in results[0]

    @patch("backend.cycle.camera.cv2")
    @patch.object(CameraService, "_camera_nodes", return_value=[camera.CameraIdentity("/dev/video0", "Camera", "usb-0000:a")])
    def test_capture_base64_format(self, mock_nodes, mock_cv2):
        """验证返回的 base64 格式正确"""
        mock_cap = MagicMock()
        mock_cap.isOpened.return_value = True
        fake_frame = np.full((100, 100, 3), 128, dtype=np.uint8)
        mock_cap.read.return_value = (True, fake_frame)
        mock_cv2.VideoCapture.return_value = mock_cap
        mock_cv2.imencode.return_value = (True, np.array([0xFF, 0xD8], dtype=np.uint8))

        service = CameraService()
        results = service.capture([0])
        assert results[0]["image_base64"].startswith("data:image/jpeg;base64,")

    @patch("backend.cycle.camera.cv2")
    @patch.object(CameraService, "_camera_nodes", return_value=[])
    def test_capture_unknown_index(self, mock_nodes, mock_cv2):
        """An unavailable index returns a camera error."""
        service = CameraService()
        results = service.capture([99])
        assert len(results) == 1
        assert "error" in results[0]
        assert results[0]["camera_index"] == 99


# ---------------------------------------------------------------------------
# Warm-up frame tests
# ---------------------------------------------------------------------------


class TestCaptureWarmup:
    """测试摄像头预热帧丢弃行为"""

    @patch("backend.cycle.camera.cv2")
    @patch.object(CameraService, "_camera_nodes", return_value=[camera.CameraIdentity("/dev/video0", "Camera", "usb-0000:a")])
    def test_warmup_frames_discarded(self, mock_nodes, mock_cv2):
        """grab() should be called WARMUP_FRAMES times for warmup, read() once for real capture"""
        mock_cap = MagicMock()
        mock_cap.isOpened.return_value = True
        # 使用亮度足够的帧，避免触发重试
        fake_frame = np.ones((100, 100, 3), dtype=np.uint8) * 128
        mock_cap.read.return_value = (True, fake_frame)
        mock_cv2.VideoCapture.return_value = mock_cap
        mock_cv2.imencode.return_value = (True, np.array([0xFF, 0xD8], dtype=np.uint8))

        service = CameraService()
        warmup_count = get_config().camera.usb_warmup_frames
        results = service.capture([0])

        # warmup 使用 grab()（不解码，更快），拍照使用 read()
        assert mock_cap.grab.call_count == warmup_count
        assert mock_cap.read.call_count == 1
        assert "image_base64" in results[0]

    @patch("backend.cycle.camera.cv2")
    @patch.object(CameraService, "_camera_nodes", return_value=[camera.CameraIdentity("/dev/video0", "Camera", "usb-0000:a")])
    def test_warmup_black_frames_then_good(self, mock_nodes, mock_cv2):
        """Warmup frames are handled by grab(), final read() frame is valid → capture succeeds"""
        mock_cap = MagicMock()
        mock_cap.isOpened.return_value = True

        good_frame = np.ones((100, 100, 3), dtype=np.uint8) * 128

        # warmup 阶段使用 grab()（不返回帧），拍照使用 read()
        mock_cap.read.return_value = (True, good_frame)
        mock_cv2.VideoCapture.return_value = mock_cap
        mock_cv2.imencode.return_value = (True, np.array([0xFF, 0xD8], dtype=np.uint8))

        service = CameraService()
        results = service.capture([0])

        assert "image_base64" in results[0]
        # imencode should be called with the good frame
        actual_frame = mock_cv2.imencode.call_args[0][1]
        assert np.array_equal(actual_frame, good_frame)

    @patch("backend.cycle.camera.cv2")
    @patch.object(CameraService, "_camera_nodes", return_value=[camera.CameraIdentity("/dev/video0", "Camera", "usb-0000:a")])
    def test_warmup_frames_configurable(self, mock_nodes, mock_cv2):
        """WARMUP_FRAMES is now a config-backed property, can be changed via config"""
        mock_cap = MagicMock()
        mock_cap.isOpened.return_value = True
        fake_frame = np.ones((100, 100, 3), dtype=np.uint8) * 128
        mock_cap.read.return_value = (True, fake_frame)
        mock_cv2.VideoCapture.return_value = mock_cap
        mock_cv2.imencode.return_value = (True, np.array([0xFF, 0xD8], dtype=np.uint8))

        service = CameraService()
        current = get_config()
        configured = replace(current, camera=replace(current.camera, usb_warmup_frames=10))
        with patch.object(camera, "get_config", return_value=configured):
            service.capture([0])

        # warmup 使用 grab()，10 帧预热 + 1 次 read
        assert mock_cap.grab.call_count == 10
        assert mock_cap.read.call_count == 1
