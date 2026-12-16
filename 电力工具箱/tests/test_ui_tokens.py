import unittest
from unittest.mock import patch

from toolbox.ui import tokens


TOOLBOX_TEST_TAGS = ()


class UiTokenTests(unittest.TestCase):
    def test_logical_dimensions_scale_at_supported_dpis(self):
        for scale, card, label, rail in ((1, 16, 112, 320), (1.25, 20, 140, 400),
                                         (1.5, 24, 168, 480), (2, 32, 224, 640)):
            with self.subTest(scale=scale), patch.object(tokens, "window_scale", return_value=scale):
                self.assertEqual(tokens.px(None, tokens.CARD_PAD), card)
                self.assertEqual(tokens.px(None, tokens.FORM_LABEL_W), label)
                self.assertEqual(tokens.px(None, tokens.RAIL_WIDTH), rail)
