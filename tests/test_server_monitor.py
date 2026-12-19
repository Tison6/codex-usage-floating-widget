"""Exercise server sample failures through the polling entry point."""

import base64
import json
import socket
import unittest
from unittest.mock import Mock, patch

from core.server_monitor import SingleLinuxServerWorker, SingleWindowsServerWorker


class LinuxServerSamplingTests(unittest.TestCase):
    def run_sample(self, output):
        worker = SingleLinuxServerWorker({"id": "sample", "key_path": "unused"})
        client = Mock()
        client.exec_command.return_value = (Mock(), Mock(), Mock())
        client.exec_command.return_value[1].read.return_value = output
        samples = []
        statuses = []

        def receive(server_id, stats):
            samples.append(stats)
            worker._running = False

        worker.stats_updated.connect(receive)
        worker.status_updated.connect(lambda server_id, status: statuses.append(status))
        with patch("core.server_monitor.paramiko.SSHClient", return_value=client), \
                patch("core.server_monitor.configure_host_identity"), \
                patch("core.server_monitor.paramiko.RSAKey.from_private_key_file"):
            worker.run()
        client.close.assert_called_once()
        return samples, statuses

    def test_bad_samples_publish_error_and_never_connected(self):
        for payload in (b"", b"invalid", b"[]", b'{"error":"sample failed"}',
                        b'{"cpu":10}',
                        json.dumps(dict(cpu=float("nan"), mem_used=1, mem_total=2,
                                        mem_pct=50, disk_free=1, disk_total=2)).encode()):
            with self.subTest(payload=payload):
                samples, statuses = self.run_sample(payload)
                self.assertEqual(statuses, ["connecting", "error"])
                self.assertEqual(samples[0]["status"], "error")
                self.assertEqual(samples[0]["cpu"], -1)

    def test_complete_sample_connects_after_validation(self):
        payload = dict(cpu=12.5, mem_used=1, mem_total=2, mem_pct=50,
                       disk_free=20, disk_total=40, disk_str="20G")
        samples, statuses = self.run_sample(json.dumps(payload).encode())
        self.assertEqual(statuses, ["connecting", "connected"])
        self.assertEqual(samples[0]["cpu"], 12.5)
        self.assertEqual(samples[0]["disk_str"], "20G")


