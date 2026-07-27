from machine import I2C, Pin, SoftI2C, UART
import gc
import json
import network
import urandom
try:
    import urequests as requests
except ImportError:
    requests = None
import utime

# Change only these two values before saving this file to the Pico as main.py.
WIFI_SSID = "YOUR_WIFI_NAME"
WIFI_PASSWORD = "YOUR_WIFI_PASSWORD"

# Public dashboard tunnel. The server computer can stay at home.
SERVER_URL = "http://YOUR_DASHBOARD_HOST:8001"
PICO_WIFI_TOKEN = "PUT_THE_SAME_TOKEN_FROM_ENV_LOCAL_HERE"
NODE_ID = "pico2w-alert-1"
POLL_SECONDS = 1
LCD_ONLY_MODE = False
STATUS_BLINK_ENABLED = True

LCD_I2C_ID = 0
LCD_SDA_PIN = 1
LCD_SCL_PIN = 0
LCD_ADDR = 0x27
LCD_COLS = 16
LCD_ROWS = 2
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


def build_led():
    try:
        return Pin("LED", Pin.OUT)
    except Exception:
        return Pin(25, Pin.OUT)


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


def clean_line(text):
    safe = "".join(ch if 32 <= ord(ch) <= 126 else " " for ch in str(text or ""))
    safe = safe[:LCD_COLS]
    return safe + (" " * (LCD_COLS - len(safe)))


def lcd_safe_line(text, fallback):
    raw = str(text or "")
    if raw and all(32 <= ord(ch) <= 126 for ch in raw):
        return clean_line(raw)
    return clean_line(fallback)


led = build_led()
external_led = build_external_led()
lcd = build_lcd()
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


def blink(count=1, delay_ms=120):
    if not STATUS_BLINK_ENABLED:
        return
    for _ in range(count):
        set_status_led(True)
        utime.sleep_ms(delay_ms)
        set_status_led(False)
        utime.sleep_ms(delay_ms)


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
    print(json.dumps({"pico": "display", "line1": str(line1), "line2": str(line2)}))
    if not lcd:
        blink(2)
        return
    lcd.clear()
    lcd.move_to(0, 0)
    lcd.putstr(clean_line(line1))
    if LCD_ROWS > 1:
        lcd.move_to(0, 1)
        lcd.putstr(clean_line(line2))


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
    fallback = {"wildlife": "WILDLIFE", "trash": "ROAD DEBRIS", "pothole": "POTHOLE"}.get(kind, "ALERT")
    show(payload.get("line1") or "ABC SAFE ROAD", lcd_safe_line(payload.get("line2"), fallback))
    sound_requested = payload.get("sound", payload.get("buzzer"))
    sound_ms = payload.get("sound_ms", payload.get("buzzer_ms", 2500))
    sound_track = payload.get("sound_track")
    if LCD_ONLY_MODE:
        set_alert_led(False)
        sound_stop()
        return
    if payload.get("led"):
        set_alert_led(True)
    if sound_requested:
        alarm(sound_ms, payload.get("led_seconds", 5), kind, sound_track)
    elif payload.get("led"):
        utime.sleep_ms(int(payload.get("led_seconds", 2) * 1000))
        set_alert_led(False)


def connect_wifi():
    if WIFI_SSID.startswith("YOUR_"):
        show("SET WIFI INFO", "edit main.py")
        return False
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    if not wlan.isconnected():
        show("WIFI CONNECT", WIFI_SSID)
        wlan.connect(WIFI_SSID, WIFI_PASSWORD)
        deadline = utime.ticks_add(utime.ticks_ms(), 20000)
        while not wlan.isconnected() and utime.ticks_diff(deadline, utime.ticks_ms()) > 0:
            blink(1, 80)
            utime.sleep_ms(250)
    if wlan.isconnected():
        show("PICO WIFI READY", wlan.ifconfig()[0])
        return True
    show("WIFI FAILED", WIFI_SSID)
    return False


def poll_once():
    if requests is None:
        show("HTTP MISSING", "urequests")
        utime.sleep(5)
        return
    url = SERVER_URL.rstrip("/") + "/api/pico-alert/wifi-poll?token=" + PICO_WIFI_TOKEN + "&node_id=" + NODE_ID
    response = None
    try:
        gc.collect()
        response = requests.get(url)
        data = response.json()
        if data.get("has_alert"):
            handle(data.get("alert") or {})
        elif data.get("ok") is False:
            show("SERVER ERROR", data.get("error", ""))
            utime.sleep(3)
        else:
            blink(1, 25)
    except Exception as exc:
        show("POLL ERROR", str(exc))
        utime.sleep(3)
    finally:
        try:
            if response:
                response.close()
        except Exception:
            pass


show("ABC SAFE ROAD", "PICO WIFI")
sound_stop()
set_status_led(False)
set_alert_led(False)

while not connect_wifi():
    utime.sleep(5)

while True:
    poll_once()
    utime.sleep(POLL_SECONDS)
