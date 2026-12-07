import tempfile
import unittest
from qman.price_watch import watch_price_page

class PriceWatchTests(unittest.TestCase):
    def test_change_detected_without_claiming_prices(self):
        with tempfile.TemporaryDirectory() as d:
            kw=dict(provider='openai',url='https://openai.com/api/pricing/',dest_dir=d)
            first=watch_price_page(**kw,now=100,fetch=lambda _:b'price A')
            self.assertFalse(first['changed'])
            second=watch_price_page(**kw,now=110,fetch=lambda _:b'price B')
            self.assertTrue(second['changed'])
            self.assertFalse(second['numeric_pricing_verified'])
    def test_host_restriction(self):
        with self.assertRaises(ValueError):
            watch_price_page(provider='openai',url='https://evil.test/',dest_dir='/tmp',fetch=lambda _:b'ok')
