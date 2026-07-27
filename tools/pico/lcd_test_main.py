from machine import Pin, SoftI2C
import json
import utime

LCD_COLS = 16
LCD_ROWS = 2
LED_PIN = "LED"


class I2cLcd:
    ENABLE = 0x04
    RS = 0x01
    BACKLIGHT = 0x08

    def __init__(self, i2c, addr):
        self.i2c = i2c
        self.addr = addr
        self.backlight = self.BACKLIGHT
        utime.sleep_ms(80)
        for nibble in (0x03, 0x03, 0x03, 0x02):
            self._write4(nibble, 0)
            utime.sleep_ms(8)
        self.command(0x28)
        self.command(0x0C)
        self.command(0x06)
        self.clear()

    def _write_byte(self, value):
        self.i2c.writeto(self.addr, bytes([value | self.backlight]))

    def _pulse(self, value):
        self._write_byte(value | self.ENABLE)
        utime.sleep_us(2)
        self._write_byte(value & ~self.ENABLE)
        utime.sleep_us(80)

    def _write4(self, nibble, mode):
        value = ((nibble & 0x0F) << 4) | mode
        self._write_byte(value)
        self._pulse(value)

    def _send(self, value, mode):
        self._write4(value >> 4, mode)
        self._write4(value, mode)

    def command(self, value):
        self._send(value, 0)

    def clear(self):
        self.command(0x01)
        utime.sleep_ms(3)

    def move_to(self, col, row):
        offsets = (0x00, 0x40, 0x14, 0x54)
        self.command(0x80 | (col + offsets[row]))

    def putstr(self, text):
        for ch in str(text):
            self._send(ord(ch), self.RS)


def led():
    try:
        return Pin(LED_PIN, Pin.OUT)
    except Exception:
        return Pin(25, Pin.OUT)


status_led = led()


def blink(count, delay=120):
    for _ in range(count):
        status_led.value(1)
        utime.sleep_ms(delay)
        status_led.value(0)
        utime.sleep_ms(delay)


def scan_pair(sda_pin, scl_pin):
    i2c = SoftI2C(sda=Pin(sda_pin), scl=Pin(scl_pin), freq=100000)
    devices = i2c.scan()
    print(json.dumps({"lcd_test": "scan", "sda": sda_pin, "scl": scl_pin, "devices": devices}))
    return i2c, devices


print(json.dumps({"lcd_test": "start"}))

lcd = None
for sda_pin, scl_pin in ((0, 1), (1, 0), (4, 5), (8, 9)):
    try:
        i2c, devices = scan_pair(sda_pin, scl_pin)
        if devices:
            lcd = I2cLcd(i2c, devices[0])
            lcd.clear()
            lcd.move_to(0, 0)
            lcd.putstr("LCD TEST OK")
            lcd.move_to(0, 1)
            lcd.putstr("ADDR " + hex(devices[0]))
            print(json.dumps({"lcd_test": "found", "addr": devices[0], "sda": sda_pin, "scl": scl_pin}))
            blink(5, 70)
            break
    except Exception as exc:
        print(json.dumps({"lcd_test": "error", "sda": sda_pin, "scl": scl_pin, "error": str(exc)}))

if lcd is None:
    print(json.dumps({"lcd_test": "not_found"}))
    while True:
        blink(2, 180)
        utime.sleep(1)

while True:
    status_led.toggle()
    utime.sleep(1)
