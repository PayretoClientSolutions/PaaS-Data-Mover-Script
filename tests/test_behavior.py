import importlib
import io
import logging
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import paramiko

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main
from fetcher import Fetcher
from models import BIPSummary, EmailConfig, FileResult, SFTPConfig
from sender import Sender

fetcher_module = importlib.import_module("fetcher.fetcher")
sender_module = importlib.import_module("sender.sender")


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        if tz is None:
            raise AssertionError("Expected a timezone-aware clock")
        return cls(2026, 8, 11, 14, 5, 9, tzinfo=UTC).astimezone(tz)


class BehaviorRegressionTests(unittest.TestCase):
    def test_sftp_key_size_validation(self):
        fetcher = Fetcher.__new__(Fetcher)
        fetcher.hostname = "sftp.example.com"
        fetcher.port = 22
        fetcher.username = "test"
        fetcher.path_to_key = "test-key"
        fetcher.key_passphrase = ""
        fetcher.bip_name = "TEST"
        fetcher.remote_path = "/REPORTS"
        fetcher.target_file_type = ".csv"
        fetcher.email_sender = MagicMock()

        for key_class, bits, expected_status in (
            (paramiko.RSAKey, 4096, "no_files"),
            (paramiko.RSAKey, 2048, "failed"),
            (paramiko.Ed25519Key, 256, "no_files"),
        ):
            key = MagicMock(spec_set=key_class)
            key.get_bits.return_value = bits
            with (
                self.subTest(key_class=key_class.__name__, bits=bits),
                patch.object(paramiko, "SSHClient") as ssh,
                patch.object(paramiko.RSAKey, "from_private_key_file") as load_rsa,
                patch.object(
                    paramiko.Ed25519Key, "from_private_key_file", return_value=key
                ),
            ):
                if key_class is paramiko.RSAKey:
                    load_rsa.return_value = key
                else:
                    load_rsa.side_effect = paramiko.SSHException("Not an RSA key")

                client = ssh.return_value
                client.open_sftp.return_value.listdir.return_value = []
                summary = fetcher.fetch_files()

                self.assertEqual(summary.status, expected_status)
                if expected_status == "failed":
                    client.connect.assert_not_called()
                else:
                    client.connect.assert_called_once()
                    self.assertIs(client.connect.call_args.kwargs["pkey"], key)
                if key_class is paramiko.Ed25519Key:
                    key.get_bits.assert_not_called()

    def test_public_model_exports_are_unchanged(self):
        self.assertIsNotNone(BIPSummary)
        self.assertIsNotNone(EmailConfig)
        self.assertIsNotNone(FileResult)
        self.assertIsNotNone(SFTPConfig)

    def test_timestamps_keep_local_wall_clock_format(self):
        expected = (
            datetime(2026, 8, 11, 14, 5, 9, tzinfo=UTC)
            .astimezone()
            .strftime("%Y-%m-%d %H:%M:%S")
        )
        with (
            patch.object(main, "datetime", FixedDateTime),
            patch.object(fetcher_module, "datetime", FixedDateTime),
        ):
            self.assertEqual(main._now_str(), expected)
            self.assertEqual(Fetcher._now_str(), expected)
            self.assertIn(
                f"Generated on: {expected}",
                main._build_summary_html([]),
            )

    def test_named_logger_preserves_configured_output_text(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(levelname)s - %(message)s"))
        root_logger = logging.getLogger()
        previous_handlers = root_logger.handlers[:]
        previous_level = root_logger.level

        try:
            root_logger.handlers = [handler]
            root_logger.setLevel(logging.INFO)
            main.logger.info("Script started.")
        finally:
            root_logger.handlers = previous_handlers
            root_logger.setLevel(previous_level)

        self.assertEqual(stream.getvalue(), "INFO - Script started.\n")

    def test_notification_failure_is_logged_and_suppressed(self):
        email_sender = MagicMock()
        email_sender.send.side_effect = RuntimeError("smtp down")

        with self.assertLogs(main.logger, level="ERROR") as captured:
            main._safe_notify(email_sender, subject="subject", body="body")

        self.assertEqual(
            captured.output,
            ["ERROR:main:Failed to send notification email: smtp down"],
        )

    def test_upload_failure_retains_file_and_returns_false(self):
        fetcher = Fetcher.__new__(Fetcher)
        fetcher.email_sender = MagicMock()
        fetcher.bip_name = "TEST"
        bucket = MagicMock()
        bucket.blob.return_value.upload_from_filename.side_effect = RuntimeError(
            "upload failed"
        )

        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / "report.csv"
            file_path.write_text("data", encoding="utf-8")

            with (
                patch.object(Fetcher, "_now_str", return_value="2026-08-11 14:05:09"),
                self.assertLogs(fetcher_module.logger, level="ERROR"),
            ):
                result = fetcher._upload_file_to_gcs(file_path, bucket)

            self.assertFalse(result)
            self.assertTrue(file_path.exists())

        fetcher.email_sender.send.assert_called_once_with(
            subject="[2026-08-11 14:05:09] [TEST] Upload failed",
            body="Failed to upload file report.csv: upload failed",
        )

    def test_fetcher_failure_still_returns_failed_summary(self):
        email_sender = MagicMock()

        with (
            patch.object(main, "Fetcher", side_effect=RuntimeError("fetch failed")),
            patch.object(main, "_now_str", return_value="2026-08-11 14:05:09"),
            self.assertLogs(main.logger, level="ERROR"),
        ):
            summary = main.fetch_and_move(
                bip_name="TEST",
                sc_dct={},
                path_to_gcs_file=Path("config/gcs.json"),
                email_sender=email_sender,
            )

        self.assertEqual(summary.status, "failed")
        self.assertEqual(summary.bip_name, "TEST")
        self.assertEqual(summary.files_found, 0)
        email_sender.send.assert_called_once_with(
            subject="[2026-08-11 14:05:09] [TEST] Fetcher error",
            body="Error occurred while running Fetcher for TEST: fetch failed",
        )

    def test_unreadable_attachment_is_skipped_before_sending(self):
        sender = Sender(
            EmailConfig(
                host="smtp.example.com",
                port=587,
                from_addr="from@example.com",
                to_addrs=["to@example.com"],
            )
        )
        connection = MagicMock()
        server = connection.__enter__.return_value

        with (
            patch.object(sender, "_connect", return_value=connection),
            self.assertLogs(sender_module.logger, level="WARNING") as captured,
        ):
            sender.send(
                subject="Subject",
                body="Body",
                attachments=[Path("missing-attachment.txt")],
            )

        self.assertIn(
            "Failed to attach file missing-attachment.txt", captured.output[0]
        )
        server.send_message.assert_called_once()


if __name__ == "__main__":
    unittest.main()
