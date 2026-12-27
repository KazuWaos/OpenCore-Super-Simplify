from Scripts import github
from Scripts import kext_maestro
from Scripts import integrity_checker
from Scripts import resource_fetcher
from Scripts import utils
import os
import shutil
import subprocess
import platform
import tempfile

os_name = platform.system()

class gatheringFiles:
    def __init__(self):
        self.utils = utils.Utils()
        self.github = github.Github()
        self.kext = kext_maestro.KextMaestro()
        self.fetcher = resource_fetcher.ResourceFetcher()
        self.integrity_checker = integrity_checker.IntegrityChecker()
        self.dortania_builds_url = "https://raw.githubusercontent.com/dortania/build-repo/builds/latest.json"
        self.ocbinarydata_url = "https://github.com/acidanthera/OcBinaryData/archive/refs/heads/master.zip"
        self.amd_vanilla_patches_url = "https://raw.githubusercontent.com/laobamac/AMD_Vanilla/refs/heads/master/patches.plist"
        self.aquantia_macos_patches_url = "https://raw.githubusercontent.com/CaseySJ/Aquantia-macOS-Patches/refs/heads/main/CaseySJ-Aquantia-Patch-Sets-1-and-2.plist"
        self.hyper_threading_patches_url = "https://github.com/b00t0x/CpuTopologyRebuild/raw/refs/heads/master/patches_ht.plist"
        try:
            from Scripts.paths import get_bundle_dir, get_app_dir
            bundle_dir = get_bundle_dir()
            app_dir = get_app_dir()
        except Exception:
            bundle_dir = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
            app_dir = bundle_dir
        self.app_dir = app_dir
        self.ock_files_dir = os.path.join(bundle_dir, "OCK_Files")
        history_dir = getattr(self, 'app_dir', self.ock_files_dir)
        self.download_history_file = os.path.join(history_dir, "ock_files_history.json")

    @staticmethod
    def _force_dortania_release_url(url):
        # latest.json may contain stale mirror URLs (e.g. la-comunidad/build-oc)
        # whose assets return 404. The build tag/asset belongs to dortania/build-repo.
        import re
        if not isinstance(url, str):
            return url
        match = re.match(r"^(https?://github\.com/)[^/]+/[^/]+(/releases/download/.+)$", url)
        if match:
            return match.group(1) + "dortania/build-repo" + match.group(2)
        return url

    @classmethod
    def _normalize_release_url(cls, url):
        # Map known stale fork/mirror URLs back to the canonical release host
        # without rewriting unrelated custom kext download URLs.
        if not isinstance(url, str):
            return url
        for stale_prefix in (
            "https://github.com/la-comunidad/build-oc/releases/download/",
            "http://github.com/la-comunidad/build-oc/releases/download/",
        ):
            if url.startswith(stale_prefix):
                return "https://github.com/dortania/build-repo/releases/download/" + url[len(stale_prefix):]
        return url

    def _candidate_download_urls(self, url):
        candidates = []
        for candidate in (url, self._normalize_release_url(url), self._force_dortania_release_url(url)):
            if candidate and candidate not in candidates:
                candidates.append(candidate)
        return candidates

    def _load_download_history(self):
        history_data = self.utils.read_file(self.download_history_file)
        return {item["product_name"]: item for item in history_data if item.get("product_name")} if isinstance(history_data, list) else {}
    
    def _save_download_history(self, local_download_history, product_name, product_id, product_url, sha256_hash):
        history_item = {
            "product_name": product_name, 
            "id": product_id,
            "url": product_url,
            "sha256": sha256_hash
        }
        
        self.utils.create_folder(os.path.dirname(self.download_history_file))
        updated_history = {**local_download_history, product_name: history_item}
        sorted_history = sorted(updated_history.values(), key=lambda x: x.get("product_name", ""))
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(self.download_history_file), suffix=".json", delete=False) as history_file:
            temporary_history_path = history_file.name
        try:
            self.utils.write_file(temporary_history_path, sorted_history)
            os.replace(temporary_history_path, self.download_history_file)
        except OSError as error:
            raise OSError("Could not save download history for {} to {}: {}".format(product_name, self.download_history_file, error)) from error
        finally:
            if os.path.exists(temporary_history_path):
                os.remove(temporary_history_path)
        local_download_history[product_name] = history_item

    def fetch_latest_products_info(self, kexts):
        latest_products = {}
        try:
            dortania_builds_data = self.fetcher.fetch_and_parse_content(self.dortania_builds_url, "json")
        except Exception:
            dortania_builds_data = {}
        if not isinstance(dortania_builds_data, dict):
            dortania_builds_data = {}
        seen_repos = set()

        def add_product_info(products):
            if isinstance(products, dict):
                products = [products]

            for product in products or []:
                if not product:
                    continue
                name = product.get("product_name")
                if not name:
                    continue

                product_copy = product.copy()
                if product_copy.get("url"):
                    product_copy["url"] = self._normalize_release_url(product_copy["url"])
                latest_products[name] = product_copy

        for kext in kexts:
            if not kext.checked:
                continue

            if kext.download_info:
                add_product_info({"product_name": kext.name, **kext.download_info})
                if kext.name == "AMFIPass":
                    latest_products["AMFIPass-b00t0x"] = kext_maestro.kext_data.AMFIPassModDownloadInfo.copy()
            elif kext.github_repo:
                repository = (kext.github_repo["owner"], kext.github_repo["repo"])
                if repository in seen_repos:
                    continue
                name = kext.github_repo.get("repo")
                seen_repos.add(repository)
                if name != "IntelBluetoothFirmware" and name in dortania_builds_data:
                    add_product_info({
                        "product_name": name,
                        "id": dortania_builds_data[name]["versions"][0]["release"]["id"], 
                        "url": self._force_dortania_release_url(dortania_builds_data[name]["versions"][0]["links"]["release"]),
                        "sha256": dortania_builds_data[name]["versions"][0]["hashes"]["release"]["sha256"]
                    })
                else:
                    latest_release = self.github.get_latest_release(kext.github_repo.get("owner"), kext.github_repo.get("repo")) or {}
                    add_product_info(latest_release.get("assets"))

        add_product_info({
            "product_name": "OpenCorePkg",
            "id": 941538301, 
            "url": "https://github.com/lzhoang2801/OpenCorePkg/releases/download/1.0.9/OpenCore-1.0.9-RELEASE.zip",
            "sha256": "941538d301d5b7d969018ed70722feb45370dc657fca0df71527e15513ec1262"
        })

        return latest_products
    
    def move_bootloader_kexts_to_product_directory(self, product_name, working_dir):
        temp_product_dir = os.path.join(working_dir, "extracted")
        if not os.path.isdir(temp_product_dir):
            raise FileNotFoundError("Extracted files for {} are missing: {}".format(product_name, temp_product_dir))

        product_dir = os.path.join(working_dir, "ready")
        backup_dir = os.path.join(working_dir, "previous")
        asset_dir = os.path.join(self.ock_files_dir, product_name)
        try:
            self.utils.create_folder(product_dir)
            if "OpenCore" not in product_name:
                kext_paths = self.utils.find_matching_paths(temp_product_dir, extension_filter=".kext", type_filter="dir")
                for kext_path, _ in kext_paths:
                    if "research" in kext_path.lower() or "debug" in kext_path.lower() or "Contents" in kext_path or not self.kext.process_kext(temp_product_dir, kext_path):
                        continue

                    source_kext_path = os.path.join(temp_product_dir, kext_path)
                    destination_kext_path = os.path.join(product_dir, os.path.basename(kext_path))
                    os.rename(source_kext_path, destination_kext_path)
                if not os.listdir(product_dir):
                    raise ValueError("No usable kext bundles found for {}.".format(product_name))
            else:
                source_bootloader_path = os.path.join(temp_product_dir, "X64", "EFI")
                source_config_path = os.path.join(temp_product_dir, "Docs", "Sample.plist")
                if not os.path.isdir(source_bootloader_path) or not os.path.isfile(source_config_path):
                    raise ValueError("Missing EFI or Docs/Sample.plist for {}.".format(product_name))
                destination_efi_path = os.path.join(product_dir, "EFI")
                os.rename(source_bootloader_path, destination_efi_path)
                os.replace(source_config_path, os.path.join(destination_efi_path, "OC", "config.plist"))

                ocbinarydata_dir = os.path.join(working_dir, "OcBinaryData", "OcBinaryData-master")
                if os.path.exists(ocbinarydata_dir):
                    background_picker_path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "datasets", "background_picker.icns")
                    for dir_name in os.listdir(ocbinarydata_dir):
                        source_dir = os.path.join(ocbinarydata_dir, dir_name)
                        destination_dir = os.path.join(destination_efi_path, "OC", dir_name)
                        if os.path.isdir(destination_dir):
                            shutil.copytree(source_dir, destination_dir, dirs_exist_ok=True)

                    resources_image_dir = os.path.join(destination_efi_path, "OC", "Resources", "Image")
                    picker_variants = self.utils.find_matching_paths(resources_image_dir, type_filter="dir")
                    for picker_variant, _ in picker_variants:
                        if ".icns" in ", ".join(os.listdir(os.path.join(resources_image_dir, picker_variant))):
                            shutil.copy(background_picker_path, os.path.join(resources_image_dir, picker_variant, "Background.icns"))

                macserial_paths = self.utils.find_matching_paths(temp_product_dir, name_filter="macserial", type_filter="file")
                for macserial_path, _ in macserial_paths:
                    source_macserial_path = os.path.join(temp_product_dir, macserial_path)
                    scripts_dir = os.path.dirname(os.path.realpath(__file__))
                    try:
                        from Scripts.paths import get_writable_scripts_dir
                        scripts_dir = get_writable_scripts_dir()
                    except Exception:
                        pass
                    destination_macserial_path = os.path.join(scripts_dir, os.path.basename(macserial_path))
                    shutil.move(source_macserial_path, destination_macserial_path)
                    if os.name != "nt":
                        subprocess.run(["chmod", "+x", destination_macserial_path], check=True)

            self.integrity_checker.generate_folder_manifest(product_dir)
            if os.path.exists(asset_dir):
                os.replace(asset_dir, backup_dir)
            try:
                os.replace(product_dir, asset_dir)
            except OSError:
                if os.path.exists(backup_dir):
                    os.replace(backup_dir, asset_dir)
                raise
        except (OSError, shutil.Error) as error:
            raise OSError("Could not save {} to {} (staging: {}): {}".format(product_name, asset_dir, working_dir, error)) from error

        return True
    
    def gather_bootloader_kexts(self, kexts, macos_version):
        self.utils.head("Gathering Files")
        print("")
        print("Please wait for download OpenCorePkg, kexts and macserial...")
        local_download_history = self._load_download_history()

        latest_products = self.fetch_latest_products_info(kexts)
        
        self.utils.create_folder(self.ock_files_dir)

        seen_products = set()

        for product in kexts + [{"Name": "OpenCorePkg"}]:
            if not isinstance(product, dict) and not product.checked:
                continue

            product_name = product.name if not isinstance(product, dict) else product.get("Name")
            bundle_name = product_name
            
            if product_name == "AirportItlwm":
                version = macos_version[:2]
                if all((self.utils.parse_darwin_version("24.0.0") <= self.utils.parse_darwin_version(macos_version), kexts[kext_maestro.kext_data.kext_index_by_name.get("IOSkywalkFamily")].checked, kexts[kext_maestro.kext_data.kext_index_by_name.get("IO80211FamilyLegacy")].checked)):
                    version = "22"
                elif self.utils.parse_darwin_version("23.4.0") <= self.utils.parse_darwin_version(macos_version):
                    version = "23.4"
                elif self.utils.parse_darwin_version("23.0.0") <= self.utils.parse_darwin_version(macos_version):
                    version = "23.0"
                product_name += version
            elif product_name in {"ForbiddenItlwm", "BTLEAdvFixup"}:
                product_name += macos_version[:2]
            elif product_name == "AirportRTW89":
                bundle_name = "AirPort_RTW89"
            elif product_name == "AMFIPass" and any(kext.checked and kext.name == "WhateverXe" for kext in kexts):
                product_name = "AMFIPass-b00t0x"
            elif product_name.startswith("Ath3kBT"):
                product_name = "Ath3kBT"
            elif product_name == "UTBDefault":
                product_name = "USBToolBox"
            elif not isinstance(product, dict) and not product.download_info and product.github_repo and product_name not in latest_products:
                product_name = product.github_repo["repo"]

            if bundle_name == "Feixiao":
                bundle_name = "rtw88"

            product_info = latest_products.get(product_name)
            
            if product_info is None:
                raise ValueError("Could not find download information for {}.".format(product_name))

            if not isinstance(product, dict):
                product.source_path = os.path.join(self.ock_files_dir, product_name, bundle_name + ".kext")

            product_id = product_info.get("id")
            product_download_url = product_info.get("url")
            sha256_hash = product_info.get("sha256")

            if not product_download_url:
                raise ValueError("Could not find download URL for {}.".format(product_name))

            if product_name in seen_products:
                continue
            seen_products.add(product_name)

            history_item = local_download_history.get(product_name)
            asset_dir = os.path.join(self.ock_files_dir, product_name)
            manifest_path = os.path.join(asset_dir, "manifest.json")

            if history_item is not None and all(product_info.get(key) == history_item.get(key) for key in ("id", "url", "sha256")):
                folder_is_valid, _ = self.integrity_checker.verify_folder_integrity(asset_dir, manifest_path)
                
                if folder_is_valid and self.utils.read_file(manifest_path):
                    print(f"\nLatest version of {product_name} already downloaded.")
                    continue

            print("")
            print("Updating" if history_item is not None else "Please wait for download", end=" ")
            print("{}...".format(product_name))
            print("from {}".format(product_download_url))
            print("")

            working_dir = tempfile.mkdtemp(prefix=".ocs-", dir=self.ock_files_dir)
            saved = False
            try:
                zip_path = os.path.join(working_dir, "download.zip")
                success = False
                for candidate_url in self._candidate_download_urls(product_download_url):
                    try:
                        success = self.fetcher.download_and_save_file(candidate_url, zip_path, sha256_hash)
                    except Exception as e:
                        print("Error downloading from {}: {}".format(candidate_url, e))
                    if success:
                        product_download_url = candidate_url
                        break
                
                if not success:
                    cached_dirs = [asset_dir]
                    try:
                        from Scripts.paths import get_bundle_dir
                        bundled_cache = os.path.join(get_bundle_dir(), "OCK_Files", product_name)
                        if bundled_cache not in cached_dirs:
                            cached_dirs.append(bundled_cache)
                    except Exception:
                        pass
                    for cached_dir in cached_dirs:
                        cached_manifest = os.path.join(cached_dir, "manifest.json")
                        cached_valid, _ = self.integrity_checker.verify_folder_integrity(cached_dir, cached_manifest)
                        if cached_valid and self.utils.read_file(cached_manifest) and os.path.isdir(cached_dir):
                            print("Using bundled cache for {} after download failure.".format(product_name))
                            self._save_download_history(local_download_history, product_name, product_id, product_download_url, sha256_hash)
                            saved = True
                            continue
                    raise RuntimeError("Could not download {} from {}. The existing cache was kept.".format(product_name, product_download_url))

                extracted_dir = os.path.join(working_dir, "extracted")
                self.utils.extract_zip_file(zip_path, extracted_dir)

                dirs_to_scan = [extracted_dir]
                while dirs_to_scan:
                    current_dir = dirs_to_scan.pop()
                    if not os.path.isdir(current_dir):
                        continue

                    for item in os.listdir(current_dir):
                        item_path = os.path.join(current_dir, item)
                        if os.path.isdir(item_path):
                            dirs_to_scan.append(item_path)
                        elif item.lower().endswith(".zip"):
                            self.utils.extract_zip_file(item_path)
                            os.remove(item_path)
                            dirs_to_scan.append(os.path.splitext(item_path)[0])

                if "OpenCore" in product_name:
                    oc_binary_data_zip_path = os.path.join(working_dir, "OcBinaryData.zip")
                    print("")
                    print("Please wait for download OcBinaryData...")
                    print("from {}".format(self.ocbinarydata_url))
                    print("")
                    if not self.fetcher.download_and_save_file(self.ocbinarydata_url, oc_binary_data_zip_path):
                        raise RuntimeError("Could not download OcBinaryData for {} from {}.".format(product_name, self.ocbinarydata_url))

                    self.utils.extract_zip_file(oc_binary_data_zip_path)

                saved = self.move_bootloader_kexts_to_product_directory(product_name, working_dir)
                self._save_download_history(local_download_history, product_name, product_id, product_download_url, sha256_hash)
            finally:
                if saved or not os.path.exists(os.path.join(working_dir, "previous")):
                    shutil.rmtree(working_dir, ignore_errors=True)

        return True
    
    def get_kernel_patches(self, patches_name, patches_url):
        try:
            response = self.fetcher.fetch_and_parse_content(patches_url, "plist")

            return response["Kernel"]["Patch"]
        except: 
            print("")
            print("Unable to download {} at this time".format(patches_name))
            print("from " + patches_url)
            print("")
            print("Please try again later or apply them manually.")
            print("")
            self.utils.request_input()
            return []
        
    def gather_hardware_sniffer(self):
        if os_name != "Windows":
            return

        self.utils.head("Gathering Hardware Sniffer")

        PRODUCT_NAME = "Hardware-Sniffer-CLI.exe"
        REPO_OWNER = "lzhoang2801"
        REPO_NAME = "Hardware-Sniffer"

        bundled_dir = os.path.dirname(os.path.realpath(__file__))
        scripts_dir = bundled_dir
        try:
            from Scripts.paths import get_writable_scripts_dir
            scripts_dir = get_writable_scripts_dir()
        except Exception:
            pass
        destination_path = os.path.join(scripts_dir, PRODUCT_NAME)
        # Prefer a bundled/local Hardware-Sniffer-CLI.exe so detection works without network.
        local_candidates = [os.path.join(d, PRODUCT_NAME) for d in dict.fromkeys([scripts_dir, bundled_dir])]
        for candidate in local_candidates:
            if os.path.isfile(candidate):
                print("")
                print("Using local {}.".format(candidate))
                return candidate

        latest_release = self.github.get_latest_release(REPO_OWNER, REPO_NAME) or {}
        
        product_id = None
        product_download_url = None
        sha256_hash = None

        asset_name = PRODUCT_NAME.split('.')[0]
        for asset in latest_release.get("assets", []):
            if asset.get("product_name") == asset_name:
                product_id = asset.get("id")
                product_download_url = asset.get("url")
                sha256_hash = asset.get("sha256")
                break

        if not all([product_id, product_download_url, sha256_hash]):
            print("")
            print("Could not find release information for {}.".format(PRODUCT_NAME))
            print("Please try again later.")
            print("")
            self.utils.request_input()
            raise Exception("Could not find release information for {}.".format(PRODUCT_NAME))
        local_download_history = self._load_download_history()

        history_item = local_download_history.get(PRODUCT_NAME)
        
        if history_item is not None:
            is_latest_id = (product_id == history_item.get("id"))
            
            file_is_valid = False
            if os.path.exists(destination_path):
                local_hash = self.integrity_checker.get_sha256(destination_path)
                file_is_valid = (sha256_hash == local_hash)

            if is_latest_id and file_is_valid:
                print("")
                print("Latest version of {} already downloaded.".format(PRODUCT_NAME))
                return destination_path

        print("")
        print("Updating" if history_item is not None else "Please wait for download", end=" ")
        print("{}...".format(PRODUCT_NAME))
        print("")
        print("from {}".format(product_download_url))
        print("")
        
        if not self.fetcher.download_and_save_file(product_download_url, destination_path, sha256_hash):
            manual_download_url = f"https://github.com/{REPO_OWNER}/{REPO_NAME}/releases/latest"
            print("Go to {} to download {} manually.".format(manual_download_url, PRODUCT_NAME))
            print("")
            self.utils.request_input()
            raise Exception(
                "Failed to download {} from GitHub (network/SSL/certificate error or GitHub unreachable). "
                "Place {} manually in {} or load an existing Report.json.".format(
                    PRODUCT_NAME, PRODUCT_NAME, destination_path
                )
            )

        self._save_download_history(local_download_history, PRODUCT_NAME, product_id, product_download_url, sha256_hash)
        
        return destination_path