class WindowsServerStreamingTests(unittest.TestCase):
    def test_busy_time_increment_sampling_for_nodes_90_to_92(self):
        for server_id in ("90", "91", "92", "quad", "e5", "8375c"):
            with self.subTest(server_id=server_id):
                worker = SingleWindowsServerWorker({"id": server_id}, interval=2)
                client = Mock()
                stream = Mock()
                stream.readline.return_value = '"timestamp","27.125000","1234"'
                client.exec_command.return_value = (Mock(), stream, Mock())
                samples = []

                def receive_sample(_server_id, stats):
                    samples.append(stats)
                    worker.stop()

                worker.stats_updated.connect(receive_sample)
                with patch("core.server_monitor.paramiko.SSHClient", return_value=client), \
                        patch("core.server_monitor.configure_host_identity"), \
                        patch.object(worker, "_query_wmic_stats"):
                    worker.run()

                command = client.exec_command.call_args.args[0]
                encoded = command.rsplit(" ", 1)[1]
                script = base64.b64decode(encoded).decode("utf-16le")
                self.assertIn("Win32_PerfRawData_Counters_ProcessorInformation", script)
                self.assertIn("Timestamp_Sys100NS", script)
                self.assertIn("$elapsed - $idle", script)
                self.assertIn("Start-Sleep -Seconds 2", script)
                self.assertIn("$PID", script)
                self.assertEqual(samples[0]["cpu"], 27.125)
                self.assertEqual(samples[0]["status"], "connected")
                self.assertEqual(worker._sampling_pid, 1234)

    def test_8375c_configured_id_uses_busy_time_increment(self):
        worker = SingleWindowsServerWorker({"id": "8375c"}, interval=2)
        client = Mock()
        stream = Mock()
        stream.readline.side_effect = [
            '"(PDH-CSV 4.0)","counter"', '"timestamp","32.546740"']
        client.exec_command.return_value = (Mock(), stream, Mock())
        samples = []
        worker.cpu_updated.connect(lambda sid, value: samples.append((sid, value)))
        worker.stats_updated.connect(lambda sid, stats: worker.stop())
        with patch("core.server_monitor.paramiko.SSHClient", return_value=client), \
                patch("core.server_monitor.configure_host_identity"), \
                patch.object(worker, "_query_wmic_stats"):
            worker.run()
        command = client.exec_command.call_args.args[0]
        script = base64.b64decode(command.rsplit(" ", 1)[1]).decode("utf-16le")
        self.assertIn("Win32_PerfRawData_Counters_ProcessorInformation", script)
        self.assertIn("Timestamp_Sys100NS", script)
        self.assertEqual(samples, [("8375c", 32.546740)])
        self.assertEqual(worker._last_stats["cpu"], 32.546740)

    def test_invalid_stream_cannot_keep_stale_cpu_connected(self):
        for line in ('"sample","nan"', '"sample","invalid"', '"header"'):
            with self.subTest(line=line):
                worker = SingleWindowsServerWorker({"id": "sample", "host": "example.invalid"})
                client = Mock()
                stream = Mock()
                stream.readline.return_value = line
                client.exec_command.return_value = (Mock(), stream, Mock())
                samples = []

                def receive(server_id, value):
                    samples.append(value)
                    worker._running = False

                worker.cpu_updated.connect(receive)
                with patch("core.server_monitor.paramiko.SSHClient", return_value=client), \
                        patch("core.server_monitor.configure_host_identity"), \
                        patch("core.server_monitor.time.monotonic", side_effect=[0, 1, 16]), \
                        patch.object(worker, "_query_wmic_stats"):
                    worker.run()
                self.assertEqual(samples, [-1.0])
                self.assertEqual(worker._last_stats["status"], "error")

    def test_stream_end_reconnects_and_recovers_cpu_updates(self):
        worker = SingleWindowsServerWorker({"id": "sample", "host": "example.invalid"})
        clients = [Mock(), Mock()]
        streams = [Mock(), Mock()]
        streams[0].readline.return_value = ""
        streams[1].readline.return_value = '"sample","42.5"'
        for client, stream in zip(clients, streams):
            client.exec_command.return_value = (Mock(), stream, Mock())
        samples = []

        def receive(server_id, value):
            samples.append(value)
            if value >= 0:
                worker._running = False

        worker.cpu_updated.connect(receive)
        with patch("core.server_monitor.paramiko.SSHClient", side_effect=clients), \
                patch("core.server_monitor.configure_host_identity"), \
                patch("core.server_monitor.time.sleep"), \
                patch.object(worker, "_query_wmic_stats"):
            worker.run()
        self.assertEqual(samples, [-1.0, 42.5])
        self.assertEqual(worker._last_stats["status"], "connected")
        self.assertEqual(worker._last_stats["connection_error"], "")
        for client in clients:
            client.close.assert_called_once()

    def test_stream_end_and_timeout_mark_offline_with_bounded_read(self):
        for result in ("", socket.timeout("stalled")):
            with self.subTest(result=type(result).__name__):
                worker = SingleWindowsServerWorker({"id": "sample", "host": "example.invalid"})
                client = Mock()
                stream = Mock()
                stream.readline.side_effect = [result]
                client.exec_command.return_value = (Mock(), stream, Mock())
                samples = []

                def receive(server_id, stats):
                    samples.append(stats)
                    worker._running = False

                worker.stats_updated.connect(receive)
                with patch("core.server_monitor.paramiko.SSHClient", return_value=client), \
                        patch("core.server_monitor.configure_host_identity"), \
                        patch.object(worker, "_query_wmic_stats"):
                    worker.run()
                self.assertEqual(len(samples), 1)
                self.assertEqual(samples[0]["status"], "error")
                self.assertEqual(samples[0]["cpu"], -1)
                self.assertEqual(client.exec_command.call_args.kwargs["timeout"], 15)
                client.close.assert_called_once()

    def test_stop_during_read_does_not_publish_late_cpu_sample(self):
        worker = SingleWindowsServerWorker({"id": "sample", "host": "example.invalid"})
        client = Mock()
        stream = Mock()

        def finish_after_stop():
            worker.stop()
            return '"sample","90"'

        stream.readline.side_effect = finish_after_stop
        client.exec_command.return_value = (Mock(), stream, Mock())
        samples = []
        worker.cpu_updated.connect(lambda server_id, value: samples.append(value))
        with patch("core.server_monitor.paramiko.SSHClient", return_value=client), \
                patch("core.server_monitor.configure_host_identity"), \
                patch.object(worker, "_query_wmic_stats"):
            worker.run()
        self.assertEqual(samples, [])
