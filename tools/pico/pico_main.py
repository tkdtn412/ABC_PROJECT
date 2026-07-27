from machine import I2C, Pin, SoftI2C, UART
import json
import urandom
import sys
import utime

# Default wiring. Change these if your Pico board is wired differently.
LCD_I2C_ID = 0
LCD_SDA_PIN = 1
LCD_SCL_PIN = 0
LCD_ADDR = 0x27
LCD_COLS = 16
LCD_ROWS = 2
LED_PIN = 25
BUZZER_PIN = 15
EXTERNAL_LED_PIN = 14
BUZZER_ACTIVE_HIGH = True

SOUND_MODE = "dfplayer"  # "dfplayer" or "buzzer"
DFPLAYER_UART_ID = 1
DFPLAYER_TX_PIN = 4
DFPLAYER_RX_PIN = 5
DFPLAYER_VOLUME = 24
DFPLAYER_USE_MP3_FOLDER = True
DFPLAYER_WILDLIFE_RANDOM_TRACKS = (1, 2, 3, 4, 5, 5, 6, 6, 7, 8)
DFPLAYER_TRACKS = {
    "wildlife": 0,
    "trash": 0,
    "pothole": 3,
    "alert": 0,
}


class I2cLcd:
    ENABLE = 0x04
    RS = 0x01
    BACKLIGHT = 0x08

    def __init__(self, i2c, addr, cols=16, rows=2):
        self.i2c = i2c
        self.addr = addr
        self.cols = cols
        self.rows = rows
        self.backlight = self.BACKLIGHT
        utime.sleep_ms(50)
        for nibble in (0x03, 0x03, 0x03, 0x02):
            self._write4(nibble, 0)
            utime.sleep_ms(5)
        self.command(0x28)
        self.command(0x0C)
        self.command(0x06)
        self.clear()

    def _write_byte(self, value):
        self.i2c.writeto(self.addr, bytes([value | self.backlight]))

    def _pulse(self, value):
        self._write_byte(value | self.ENABLE)
        utime.sleep_us(1)
        self._write_byte(value & ~self.ENABLE)
        utime.sleep_us(50)

    def _write4(self, nibble, mode):
        value = ((nibble & 0x0F) << 4) | mode
        self._write_byte(value)
        self._pulse(value)

    def _send(self, value, mode):
        self._write4(value >> 4, mode)
        self._write4(value, mode)

    def command(self, value):
        self._send(value, 0)

    def putchar(self, ch):
        self._send(ord(ch), self.RS)

    def clear(self):
        self.command(0x01)
        utime.sleep_ms(2)

    def move_to(self, col, row):
        offsets = (0x00, 0x40, 0x14, 0x54)
        self.command(0x80 | (col + offsets[row]))

    def putstr(self, text):
        for ch in str(text):
            self.putchar(ch)


class DFPlayerMini:
    START = 0x7E
    VERSION = 0xFF
    LENGTH = 0x06
    NO_FEEDBACK = 0x00
    END = 0xEF

    def __init__(self, uart):
        self.uart = uart

    def command(self, command, param=0):
        param = int(param)
        frame = bytearray(
            [
                self.START,
                self.VERSION,
                self.LENGTH,
                int(command) & 0xFF,
                self.NO_FEEDBACK,
                (param >> 8) & 0xFF,
                param & 0xFF,
                0,
                0,
                self.END,
            ]
        )
        checksum = (0 - sum(frame[1:7])) & 0xFFFF
        frame[7] = (checksum >> 8) & 0xFF
        frame[8] = checksum & 0xFF
        self.uart.write(frame)

    def volume(self, value):
        self.command(0x06, max(0, min(30, int(value))))

    def play(self, track):
        self.command(0x03, max(1, int(track)))

    def play_mp3_folder(self, track):
        self.command(0x12, max(1, min(2999, int(track))))

    def stop(self):
        self.command(0x16, 0)


def clean_line(text):
    text = str(text or "")
    safe = "".join(ch if 32 <= ord(ch) <= 126 else " " for ch in text)
    return safe[:LCD_COLS].ljust(LCD_COLS)


def build_lcd():
    tried = []
    for sda_pin, scl_pin in ((LCD_SDA_PIN, LCD_SCL_PIN), (0, 1), (1, 0)):
        pair = (sda_pin, scl_pin)
        if pair in tried:
            continue
        tried.append(pair)
        try:
            i2c = SoftI2C(sda=Pin(sda_pin), scl=Pin(scl_pin), freq=100000)
            devices = i2c.scan()
            if not devices:
                print(json.dumps({"pico": "lcd_not_found", "sda": sda_pin, "scl": scl_pin}))
                continue
            addr = LCD_ADDR if LCD_ADDR in devices else devices[0]
            print(json.dumps({"pico": "lcd_found", "addr": addr, "devices": devices, "sda": sda_pin, "scl": scl_pin}))
            return I2cLcd(i2c, addr, LCD_COLS, LCD_ROWS)
        except Exception as exc:
            print(json.dumps({"pico": "lcd_unavailable", "sda": sda_pin, "scl": scl_pin, "error": str(exc)}))
    return None


def build_external_led():
    try:
        return Pin(EXTERNAL_LED_PIN, Pin.OUT)
    except Exception:
        return None


