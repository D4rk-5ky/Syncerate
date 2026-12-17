"""Privacy regressions for the distributed project tree.

These checks scan the project's own text files and images for classes of
information that must never be distributed: private-network IP addresses,
hardcoded site-verification tokens, embedded image metadata and internal
verification reports. They read local files only and never contact a network.
"""

from pathlib import Path
import ipaddress
import re
import struct
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Directories that are generated, ignored or never distributed.
SKIPPED_DIRS = {".git", ".build", "build", "__pycache__", ".pytest_cache", ".venv", "venv", "dist"}
TEXT_SUFFIXES = {".py", ".md", ".toml", ".yaml", ".yml", ".sh", ".spec", ".txt", ".html", ".json", ""}

# Documentation-reserved and loopback ranges that are safe to publish.
ALLOWED_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("0.0.0.0/32"),
]
IPV4_PATTERN = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")

# PNG chunks that can carry device, software, author or location metadata.
METADATA_CHUNKS = {b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"iCCP", b"tIME"}


def virtual_environment_dirs():
    """Virtual environments inside the project, whatever they are named.

    A venv is recognised by its pyvenv.cfg marker, so "venv with spaces" or
    ".venv-3.13" is skipped as reliably as "venv"; it holds third-party code.
    """
    return {marker.parent for marker in PROJECT_ROOT.rglob("pyvenv.cfg")}


def project_files():
    venvs = virtual_environment_dirs()
    for path in sorted(PROJECT_ROOT.rglob("*")):
        relative = path.relative_to(PROJECT_ROOT)
        if any(part in SKIPPED_DIRS for part in relative.parts[:-1]):
            continue
        if any(venv in path.parents for venv in venvs):
            continue
        if path.is_file():
            yield path


def text_files():
    for path in project_files():
        if path.suffix.lower() in TEXT_SUFFIXES or path.name == ".gitignore":
            try:
                yield path, path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue


def png_chunk_types(data):
    position = 8
    while position + 8 <= len(data):
        (length,) = struct.unpack(">I", data[position:position + 4])
        yield data[position + 4:position + 8]
        position += 12 + length


class PrivacyHygieneTests(unittest.TestCase):
    """Prevent environment-specific information from re-entering the project."""

    def test_only_documentation_or_loopback_ipv4_addresses_are_used(self):
        offenders = []
        for path, text in text_files():
            if path.name == Path(__file__).name:
                continue
            for match in IPV4_PATTERN.finditer(text):
                try:
                    address = ipaddress.ip_address(match.group(1))
                except ValueError:
                    continue  # Version-like strings such as 1.2.3.4 that are not addresses.
                if not any(address in network for network in ALLOWED_NETWORKS):
                    offenders.append(str(path.relative_to(PROJECT_ROOT)))
        # Report file names only, never the address itself.
        self.assertEqual(sorted(set(offenders)), [])

    def test_virtual_environments_with_any_name_are_not_scanned(self):
        venv = PROJECT_ROOT / "venv with spaces-privacy-test"
        try:
            (venv / "lib").mkdir(parents=True)
            (venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            (venv / "lib" / "third_party.py").write_text("ADDRESS = '10.1.2.3'\n", encoding="utf-8")
            scanned = {str(p.relative_to(PROJECT_ROOT)) for p in project_files()}
            self.assertFalse([p for p in scanned if p.startswith(venv.name)])
        finally:
            import shutil
            shutil.rmtree(venv, ignore_errors=True)

    def test_site_layout_has_no_hardcoded_verification_token(self):
        layout = (PROJECT_ROOT / "_layouts" / "default.html").read_text(encoding="utf-8")
        for tag in re.findall(r"<meta[^>]+verification[^>]*>", layout):
            self.assertIn("{{", tag, "site-verification meta tags must use a configurable value")

    def test_png_images_carry_no_metadata_chunks(self):
        for path in project_files():
            if path.suffix.lower() != ".png":
                continue
            data = path.read_bytes()
            self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"), path.name)
            found = METADATA_CHUNKS.intersection(png_chunk_types(data))
            self.assertEqual(found, set(), f"{path.name} contains metadata chunks")

    def test_internal_verification_reports_are_not_distributed(self):
        for name in ("VERIFICATION.md", "PACKAGE_MANIFEST.json"):
            self.assertFalse((PROJECT_ROOT / name).exists(), name)

    def test_gitignore_covers_secrets_environment_files_and_reports(self):
        rules = set((PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines())
        for required in (".env", "*.key", "*.pem", "config/*.toml", "!config/example-Syncerate.toml",
                         "*.log", "*.pid", "*.db", "*.zip", ".venv/", "VERIFICATION.md",
                         "PACKAGE_MANIFEST.json"):
            self.assertIn(required, rules)


if __name__ == "__main__":
    unittest.main()
