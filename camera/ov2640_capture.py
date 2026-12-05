"""OV2640 MicroPython/MaixPy frame-pack capture. The host sets capture_path and duration_ms."""
import gc
import lcd
import os
import sensor
import struct
import time

if capture_path.rsplit('/', 1)[1] in os.listdir('/sd'):
    raise ValueError('capture already exists')
sensor.reset()
sensor.set_pixformat(sensor.GRAYSCALE)
sensor.set_framesize(sensor.QVGA)
sensor.run(1)
try:
    lcd.init()
    for _ in range(12):
        sensor.snapshot()
    sensor.set_auto_gain(False, gain_db=max(12, sensor.get_gain_db()))
    sensor.set_auto_exposure(False, exposure_us=12000)
    for _ in range(6):
        sensor.snapshot()
    print('LOCK', sensor.get_exposure_us(), sensor.get_gain_db())
    with open(capture_path, 'wb') as stream:
        start = time.ticks_ms()
        print('CAPTURE_START')
        count = 0
        while time.ticks_diff(time.ticks_ms(), start) < duration_ms:
            frame = sensor.snapshot()
            t = time.ticks_diff(time.ticks_ms(), start)
            lcd.display(frame)
            data = frame.mean_pool(2, 2).compress(quality=60).to_bytes()
            stream.write(struct.pack('<II', t, len(data)))
            stream.write(data)
            count += 1
            if count % 40 == 0:
                gc.collect()
    print('CAPTURE_END', count, os.stat(capture_path)[6])
finally:
    sensor.run(0)
