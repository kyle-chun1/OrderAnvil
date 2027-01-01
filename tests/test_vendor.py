import hashlib
from pathlib import Path

from orderanvil import venue

ROOT = Path(__file__).parent.parent


def test_core_is_the_delivered_core():
    assert venue.changed_vendor_files() == []
    manifest = {}
    for line in (ROOT / "docs/vendor-core.sha256").read_text().splitlines():
        sha, path = line.split(maxsplit=1)
        manifest[Path(path.removeprefix("*")).name] = sha
    assert manifest == venue.VENDOR_SHA256
    for name, sha in manifest.items():
        path = ROOT / "src/orderanvil/_vendor/aelab" / name
        assert hashlib.sha256(path.read_bytes()).hexdigest() == sha
