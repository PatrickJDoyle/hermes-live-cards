"""Import cardhub's modules in-process (for unit tests of pure functions) against a throwaway config."""
import json, os, sys, tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
_tmp = None


def load():
    """Returns (hub module, temp dir). Imported once per test process."""
    global _tmp
    if "hub" not in sys.modules or _tmp is None:
        _tmp = Path(tempfile.mkdtemp(prefix="cardhub-inproc-"))
        (_tmp / "hermes").mkdir()
        cfg = {"admin_key": "inproc-admin-key-0123456789abcdef", "card_secret": "inproc-secret-0123456789", "base": "http://127.0.0.1:1",
               "port": 1, "hermes_home": str(_tmp / "hermes"), "hermes_bin": "/bin/true", "state_dir": str(_tmp / "state"),
               "apps": {"takeover": True}}
        (_tmp / "state").mkdir()
        (_tmp / "config.json").write_text(json.dumps(cfg))
        os.environ["CARDHUB_CONFIG"] = str(_tmp / "config.json")
        os.environ["HERMES_HOME"] = str(_tmp / "hermes")
        sys.path.insert(0, str(REPO / "plugin" / "companion"))
        import hub  # noqa: F401
    return sys.modules["hub"], _tmp
