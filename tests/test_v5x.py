import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bleak.exc import BleakError

import printer
from printer import PrinterData, PrinterDriver
from printer_lib.commander import Commander
from printer_lib.models import Models


def make_pbm(width: int, height: int, fill_byte: int = 0x00) -> bytes:
    row_bytes = width // 8
    header = f'P4\n{width} {height}\n'.encode('ascii')
    body = bytes([fill_byte]) * (row_bytes * height)
    return header + body


class FakeBleakClient:
    def __init__(self, address, timeout=10.0):
        self.address = address
        self.timeout = timeout
        self.is_connected = False
        self.notify_cb = None
        self.writes = []
        self.pair_called = False
        self.on_write = None

    async def connect(self, timeout=None):
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False

    async def start_notify(self, char, cb):
        self.notify_cb = cb

    async def stop_notify(self, char):
        self.notify_cb = None

    async def pair(self, *args, **kwargs):
        self.pair_called = True

    async def write_gatt_char(self, char, data, response=None):
        payload = bytes(data)
        self.writes.append((char, payload, response))
        if self.on_write is not None:
            self.on_write(self, char, payload, response)


class TestV5XProtocol(unittest.TestCase):
    def setUp(self):
        self.driver = PrinterDriver()
        self.addCleanup(self.driver.unload)

    def test_v5x_models_registered(self):
        for name in ('INSTAPRINT', 'INSTANTPRINTPLUS', 'MXW01', 'MXW-W5'):
            self.assertTrue(Models[name].is_v5x)
            self.assertTrue(Models.get(f'{name}-1234').is_v5x)
        self.assertFalse(Models['GB01'].is_v5x)

    def test_v5x_commander_frames(self):
        self.assertEqual(
            self.driver.v5x_query_version(),
            bytes.fromhex('22 21 B1 00 01 00 00 00 FF'),
        )
        self.assertEqual(
            self.driver.v5x_feed_paper(),
            bytes.fromhex('22 21 A3 00 02 00 05 00 41 FF'),
        )
        self.assertEqual(
            self.driver.v5x_retract_paper(),
            bytes.fromhex('22 21 A4 00 02 00 05 00 41 FF'),
        )
        self.assertEqual(
            self.driver.v5x_end_print(),
            bytes.fromhex('22 21 AD 00 01 00 00 00 00'),
        )
        self.assertEqual(
            self.driver.v5x_start_print(459),
            bytes.fromhex('22 21 A9 00 04 00 CB 01 30 00 00 00'),
        )

    def test_notification_parsing_b1_a1_a9_aa_and_flow_control(self):
        # 0xB1 firmware / head type
        self.driver._handle_notification(
            self.driver.make_v5x_command(0xb1, b'1.9.3.1.2\x00')
        )
        self.assertEqual(self.driver._v5x_firmware, '1.9.3.1.2')
        self.assertEqual(self.driver._v5x_head_type, 'gaoya')

        self.driver._handle_notification(
            self.driver.make_v5x_command(0xb1, b'1.9.3.1.1\x00')
        )
        self.assertEqual(self.driver._v5x_firmware, '1.9.3.1.1')
        self.assertEqual(self.driver._v5x_head_type, 'diya')

        # 0xA1 telemetry (task_state=1, battery=87, temp=63C, err_group=2, err_code=5)
        a1_payload = bytes([1, 0, 0, 87, 63, 0, 2, 5, 0, 0])
        self.driver._v5x_end_sent = False
        self.driver._v5x_done = False
        self.driver._handle_notification(self.driver.make_v5x_command(0xa1, a1_payload))
        self.assertEqual(
            self.driver._v5x_status,
            {
                'task_state': 1,
                'battery': 87,
                'temperature': 63,
                'error_group': 2,
                'error_code': 5,
            },
        )
        self.assertFalse(self.driver._v5x_done)

        # Stray idle 0xA1 before 0xAD does not mark done
        idle_payload = bytes([0, 0, 0, 87, 45, 0, 0, 0, 0, 0])
        self.driver._handle_notification(self.driver.make_v5x_command(0xa1, idle_payload))
        self.assertFalse(self.driver._v5x_done)

        # Idle 0xA1 after 0xAD marks done
        self.driver._v5x_end_sent = True
        self.driver._handle_notification(self.driver.make_v5x_command(0xa1, idle_payload))
        self.assertTrue(self.driver._v5x_done)

        # 0xA9 busy status (both CRC8+FF and 00 00 trailer)
        self.driver._handle_notification(bytes.fromhex('22 21 A9 00 01 00 01 07 FF'))
        self.assertEqual(self.driver._v5x_a9_status, 0x01)
        self.driver._handle_notification(bytes.fromhex('22 21 A9 00 01 00 01 00 00'))
        self.assertEqual(self.driver._v5x_a9_status, 0x01)
        self.driver._handle_notification(bytes.fromhex('22 21 A9 00 01 00 00 00 FF'))
        self.assertEqual(self.driver._v5x_a9_status, 0x00)

        # 0xAA completion
        self.driver._v5x_done = False
        self.driver._handle_notification(bytes.fromhex('22 21 AA 00 03 00 00 24 24 00'))
        self.assertTrue(self.driver._v5x_done)
        self.assertEqual(self.driver._v5x_aa_status, 0x00)

        self.driver._v5x_done = False
        self.driver._handle_notification(bytes.fromhex('22 21 AA 00 03 00 FC 25 00 00'))
        self.assertTrue(self.driver._v5x_done)
        self.assertEqual(self.driver._v5x_aa_status, 0xFC)

        # Flow-control pause / resume pairs
        pairs = [
            ('AA 01', 'AA 00'),
            ('51 78 AE 01 01 00 10 70 FF', '51 78 AE 01 01 00 00 00 FF'),
            ('22 21 A8 00 01 00 20 E0 FF', '22 21 A8 00 01 00 30 90 FF'),
            ('22 21 AE 01 01 00 10 70 FF', '22 21 AE 01 01 00 00 00 FF'),
            ('22 21 AE 00 01 00 00 00', '22 21 AE 00 01 00 10 00'),
        ]
        for pause_hex, resume_hex in pairs:
            self.driver._paused = False
            self.driver._handle_notification(bytes.fromhex(pause_hex))
            self.assertTrue(self.driver._paused, msg=pause_hex)
            self.driver._handle_notification(bytes.fromhex(resume_hex))
            self.assertFalse(self.driver._paused, msg=resume_hex)

    def test_density_mapping_and_thermal_step_down(self):
        self.driver.energy = None
        self.assertEqual(self.driver._v5x_compute_density(0.2), 93)

        expected_map = [
            (0x0000, 88),
            (0x4000, 90),
            (0x6000, 93),
            (0x8000, 93),
            (0xc000, 95),
            (0xffff, 98),
        ]
        for energy, expected in expected_map:
            self.driver.energy = energy
            self.assertEqual(self.driver._v5x_compute_density(0.2), expected)

        self.driver.energy = 0xffff
        self.driver._v5x_status = {'temperature': 59}
        self.assertEqual(self.driver._v5x_compute_density(0.8), 98)

        bands = [0.20, 0.45, 0.60, 0.80]
        cases = [
            (60, [48, 15, 15, 10]),
            (64, [48, 15, 15, 10]),
            (65, [36, 9, 5, 5]),
            (69, [36, 9, 5, 5]),
            (70, [22, 5, 3, 3]),
            (75, [22, 5, 3, 3]),
        ]
        for temp, expected_caps in cases:
            self.driver._v5x_status = {'temperature': temp}
            actual = [self.driver._v5x_compute_density(cov) for cov in bands]
            self.assertEqual(actual, expected_caps, msg=f'temp={temp}')

    def test_connect_queries_b1_without_polling_a3(self):
        created = []

        def make_client(address, timeout=10.0):
            client = FakeBleakClient(address, timeout=timeout)

            def on_write(cli, char, payload, response):
                if payload == self.driver.v5x_query_version():
                    cli.notify_cb(
                        self.driver.rx_characteristic,
                        self.driver.make_v5x_command(0xb1, b'1.9.3.1.2\x00'),
                    )

            client.on_write = on_write
            created.append(client)
            return client

        with patch('printer.BleakClient', side_effect=make_client):
            self.driver.connect('INSTAPRINT', '11:22:33:44:55:66')

        client = created[0]
        self.assertFalse(client.pair_called)
        self.assertEqual(self.driver._v5x_firmware, '1.9.3.1.2')
        self.assertEqual(self.driver._v5x_head_type, 'gaoya')
        self.assertEqual(len(client.writes), 1)
        self.assertEqual(
            client.writes[0],
            (self.driver.tx_characteristic, self.driver.v5x_query_version(), False),
        )
        # Ensure 0xA3 was never sent passively during connect
        self.assertFalse(any(w[1][2] == 0xa3 for w in client.writes if len(w[1]) > 2))

    def test_v5x_feed_and_retract(self):
        client = FakeBleakClient('11:22:33:44:55:66')
        client.is_connected = True
        self.driver.device = client
        self.driver.model = Models['INSTAPRINT']

        self.driver.feed_paper()
        self.driver.retract_paper()

        self.assertEqual(
            client.writes,
            [
                (self.driver.tx_characteristic, self.driver.v5x_feed_paper(), False),
                (self.driver.tx_characteristic, self.driver.v5x_retract_paper(), False),
            ],
        )

    def test_legacy_feed_and_retract(self):
        client = FakeBleakClient('11:22:33:44:55:66')
        client.is_connected = True
        self.driver.device = client
        self.driver.model = Models['GB01']

        async def fast_sleep(_delay):
            return None

        with patch('printer.asyncio.sleep', side_effect=fast_sleep):
            self.driver.feed_paper(64)
            self.driver.retract_paper(32)

        self.assertEqual(
            [w[1] for w in client.writes],
            [
                bytes(self.driver.make_command(0xa1, b'\x40\x00')),
                bytes(self.driver.make_command(0xa0, b'\x20\x00')),
            ],
        )

    def test_v5x_print_459_rows_busy_retry_settle_and_flow_control(self):
        client = FakeBleakClient('11:22:33:44:55:66')
        client.is_connected = True
        self.driver.device = client
        self.driver.model = Models['INSTAPRINT']
        self.driver._v5x_head_type = 'gaoya'
        self.driver.energy = 0x6000

        sleep_calls = []
        a9_attempts = 0
        ae03_chunks = []

        async def record_sleep(delay):
            sleep_calls.append(delay)
            # While paused on AE03, emit resume after two pause polls
            if self.driver._paused and len([s for s in sleep_calls if s == 0.05]) >= 2:
                client.notify_cb(self.driver.rx_characteristic, b'\xaa\x00')

        def on_write(cli, char, payload, response):
            nonlocal a9_attempts
            if char == self.driver.tx_characteristic and payload[0:2] == b'\x22\x21':
                opcode = payload[2]
                if opcode == 0xa9:
                    a9_attempts += 1
                    status = 0x01 if a9_attempts < 3 else 0x00
                    cli.notify_cb(
                        self.driver.rx_characteristic,
                        bytes([0x22, 0x21, 0xa9, 0x00, 0x01, 0x00, status, 0x00, 0xff]),
                    )
                elif opcode == 0xad:
                    cli.notify_cb(
                        self.driver.rx_characteristic,
                        bytes.fromhex('22 21 AA 00 03 00 00 24 24 00'),
                    )
            elif char == self.driver.data_characteristic:
                ae03_chunks.append((len(payload), response))
                if len(ae03_chunks) == 2:
                    cli.notify_cb(self.driver.rx_characteristic, b'\xaa\x01')

        client.on_write = on_write
        self.driver._handle_notification(
            self.driver.make_v5x_command(0xb1, b'1.9.3.1.2\x00')
        )
        def notify(_c, d):
            self.driver._handle_notification(d)
        client.notify_cb = notify

        # >40% black coverage (0xff = 100% black) with 459 rows
        pbm_bytes = make_pbm(384, 459, fill_byte=0xff)
        data = PrinterData(384, io.BytesIO(pbm_bytes))

        with patch('printer.asyncio.sleep', side_effect=record_sleep):
            self.driver._print_bitmap_v5x(data)

        self.assertEqual(a9_attempts, 3)
        # 200 ms settle after 0xA2 for gaoya >40% coverage, 0.4s busy retries
        self.assertIn(0.20, sleep_calls)
        self.assertEqual(sleep_calls.count(0.4), 2)
        # 459 * 48 = 22032 bytes -> 91 chunks of 240 + 1 chunk of 192
        self.assertEqual(len(ae03_chunks), 92)
        self.assertTrue(all(size == 240 and resp is False for size, resp in ae03_chunks[:-1]))
        self.assertEqual(ae03_chunks[-1], (192, False))
        self.assertTrue(all(size % 48 == 0 for size, _ in ae03_chunks))
        self.assertFalse(self.driver._paused)
        self.assertEqual(self.driver._v5x_aa_status, 0x00)

    def test_v5x_settle_60ms_when_low_coverage_or_diya(self):
        for head_type, fill in (('gaoya', 0x00), ('diya', 0xff)):
            client = FakeBleakClient('11:22:33:44:55:66')
            client.is_connected = True
            self.driver.device = client
            self.driver.model = Models['INSTAPRINT']
            self.driver._v5x_head_type = head_type
            client.notify_cb = lambda _c, d: self.driver._handle_notification(d)

            sleep_calls = []

            async def record_sleep(delay):
                sleep_calls.append(delay)

            def on_write(cli, char, payload, response):
                if char == self.driver.tx_characteristic and payload[0:2] == b'\x22\x21':
                    if payload[2] == 0xa9:
                        cli.notify_cb(
                            self.driver.rx_characteristic,
                            bytes.fromhex('22 21 A9 00 01 00 00 00 FF'),
                        )
                    elif payload[2] == 0xad:
                        cli.notify_cb(
                            self.driver.rx_characteristic,
                            bytes.fromhex('22 21 AA 00 03 00 00 24 24 00'),
                        )

            client.on_write = on_write
            data = PrinterData(384, io.BytesIO(make_pbm(384, 5, fill_byte=fill)))
            with patch('printer.asyncio.sleep', side_effect=record_sleep):
                self.driver._print_bitmap_v5x(data)

            self.assertEqual(sleep_calls[0], 0.06, msg=f'head={head_type}, fill={fill}')

    def test_v5x_aa_fc_raises_bleak_error(self):
        client = FakeBleakClient('11:22:33:44:55:66')
        client.is_connected = True
        self.driver.device = client
        self.driver.model = Models['INSTAPRINT']
        client.notify_cb = lambda _c, d: self.driver._handle_notification(d)

        async def fast_sleep(_delay):
            return None

        def on_write(cli, char, payload, response):
            if char == self.driver.tx_characteristic and payload[0:2] == b'\x22\x21':
                if payload[2] == 0xa9:
                    cli.notify_cb(
                        self.driver.rx_characteristic,
                        bytes.fromhex('22 21 A9 00 01 00 00 00 FF'),
                    )
                elif payload[2] == 0xad:
                    cli.notify_cb(
                        self.driver.rx_characteristic,
                        bytes.fromhex('22 21 AA 00 03 00 FC 25 00 00'),
                    )

        client.on_write = on_write
        data = PrinterData(384, io.BytesIO(make_pbm(384, 5, fill_byte=0x0f)))
        with patch('printer.asyncio.sleep', side_effect=fast_sleep):
            with self.assertRaises(BleakError) as ctx:
                self.driver._print_bitmap_v5x(data)
        self.assertIn('0xfc', str(ctx.exception).lower())

    def test_v5x_a9_persistent_busy_raises(self):
        client = FakeBleakClient('11:22:33:44:55:66')
        client.is_connected = True
        self.driver.device = client
        self.driver.model = Models['INSTAPRINT']
        client.notify_cb = lambda _c, d: self.driver._handle_notification(d)

        async def fast_sleep(_delay):
            return None

        def on_write(cli, char, payload, response):
            if char == self.driver.tx_characteristic and payload[0:2] == b'\x22\x21':
                if payload[2] == 0xa9:
                    cli.notify_cb(
                        self.driver.rx_characteristic,
                        bytes.fromhex('22 21 A9 00 01 00 01 07 FF'),
                    )

        client.on_write = on_write
        data = PrinterData(384, io.BytesIO(make_pbm(384, 5, fill_byte=0x0f)))
        with patch('printer.asyncio.sleep', side_effect=fast_sleep):
            with self.assertRaises(BleakError) as ctx:
                self.driver._print_bitmap_v5x(data)
        self.assertIn('0x01', str(ctx.exception))

    def test_cli_fake_dry_run_and_feed_retract_dump(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as tmpdir:
            pbm_path = os.path.join(tmpdir, 'test.pbm')
            with open(pbm_path, 'wb') as f:
                f.write(make_pbm(384, 10, fill_byte=0xff))

            # Copy minimal lang folder reference by running from repo_root or symlink?
            # printer.py checks 'www/lang' relative to CWD, so test in repo_root only if cleaned,
            # or verify via fake driver in tmpdir using subprocess in repo_root? Better: run in repo_root? No, avoid polluting repo_root!
            # Instead test PrinterDriver fake+dump directly in tmpdir and CLI subprocess with PYTHONPATH/cwd!
            old_cwd = os.getcwd()
            try:
                os.chdir(tmpdir)
                # 1. Fake + dry_run + dump print
                drv = PrinterDriver()
                drv.fake = True
                drv.dry_run = True
                drv.dump = True
                drv.model = Models['INSTAPRINT']
                with open(pbm_path, 'rb') as f:
                    drv.print(f)
                drv.unload()

                with open('traffic.dump', 'rb') as f:
                    dumped = f.read()
                expected_head = drv.v5x_set_density(93) + drv.v5x_start_print(10)
                expected_body = b'\x00' * (10 * 48)
                expected_tail = drv.v5x_end_print()
                self.assertEqual(dumped, expected_head + expected_body + expected_tail)

                # 2. Fake feed + retract dump
                os.remove('traffic.dump')
                drv2 = PrinterDriver()
                drv2.fake = True
                drv2.dump = True
                drv2.model = Models['INSTAPRINT']
                drv2.feed_paper()
                drv2.retract_paper()
                drv2.unload()

                with open('traffic.dump', 'rb') as f:
                    feed_retract_dump = f.read()
                self.assertEqual(
                    feed_retract_dump,
                    drv2.v5x_feed_paper() + drv2.v5x_retract_paper(),
                )
            finally:
                os.chdir(old_cwd)

        # CLI --help and --fake INSTAPRINT --feed (without positional file)
        res_feed = subprocess.run(
            [sys.executable, 'printer.py', '-f', 'INSTAPRINT', '--feed'],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_feed.returncode, 0, msg=res_feed.stderr)

        res_retract = subprocess.run(
            [sys.executable, 'printer.py', '-f', 'INSTAPRINT', '--retract'],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_retract.returncode, 0, msg=res_retract.stderr)

    def test_atkinson_python_cli_and_js(self):
        # 1. Python Atkinson dithering on P5 PGM (50% mid-gray 384x16)
        w, h = 384, 16
        pgm = f'P5\n{w} {h}\n255\n'.encode('ascii') + bytes([128] * (w * h))
        pbm_io = printer.pgm_to_atkinson_pbm(pgm)
        data = PrinterData(w, pbm_io)
        self.assertEqual(data.height, h)
        raw = data.data.getvalue()
        self.assertEqual(len(raw), (w // 8) * h)
        # Mid-gray must produce a mix of black (1) and white (0) bits
        ones = sum(bin(b).count('1') for b in raw)
        self.assertGreater(ones, w * h * 0.2)
        self.assertLess(ones, w * h * 0.8)

        # 2. CLI --dither atkinson with P5 PGM in fake dry-run mode
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as tmpdir:
            pgm_path = os.path.join(tmpdir, 'gray.pgm')
            with open(pgm_path, 'wb') as f:
                f.write(pgm)
            res = subprocess.run(
                [sys.executable, 'printer.py', '-f', 'INSTAPRINT', '-d', '--dither', 'atkinson', pgm_path],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)

        # 3. JS monoAtkinson in www/image.js
        js_code = (
            "const fs = require('fs');"
            "eval(fs.readFileSync('www/image.js', 'utf8'));"
            "const w = 16, h = 8;"
            "const gray = new Uint8ClampedArray(w * h).fill(128);"
            "const out = monoAtkinson(gray, w, h);"
            "const black = out.filter(v => v === 0).length;"
            "if (black <= 10 || black >= w * h - 10) process.exit(2);"
            "if (!out.every(v => v === 0 || v === 255)) process.exit(3);"
        )
        node_res = subprocess.run(
            ['node', '-e', js_code],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(node_res.returncode, 0, msg=node_res.stderr)

    def test_server_feed_and_retract_api(self):
        import server

        handler = object.__new__(server.PrinterServerHandler)
        mock_driver = PrinterDriver()
        mock_driver.fake = True
        mock_driver.model = Models['INSTAPRINT']
        self.addCleanup(mock_driver.unload)
        handler.printer = mock_driver

        calls = []
        mock_driver.feed_paper = lambda pixels=128: calls.append(('feed', pixels))
        mock_driver.retract_paper = lambda pixels=128: calls.append(('retract', pixels))

        for endpoint in ('/feed', '/retract'):
            body = json.dumps({'pixels': 64}).encode('utf-8')
            handler.path = endpoint
            handler.headers = {'Content-Length': str(len(body))}
            handler.rfile = io.BytesIO(body)
            handler.wfile = io.BytesIO()
            handler.send_response = lambda code: None
            handler.send_header = lambda k, v: None
            handler.end_headers = lambda: None
            handler.handle_api()
            self.assertEqual(handler.wfile.getvalue(), b'{}')

        self.assertEqual(calls, [('feed', 64), ('retract', 64)])


if __name__ == '__main__':
    unittest.main()
