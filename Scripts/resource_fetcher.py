import hashlib
import ssl
import os
import json
import plistlib
import socket
import sys
import gzip
import zlib
import time
from functools import lru_cache

if sys.version_info >= (3, 0):
    from urllib.request import urlopen, Request
    from urllib.error import URLError
else:
    import urllib2
    from urllib2 import urlopen, Request, URLError

MAX_ATTEMPTS = 3
BUNDLED_CA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cacert.pem")


def _load_ca_file(context, ca_file):
    if not ca_file or not os.path.isfile(ca_file):
        return False
    try:
        context.load_verify_locations(cafile=ca_file)
        return True
    except Exception:
        return False


def _load_windows_cert_stores(context):
    """Trust certificates installed in the Windows ROOT and CA stores."""
    if not hasattr(ssl, "enum_certificates") or not hasattr(ssl, "DER_cert_to_PEM_cert"):
        return 0
    seen = set()
    pem_parts = []
    for store_name in ("ROOT", "CA"):
        try:
            entries = ssl.enum_certificates(store_name)
        except Exception:
            continue
        for entry in entries:
            try:
                cert_bytes, encoding, _trust = entry
            except Exception:
                continue
            if encoding != "x509_asn" or not cert_bytes or cert_bytes in seen:
                continue
            seen.add(cert_bytes)
            try:
                pem_parts.append(ssl.DER_cert_to_PEM_cert(cert_bytes))
            except Exception:
                continue
    if not pem_parts:
        return 0
    try:
        context.load_verify_locations(cadata="".join(pem_parts))
        return len(pem_parts)
    except Exception:
        return 0


@lru_cache(maxsize=1)
def get_ssl_context():
    context = ssl.create_default_context()
    # Use the bundled Mozilla CA bundle so HTTPS works even when the Python
    # installation has an empty or outdated default trust store.
    _load_ca_file(context, BUNDLED_CA_FILE)
    try:
        import certifi
    except ModuleNotFoundError as error:
        if error.name != "certifi":
            raise
    else:
        try:
            _load_ca_file(context, certifi.where())
        except Exception:
            pass
    # On Windows, also honor root certificates installed by the system or an
    # organization (proxies, corporate networks, etc.).
    _load_windows_cert_stores(context)
    return context


