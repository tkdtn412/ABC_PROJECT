# Pico LCD / LED / DFPlayer Alert Bridge

The dashboard sends one JSON line over USB serial when CCTV or phone-camera detection sees an alert object.
The Pico shows the alert on the I2C LCD, turns on the external warning LED through a MOSFET, and plays MP3 audio through a DFPlayer Mini when the payload requests sound.

- Trash / road debris: LCD text, plus LED / DFPlayer sound when trash alert settings are enabled.
- Pothole / road damage: LCD text by default.
- Wildlife / roadkill: LCD text, external LED on, DFPlayer sound.

## Default Pico Wiring

Change the constants at the top of `pico_main.py` if your board is wired differently.

| Device | Pico pin |
| --- | --- |
| I2C LCD SDA | GP1 |
| I2C LCD SCL | GP0 |
| I2C LCD address | `0x27` |
| External LED MOSFET gate | GP14 |
| DFPlayer RX | GP4, Pico TX, 1 kOhm series resistor recommended |
| DFPlayer TX | GP5, optional Pico RX |
| Buzzer fallback | GP15, only if `SOUND_MODE = "buzzer"` |
| Status LED | Pico onboard LED |

The Wi-Fi Pico code scans both `GP1/GP0` and `GP0/GP1` for the LCD, so swapped SDA/SCL can still work.
Do not move DFPlayer RX to GP0 in this wiring, because GP0 is already used by the LCD clock line.

## Power / Audio Parts

- Required: `DC power jack 2P screw terminal female 5.5/2.1`, so adapter wires can be fixed without soldering.
- Optional: `DC to DC M/F power extension cable`, only when the adapter cable is too short.
- Use the LM2596 buck converter for the external 5V rail. Set the output to 5V with a multimeter before connecting DFPlayer or LEDs.
- Connect all grounds together: Pico GND, LM2596 OUT-, DFPlayer GND, and MOSFET source.
- Typical external LED path: LM2596 OUT+ -> LED/resistor or LED module +, LED - -> MOSFET drain, MOSFET source -> GND, Pico GP14 -> MOSFET gate.
- Put MP3 files on the DFPlayer microSD card under `/mp3/` as `0001.mp3` through `0008.mp3`.
- The Pico uses DFPlayer's MP3-folder command. Wildlife / trash / phone-test alerts pick a weighted random file from `0001`-`0008`; `0005` and `0006` are weighted higher. Pothole alerts use `0003`.
- Add a 470 uF or larger capacitor across DFPlayer VCC/GND close to the module if the Pico resets or audio clicks at high volume.

## Install On Pico

1. Flash MicroPython on the Pico.
2. Copy `tools/pico/pico_main.py` to the Pico as `main.py`.
3. Reboot the Pico. The LCD should show `ABC SAFE ROAD` / `PICO READY`.

## Pico 2 W Wi-Fi Mode

Use this when the Pico is not connected to the server computer by USB.
The Pico polls the dashboard over Wi-Fi:

`phone camera -> dashboard server -> Wi-Fi poll -> Pico LCD/LED/DFPlayer`

1. Open `tools/pico/pico2w_wifi_main.py`.
2. Fill in:

```python
WIFI_SSID = "YOUR_WIFI_NAME"
WIFI_PASSWORD = "YOUR_WIFI_PASSWORD"
```

3. Keep `SERVER_URL` pointed at the public dashboard tunnel, or at the dashboard
   server computer when both devices are on the same local network.

```python
SERVER_URL = "https://arm-closest-hwy-posters.trycloudflare.com"
```

With the public tunnel URL, the Pico only needs any Wi-Fi/hotspot with internet
access. It does not need to be on the same Wi-Fi as the server computer.

4. Copy `tools/pico/pico2w_wifi_main.py` to the Pico as `main.py`.
5. Reboot the Pico. The LCD should show `PICO WIFI READY` and the Pico IP address.

Server-side Wi-Fi alert settings in `.env.local`:

```env
PICO_WIFI_ENABLED=auto
PICO_WIFI_TOKEN=put-the-same-token-in-pico2w_wifi_main.py
PICO_WIFI_QUEUE_MAX=50
```

Poll endpoint used by the Pico:

```text
/api/pico-alert/wifi-poll?token=...&node_id=pico2w-alert-1
```

## Configure Dashboard

Find the Pico COM port:

```powershell
.\.venv\Scripts\python.exe tools\pico\send_pico_test.py --list
```

Set the port in `.env.local`, for example:

```env
PICO_ALERT_ENABLED=auto
PICO_SERIAL_PORT=COM3
PICO_SERIAL_BAUD=115200
PICO_ALERT_TRASH_BUZZER_ENABLED=false
PICO_ALERT_TRASH_LED_ENABLED=false
PICO_ALERT_POTHOLE_EVENT_TYPES=pothole,road_damage
PICO_ALERT_BUZZER_MS=2500
```

The server still uses the `BUZZER` setting names for compatibility. In the current Pico app, those values control DFPlayer sound playback duration.

Restart the dashboard after changing `.env.local`.

## Test

```powershell
.\.venv\Scripts\python.exe tools\pico\send_pico_test.py --port COM3 --kind trash
.\.venv\Scripts\python.exe tools\pico\send_pico_test.py --port COM3 --kind pothole
.\.venv\Scripts\python.exe tools\pico\send_pico_test.py --port COM3 --kind wildlife
```

Dashboard status:

```powershell
Invoke-RestMethod http://127.0.0.1:8001/api/pico-alert/status
```

Phone-camera detection sends Pico alerts immediately when the server receives a `trash`,
`road_debris`, `obstacle`, `pothole`, `road_damage`, `animal_appearance`, or `animal_dead` detection from
`/api/phone-camera/frame`.
