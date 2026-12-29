"""Optional USB output for the loopback browser tester, never the voice device itself."""

import time

from voice_server.expressions import EYE_ACTIONS


def send_eye_command(port: str, action: str) -> bool:
    if not port or action not in EYE_ACTIONS:
        return False
    import serial
    from serial.tools.list_ports import comports

    if not any(p.device == port and (p.vid, p.pid) == (0x303A, 0x1001) for p in comports()):
        return False
    device = serial.Serial(baudrate=115200, timeout=0.10, write_timeout=0.3)
    device.port = port
    device.dtr = device.rts = False
    expected = b"OK BLINK" if action == "eye_blink" else b"OK STATE " + action[4:].upper().encode()
    with device:
        device.reset_input_buffer()
        device.write(f"\nEYE_EXPR {action}\n".encode("ascii"))
        deadline = time.monotonic() + 1.5
        accepted = False
        while time.monotonic() < deadline:
            line = device.read_until(size=512)
            if b"ACK:EYE_EXPR" in line:
                accepted = True
            elif accepted and b"EyeUart: RX " + expected in line:
                return True
    return False
