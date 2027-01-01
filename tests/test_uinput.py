import unittest
from unittest.mock import DEFAULT, Mock, patch

from evdev import InputEvent, UInputError, ecodes, ff

from hhd.controller.virtual import uinput


class UInputRumbleTest(unittest.TestCase):
    def test_expired_request_does_not_interrupt_following_events(self):
        for operation, code in (
            ("begin_upload", ecodes.UI_FF_UPLOAD),
            ("end_upload", ecodes.UI_FF_UPLOAD),
            ("begin_erase", ecodes.UI_FF_ERASE),
            ("end_erase", ecodes.UI_FF_ERASE),
        ):
            with self.subTest(operation=operation):
                pad = uinput.UInputDevice()
                pad.fd = 1
                pad.dev = Mock()
                upload = ff.UInputUpload()
                upload.effect.type = ecodes.FF_RUMBLE
                upload.effect.u.ff_rumble_effect.strong_magnitude = 0xFFFF
                pad.dev.begin_upload.return_value = upload
                getattr(pad.dev, operation).side_effect = [
                    UInputError("expired"),
                    DEFAULT,
                ]
                pad.dev.read.return_value = [
                    InputEvent(0, 0, ecodes.EV_UINPUT, code, 1),
                    InputEvent(0, 0, ecodes.EV_UINPUT, ecodes.UI_FF_UPLOAD, 2),
                    InputEvent(0, 0, ecodes.EV_FF, 0, 1),
                ]
                with (
                    patch.object(uinput, "can_read", side_effect=[True, False]),
                    self.assertLogs(uinput.logger, level="WARNING"),
                ):
                    events = pad.produce([1])

                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["strong_magnitude"], 1.0)
                pad.dev.end_upload.assert_called_with(upload)