class ResourceFetcher:
    def __init__(self, headers=None):
        self.request_headers = headers or {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        }
        self.buffer_size = 16 * 1024

    def _make_request(self, resource_url, timeout=10, accept_encoding=True):
        try:
            headers = dict(self.request_headers)
            if accept_encoding:
                headers["Accept-Encoding"] = "gzip, deflate"
            
            return urlopen(Request(resource_url, headers=headers), timeout=timeout, context=get_ssl_context())
        except socket.timeout as e:
            print("Timeout error: {}".format(e))
        except ssl.SSLError as e:
            print("SSL error: {}".format(e))
        except (URLError, socket.gaierror) as e:
            print("Connection error: {}".format(e))
        except Exception as e:
            print("Request failed: {}".format(e))

        return None

    def fetch_and_parse_content(self, resource_url, content_type=None):
        attempt = 0
        response = None

        while attempt < 3:
            response = self._make_request(resource_url)

            if not response:
                attempt += 1
                print("Failed to fetch content from {}. Retrying...".format(resource_url))
                continue

            if response.getcode() == 200:
                break

            attempt += 1

        if not response:
            print("Failed to fetch content from {}".format(resource_url))
            return None
        
        content = response.read()

        if response.info().get("Content-Encoding") == "gzip" or content.startswith(b"\x1f\x8b"):
            try:
                content = gzip.decompress(content)
            except Exception as e:
                print("Failed to decompress gzip content: {}".format(e))
        elif response.info().get("Content-Encoding") == "deflate":
            try:
                content = zlib.decompress(content)
            except Exception as e:
                print("Failed to decompress deflate content: {}".format(e))
        
        try:
            if content_type == "json":
                return json.loads(content)
            elif content_type == "plist":
                return plistlib.loads(content)
            else:
                return content.decode("utf-8")
        except Exception as e:
            print("Error parsing content as {}: {}".format(content_type, e))
            
        return None

    def _download_with_progress(self, response, local_file):
        sha256 = hashlib.sha256()
        show_progress = sys.stdout.isatty()
        content_encoding = (response.info().get("Content-Encoding") or "").lower()
        total_size = response.getheader("Content-Length")
        if total_size and content_encoding not in ("gzip", "deflate"):
            total_size = int(total_size)
        else:
            total_size = None
        bytes_downloaded = 0
        last_time = time.monotonic()
        last_progress = last_time
        last_bytes = 0
        speeds = []

        speed_str = "-- KB/s"

        # Transparently decompress HTTP transport encoding (gzip/deflate) so
        # saved files contain the actual payload, not compressed bytes.
        if content_encoding == "gzip":
            stream = gzip.GzipFile(fileobj=response)
        elif content_encoding == "deflate":
            raw = response.read()
            try:
                data = zlib.decompress(raw, -zlib.MAX_WBITS)
            except Exception:
                data = zlib.decompress(raw)
            # Feed decompressed data through the same loop logic.
            for i in range(0, len(data), self.buffer_size):
                chunk = data[i:i + self.buffer_size]
                local_file.write(chunk)
                sha256.update(chunk)
                bytes_downloaded += len(chunk)
            if show_progress:
                print()
            return sha256.hexdigest()
        else:
            stream = response

        while True:
            chunk = stream.read(self.buffer_size)
            if not chunk:
                break
            local_file.write(chunk)
            sha256.update(chunk)
            bytes_downloaded += len(chunk)
            
            if not show_progress:
                continue
            current_time = time.monotonic()
            if current_time - last_progress < 0.1 and bytes_downloaded != total_size:
                continue
            last_progress = current_time
            time_diff = current_time - last_time
            
            if time_diff > 0.5:
                current_speed = (bytes_downloaded - last_bytes) / time_diff
                speeds.append(current_speed)
                if len(speeds) > 5:
                    speeds.pop(0)
                avg_speed = sum(speeds) / len(speeds)
                
                if avg_speed < 1024*1024:
                    speed_str = "{:.1f} KB/s".format(avg_speed/1024)
                else:
                    speed_str = "{:.1f} MB/s".format(avg_speed/(1024*1024))
                
                last_time = current_time
                last_bytes = bytes_downloaded
            
            if total_size:
                percent = int(bytes_downloaded / total_size * 100)
                bar_length = 40
                filled = int(bar_length * bytes_downloaded / total_size)
                bar = "#" * filled + "-" * (bar_length - filled)
                progress = "{} [{}] {:3d}% {:.1f}/{:.1f}MB".format(speed_str, bar, percent, bytes_downloaded/(1024*1024), total_size/(1024*1024))
            else:
                progress = "{} {:.1f}MB downloaded".format(speed_str, bytes_downloaded/(1024*1024))
            
            print(progress.ljust(80), end="\r", flush=True)
            
        if show_progress:
            print()
        return sha256.hexdigest()

    def download_and_save_file(self, resource_url, destination_path, sha256_hash=None):
        attempt = 0

        while attempt < MAX_ATTEMPTS:
            attempt += 1
            response = self._make_request(resource_url)

            if not response:
                if attempt < MAX_ATTEMPTS:
                    print("Failed to fetch content from {}. Retrying ({}/{})...".format(resource_url, attempt, MAX_ATTEMPTS))
                    time.sleep(1)
                continue

            status = getattr(response, "status", None) or response.getcode()
            if status != 200:
                print("HTTP {} while downloading {}.".format(status, resource_url))
                try:
                    response.close()
                except Exception:
                    pass
                if attempt < MAX_ATTEMPTS:
                    print("Retrying ({}/{})...".format(attempt, MAX_ATTEMPTS))
                    time.sleep(1)
                continue

            try:
                with open(destination_path, "wb") as local_file:
                    downloaded_hash = self._download_with_progress(response, local_file)
            except Exception as e:
                print("Error while downloading {}: {}".format(resource_url, e))
                if os.path.exists(destination_path):
                    try:
                        os.remove(destination_path)
                    except Exception:
                        pass
                if attempt < MAX_ATTEMPTS:
                    print("Retrying ({}/{})...".format(attempt, MAX_ATTEMPTS))
                    time.sleep(1)
                continue
            finally:
                try:
                    response.close()
                except Exception:
                    pass

            if os.path.exists(destination_path) and os.path.getsize(destination_path) > 0:
                if sha256_hash:
                    print("Verifying SHA256 checksum...")
                    if downloaded_hash.lower() == sha256_hash.lower():
                        print("Checksum verified successfully.")
                        return True
                    else:
                        print("Checksum mismatch for {} (expected {}, got {}). Removing file and retrying...".format(
                            resource_url, sha256_hash, downloaded_hash))
                        os.remove(destination_path)
                        if attempt < MAX_ATTEMPTS:
                            time.sleep(1)
                        continue
                else:
                    print("No SHA256 hash provided. Downloading file without verification.")
                    return True

            if os.path.exists(destination_path):
                os.remove(destination_path)

            if attempt < MAX_ATTEMPTS:
                print("Download failed for {}. Retrying ({}/{})...".format(resource_url, attempt, MAX_ATTEMPTS))
                time.sleep(1)

        print("Failed to download {} after {} attempts.".format(resource_url, MAX_ATTEMPTS))
        return False
