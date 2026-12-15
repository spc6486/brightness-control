"""Optional HDMI DDC/CI. Run I2C transactions in a short-lived, timed helper."""

import hashlib
import logging
import operator
import re
import subprocess
import sys
import time
from functools import reduce
from pathlib import Path


def request(action, output, approval=""):
    """Return the display fingerprint on success, otherwise None."""
    try:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), action, output, approval],
            capture_output=True, text=True, timeout=9 if action == "probe" else 2)
        token = result.stdout.strip()
        if result.returncode == 0 and re.fullmatch("[0-9a-f]{64}", token):
            return token
        logging.warning("DDC %s on %s failed: %s", action, output, result.stderr.strip())
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logging.warning("DDC %s failed: %s", action, exc)
    return None


def identify(output, root=Path("/sys/class/drm"), machine=Path("/etc/machine-id")):
    if not re.fullmatch(r"HDMI-[AB]-[0-9]+", output):
        raise ValueError("Expected HDMI connector")
    connector, = root.glob("card[0-9]*-" + output)
    if (connector / "status").read_text().strip() != "connected":
        raise ValueError("Display disconnected")
    bus = (connector / "ddc").resolve(strict=True).name
    edid = (connector / "edid").read_bytes()
    host = machine.read_bytes().strip()
    if (not re.fullmatch(r"i2c-\d+", bus) or not host or len(edid) < 128
            or not edid.startswith(b"\0" + b"\xff" * 6 + b"\0")
            or len(edid) != (1 + edid[126]) * 128
            or any(sum(edid[i:i+128]) % 256 for i in range(0, len(edid), 128))):
        raise ValueError("Invalid DDC adapter or display identity")
    token = hashlib.sha256(host + b":" + output.encode() + b":" + edid).hexdigest()
    return int(bus[4:]), token


def exchange(bus, payload, size=0):
    # Retry a transient invalid read once. Never repeat a power write here.
    try:
        return _exchange(bus, payload, size)
    except (OSError, ValueError):
        if not size:
            raise
        time.sleep(.15)
        return _exchange(bus, payload, size)


def _exchange(bus, payload, size):
    from smbus2 import i2c_msg
    packet = [0x51, 0x80 | len(payload), *payload]
    packet.append(reduce(operator.xor, packet, 0x6e))
    bus.i2c_rdwr(i2c_msg.write(0x37, packet))
    if size:
        time.sleep(.1)
        msg = i2c_msg.read(0x37, size)
        bus.i2c_rdwr(msg)
        data = bytes(msg)
        length = data[1] & 127
        reply = data[:length + 3]
        if (reply[0] != 0x6e or not data[1] & 128 or len(reply) != length + 3
                or reduce(operator.xor, reply, 0x50)):
            raise ValueError("Bad DDC reply")
        return reply[2:-1]


def capabilities(bus):
    data = b""
    for _ in range(40):
        offset = len(data).to_bytes(2, "big")
        reply = exchange(bus, [0xf3, *offset], 38)
        if reply[:3] != b"\xe3" + offset:
            raise ValueError("Invalid capabilities fragment")
        if len(reply) == 3:
            match = re.search(rb"\bD6\s*\(([^()]*)\)", data, re.I)
            if match and {b"01", b"04"} <= set(match[1].split()):
                return
            break
        data += reply[3:]
        time.sleep(.08)
    raise ValueError("Display does not advertise D6 power on and DPMS off")


def execute(action, output, approval):
    from smbus2 import SMBus
    number, token = identify(output)
    if action != "probe" and token != approval:
        raise ValueError("Display approval does not match")
    with SMBus(number) as bus:
        if action == "probe":
            capabilities(bus)
            time.sleep(.12)
        if action in ("probe", "check"):
            reply = exchange(bus, [1, 0xd6], 11)
            if len(reply) != 8 or reply[:3] != b"\x02\x00\xd6" or reply[-2:] != b"\x00\x01":
                raise ValueError("Power on not confirmed")
        elif action in ("on", "off"):
            exchange(bus, [3, 0xd6, 0, 1 if action == "on" else 4])
        else:
            raise ValueError("Unknown operation")
    return token


if __name__ == "__main__":
    try:
        print(execute(*sys.argv[1:]))
    except (ImportError, OSError, ValueError) as error:
        sys.exit(str(error))
