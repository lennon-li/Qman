import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from qman.catalog_refresh import normalize, refresh
from qman.model_inventory import inventory

class CatalogTests(unittest.TestCase):
    def test_provider_normalization_is_not_entitlement(self):
        for provider, payload in (
            ('openai', {'data':[{'id':'gpt-example'}]}),
            ('anthropic', {'data':[{'id':'claude-example'}], 'has_more':False}),
            ('google', {'models':[{'name':'models/gemini-example','supportedGenerationMethods':['generateContent']}]}),
            ('github', {'data':[{'id':'owner/model'}]})):
            with self.subTest(provider=provider):
                row=normalize(provider,payload)[0]
                self.assertFalse(row['account_access_verified'])
                self.assertFalse(row['pricing_verified'])
    def test_duplicate_and_empty_fail(self):
        with self.assertRaises(ValueError): normalize('openai',{'data':[]})
        with self.assertRaises(ValueError): normalize('openai',{'data':[{'id':'x'},{'id':'x'}]})
    def test_refresh_snapshot_and_age(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.dict('os.environ',{'QMAN_TEST_KEY':'test-credential'}):
                with patch('qman.catalog_refresh.fetch_catalog',return_value=normalize('openai',{'data':[{'id':'test-model'}]})):
                    result=refresh('openai',api_key_env='QMAN_TEST_KEY',dest_dir=d,now=100)
            self.assertEqual(result['models'],1)
            seen=inventory(provider='openai',catalog_dir=d,now=101)
            self.assertEqual(seen['provider_catalog'][0]['status'],'fresh')
            self.assertEqual(seen['provider_catalog'][0]['last_verified_utc_epoch'],100)
            stale=inventory(provider='openai',catalog_dir=d,now=90000)
            self.assertEqual(stale['provider_catalog'][0]['status'],'stale')
            self.assertEqual(stale['provider_catalog'][0]['models'][0]['model_id'],'test-model')
    def test_failed_refresh_preserves_snapshot(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'openai.json'
            p.write_text('previous-good-snapshot')
            with patch.dict('os.environ',{'QMAN_TEST_KEY':'test-credential'}):
                with patch('qman.catalog_refresh.fetch_catalog',side_effect=ValueError('unavailable')):
                    with self.assertRaises(ValueError):
                        refresh('openai',api_key_env='QMAN_TEST_KEY',dest_dir=d)
            self.assertEqual(p.read_text(),'previous-good-snapshot')
    def test_missing_key_fails_closed(self):
        with patch.dict('os.environ',{},clear=True):
            with self.assertRaises(ValueError):
                refresh('openai',api_key_env='QMAN_TEST_KEY',dest_dir='/tmp/not-used')
