"""Host utilities for a MicroPython raw REPL on an explicitly selected port."""

import time

import serial


class RawRepl:
    def __init__(self, port, baudrate=115200):
        if not port:
            raise ValueError('select a serial port explicitly')
        self.serial = serial.Serial(port=None, baudrate=baudrate, timeout=0.1, write_timeout=2)
        self.serial.dtr = False
        self.serial.rts = False
        self.serial.port = port
        self.pending = bytearray()

    def read_until(self, suffix, timeout, limit=262144):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and len(self.pending) < limit:
            position = self.pending.find(suffix)
            if position >= 0:
                end = position + len(suffix)
                data = bytes(self.pending[:end])
                del self.pending[:end]
                return data
            self.pending.extend(self.serial.read(min(self.serial.in_waiting or 1, 4096)))
        raise TimeoutError(f"Missing serial terminator {suffix!r}; received {bytes(self.pending[-1500:])!r}")

    def read_exact(self, count, timeout=2):
        deadline = time.monotonic() + timeout
        while len(self.pending) < count and time.monotonic() < deadline:
            self.pending.extend(self.serial.read(count - len(self.pending)))
        data = bytes(self.pending[:count])
        del self.pending[:count]
        return data

    def open(self):
        self.serial.open()
        self.serial.write(b"\r\x03\x03")
        time.sleep(0.3)
        self.serial.write(b"\x02")
        time.sleep(0.1)
        self.serial.reset_input_buffer()
        self.pending.clear()
        self.serial.write(b"\r\x01")
        banner = self.read_until(b"raw REPL; CTRL-B to exit\r\n>", 5)
        if b"raw REPL" not in banner:
            raise RuntimeError(f"Unrecognized REPL banner: {banner!r}")
        return banner.decode("utf-8", "replace")

    def execute(self, code, timeout=20):
        payload = code.encode("utf-8")
        for offset in range(0, len(payload), 128):
            self.serial.write(payload[offset:offset + 128])
            time.sleep(0.01)
        self.serial.write(b"\x04")
        ack = self.read_exact(2)
        if ack != b"OK":
            ack += self.serial.read(1024)
            raise RuntimeError(f"Unexpected execution acknowledgement: {ack!r}")
        output = self.read_until(b"\x04", timeout)[:-1]
        error = self.read_until(b"\x04", 2)[:-1]
        self.read_until(b">", 2)
        return {"stdout": output.decode("utf-8", "replace"), "stderr": error.decode("utf-8", "replace")}

    def close(self, resume=False):
        if self.serial.is_open:
            try:
                self.serial.write(b"\x02")
                self.serial.flush()
                time.sleep(0.15)
                if resume:
                    self.serial.write(b"\x04")
                    self.serial.flush()
                    time.sleep(0.15)
            except (serial.SerialException, OSError):
                pass
            finally:
                self.serial.close()


def start_code(repl, code):
    for pos in range(0, len(code), 128):
        repl.serial.write(code[pos:pos+128].encode('ascii'))
        time.sleep(.012)
    repl.serial.write(b'\x04')
    if repl.read_exact(2, 4) != b'OK':
        raise RuntimeError('board did not acknowledge script')


def finish_code(repl):
    error = repl.read_until(b'\x04', 4)[:-1]
    repl.read_until(b'>', 3)
    if error.strip():
        raise RuntimeError(error.decode(errors='replace'))
