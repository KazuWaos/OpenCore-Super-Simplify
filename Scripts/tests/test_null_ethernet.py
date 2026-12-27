import unittest
import os
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from Scripts.datasets.kext_data import kexts
from Scripts.resource_fetcher import ResourceFetcher

class TestNullEthernetDownload(unittest.TestCase):
    def test_null_ethernet_url_and_zip_contains_kext(self):
        null_kext = next((k for k in kexts if k.name == "NullEthernet"), None)
        self.assertIsNotNone(null_kext, "NullEthernet kext definition not found")
        url = null_kext.download_info.get("url")
        sha256 = null_kext.download_info.get("sha256")
        self.assertTrue(url, "NullEthernet download URL is empty")
        self.assertTrue(sha256, "NullEthernet sha256 is missing")

        fetcher = ResourceFetcher()
        with tempfile.TemporaryDirectory() as td:
            zip_path = os.path.join(td, "NullEthernet.zip")
            ok = fetcher.download_and_save_file(url, zip_path, sha256)
            self.assertTrue(ok, f"Failed to download NullEthernet from {url}")
            self.assertTrue(os.path.exists(zip_path), "Downloaded zip was not saved")
            self.assertGreater(os.path.getsize(zip_path), 0, "Downloaded zip is empty")
            with zipfile.ZipFile(zip_path) as z:
                names = z.namelist()
            self.assertTrue(any(name.endswith("NullEthernet.kext/Contents/Info.plist") for name in names),
                            f"Downloaded archive does not contain NullEthernet.kext: {names[:10]}")

if __name__ == "__main__":
    unittest.main()
