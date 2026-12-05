# V5X / INSTAPRINT Wire Protocol & Hardware Notes

Clean-room wire-protocol summary for V5X-family BLE thermal printers (`INSTAPRINT`, `INSTANTPRINTPLUS`, `MXW01`, `MXW-W5`), intended for implementing missing features and reliability fixes in `Cat-Printer`.

## BLE GATT Endpoints

- Primary service: `0000ae30-0000-1000-8000-00805f9b34fb`
  - Control write (`write-without-response`): `0000ae01-0000-1000-8000-00805f9b34fb`
  - Notifications (`notify`): `0000ae02-0000-1000-8000-00805f9b34fb`
  - Bulk raster write (`write-without-response`): `0000ae03-0000-1000-8000-00805f9b34fb`
- Do **not** call `BleakClient.pair()` for BLE connections on Windows. Even if Windows Classic discovery reports an unnamed unpaired peer at the same MAC address, the printer connects directly over BLE GATT without OS pairing.

## Command Framing (`0x22 0x21`)

Standard command frame:
```text
22 21 <opcode:1B> <flags:1B=00> <length:2B LE> <payload:N> <crc8(payload):1B> FF
```
- `crc8`: standard CRC-8 (SMB/ATM, `crc8.crc8()` default polynomial `0x07`, init `0x00`) over `<payload>` only.
- Exceptions that use a literal `00 00` trailer instead of `<crc8> FF`:
  - `0xA9` start-print: `22 21 A9 00 04 00 <height:2B LE> 30 <mode:1B> 00 00`
  - `0xAD` end-print: `22 21 AD 00 01 00 00 00 00`

## Control & Telemetry Opcodes

| Opcode | Direction | Payload / Meaning | Notes |
| --- | --- | --- | --- |
| `0xB1` | Host -> Printer | `00` (`22 21 B1 00 01 00 00 00 FF`) | Query firmware version at connect; reply payload is ASCII version (e.g. `1.9.3.1.2\x00`), trailing digit `'2'` = `gaoya` head, `'1'` = `diya` head |
| `0xA2` | Host -> Printer | `<density:1B>` | Print darkness (`0x58, 0x5A, 0x5D, 0x5F, 0x62` = `88, 90, 93, 95, 98` for 1-bit dot mode) |
| `0xA9` | Host -> Printer | `<height:2B LE> 30 <mode:1B>` | Start print (`mode=0x00` 1-bit dot `bw1`; `0x01` label; `0x02` `gray4`; `0x03` gray label) |
| `0xA9` | Printer -> Host | `<status:1B>` | `0x00` = accepted; `0x01` = busy with previous page (retry `0xA9` after ~400 ms); other non-zero = error |
| `0xAD` | Host -> Printer | `00` (`22 21 AD 00 01 00 00 00 00`) | End of raster stream |
| `0xAA` | Printer -> Host | `00 ...` / `FC ...` | Job completion notification; `0x00` = clean completion, `0xFC` = malformed/incomplete bulk data on `INSTAPRINT` |
| `0xA1` | Printer -> Host | 10+ byte status payload | `raw[0]` task state (`0`=idle, `1`=printing, `2`=feeding, `3`=retracting), `raw[3]` battery %, `raw[4]` head temperature (°C), `raw[6]`/`raw[7]` error group/code |
| `0xA3` | Host -> Printer | `05 00` | **Feed paper** (never poll `0xA3` passively — it advances paper) |
| `0xA4` | Host -> Printer | `05 00` | **Retract paper** |
| `0xA7` | Bidirectional | `00` (request) / serial bytes (reply) | Device serial query (`22 21 A7 00 00 00 00 00` when polling) |

### Flow Control Markers (on `0xAE02` notify)

- Pause bulk writes: `AA 01`, `51 78 AE 01 01 00 10 70 FF`, `22 21 A8 00 01 00 20 E0 FF`, `22 21 AE 01 01 00 10 70 FF`, `22 21 AE 00 01 00 00 00`
- Resume bulk writes: `AA 00`, `51 78 AE 01 01 00 00 00 FF`, `22 21 A8 00 01 00 30 90 FF`, `22 21 AE 01 01 00 00 00 FF`, `22 21 AE 00 01 00 10 00`

## Observed `INSTAPRINT` Hardware Behavior (Firmware `1.9.3.1.2`, `gaoya` head)

1. **Row-aligned bulk writes (`0000ae03`) are required:**
   - Width is `384 px` (`48 bytes/row` in `bw1`, LSB-first per byte).
   - Sending `180`-byte chunks (`3.75` rows/packet) consistently caused the printer to stop mid-image and emit `22 21 AA 00 03 00 FC 25 00 00` (`0xFC`).
   - Sending `240`-byte chunks (`5 × 48` bytes/row, `30 ms` delay, `response=False`) printed 100% of a `459`-row graphic cleanly and emitted `22 21 AA 00 03 00 00 24 24 00` (`0x00`).
2. **1-bit dot mode (`mode=0x00`, `bw1`) vs 4-bit gray (`mode=0x02`, `gray4`):**
   - `gray4` (`192 bytes/row`) printed faint even at max density and stopped mid-image (`0xFC`) even with `240`-byte chunks.
   - `bw1` with Atkinson dithering printed fast, dark, and complete.
3. **Thermal & settle notes:**
   - `gaoya` heads benefit from a `~200 ms` settle delay after `0xA2` density before `0xA9` when black coverage exceeds 40% (`60 ms` otherwise).
   - Step dot density down if `0xA1` reports `temp > 60°C`:
     - `61..64°C`: `<= 48 / 15 / 15 / 10` for coverage bands `<=40% / <50% / <70% / >=70%`
     - `65..69°C`: `<= 36 / 9 / 5 / 5`
     - `>=70°C`: `<= 22 / 5 / 3 / 3`
4. **Completion timing (`0xA1` / `0xAA`):**
   - `INSTAPRINT` does not stream `0xA1` immediately after `0xAD` (first `0xA1` / `0xAA` arrived `> 6 s` after `0xAD` on a `459`-row print). Hold the BLE link until `0xAA` (or `0xA1` with `task_state == 0`) rather than disconnecting immediately after `0xAD`.