def build_dfplayer():
    if SOUND_MODE != "dfplayer":
        return None
    try:
        uart = UART(
            DFPLAYER_UART_ID,
            baudrate=9600,
            tx=Pin(DFPLAYER_TX_PIN),
            rx=Pin(DFPLAYER_RX_PIN),
        )
        player = DFPlayerMini(uart)
        utime.sleep_ms(1000)
        player.volume(DFPLAYER_VOLUME)
        print(json.dumps({"pico": "dfplayer_ready", "tx": DFPLAYER_TX_PIN, "rx": DFPLAYER_RX_PIN}))
        return player
    except Exception as exc:
        print(json.dumps({"pico": "dfplayer_unavailable", "error": str(exc)}))
        return None


lcd = build_lcd()
led = Pin(LED_PIN, Pin.OUT)
external_led = build_external_led()
buzzer = Pin(BUZZER_PIN, Pin.OUT)
dfplayer = build_dfplayer()


def set_status_led(on):
    led.value(1 if on else 0)


def set_alert_led(on):
    value = 1 if on else 0
    if external_led:
        external_led.value(value)
    else:
        led.value(value)


def buzzer_set(on):
    value = 1 if on else 0
    if not BUZZER_ACTIVE_HIGH:
        value = 0 if on else 1
    buzzer.value(value)


def int_or_default(value, default):
    try:
        return int(value)
    except Exception:
        return int(default)


def weighted_random_track():
    try:
        index = urandom.getrandbits(8) % len(DFPLAYER_WILDLIFE_RANDOM_TRACKS)
    except Exception:
        index = utime.ticks_ms() % len(DFPLAYER_WILDLIFE_RANDOM_TRACKS)
    return DFPLAYER_WILDLIFE_RANDOM_TRACKS[index]


def track_for(kind, explicit_track=None):
    track = int_or_default(explicit_track, 0)
    if track > 0:
        return track
    track = DFPLAYER_TRACKS.get(str(kind or "alert").lower(), DFPLAYER_TRACKS["alert"])
    return track if track > 0 else weighted_random_track()


def sound_start(kind="alert", track=None):
    if dfplayer:
        selected = track_for(kind, track)
        if DFPLAYER_USE_MP3_FOLDER:
            dfplayer.play_mp3_folder(selected)
        else:
            dfplayer.play(selected)
    else:
        buzzer_set(True)


def sound_stop():
    if dfplayer:
        dfplayer.stop()
    buzzer_set(False)


def show(line1, line2=""):
    if lcd:
        lcd.clear()
        lcd.move_to(0, 0)
        lcd.putstr(clean_line(line1))
        if LCD_ROWS > 1:
            lcd.move_to(0, 1)
            lcd.putstr(clean_line(line2))
    print(json.dumps({"pico": "display", "line1": str(line1), "line2": str(line2)}))


def alarm(sound_ms=2500, led_seconds=5, kind="alert", track=None):
    sound_ms = max(0, int_or_default(sound_ms, 2500))
    led_ms = max(0, int_or_default(led_seconds, 5) * 1000)
    end_sound = utime.ticks_add(utime.ticks_ms(), sound_ms)
    end_led = utime.ticks_add(utime.ticks_ms(), led_ms)
    set_alert_led(True)
    if sound_ms > 0:
        if dfplayer:
            sound_start(kind, track)
            while utime.ticks_diff(end_sound, utime.ticks_ms()) > 0:
                utime.sleep_ms(50)
        else:
            while utime.ticks_diff(end_sound, utime.ticks_ms()) > 0:
                buzzer_set(True)
                utime.sleep_ms(150)
                buzzer_set(False)
                utime.sleep_ms(100)
    sound_stop()
    while utime.ticks_diff(end_led, utime.ticks_ms()) > 0:
        utime.sleep_ms(50)
    set_alert_led(False)


def handle(payload):
    kind = str(payload.get("kind") or "").lower()
    line1 = payload.get("line1") or "ABC SAFE ROAD"
    line2 = payload.get("line2") or payload.get("kind") or "READY"
    show(line1, line2)
    sound_requested = payload.get("sound", payload.get("buzzer"))
    sound_ms = payload.get("sound_ms", payload.get("buzzer_ms", 2500))
    sound_track = payload.get("sound_track")
    if payload.get("led"):
        set_alert_led(True)
    if sound_requested:
        alarm(sound_ms, payload.get("led_seconds", 5), kind, sound_track)
    elif payload.get("led"):
        utime.sleep_ms(int(payload.get("led_seconds", 2) * 1000))
        set_alert_led(False)


show("ABC SAFE ROAD", "PICO READY")
sound_stop()
set_status_led(False)
set_alert_led(False)

while True:
    try:
        line = sys.stdin.readline()
        if not line:
            utime.sleep_ms(50)
            continue
        payload = json.loads(line)
        if payload.get("cmd") == "alert":
            handle(payload)
        elif payload.get("cmd") == "ping":
            show("ABC SAFE ROAD", "PING OK")
        else:
            show("UNKNOWN COMMAND", payload.get("cmd", ""))
    except Exception as exc:
        show("PICO ERROR", str(exc))
        sound_stop()
        set_status_led(False)
        set_alert_led(False)
