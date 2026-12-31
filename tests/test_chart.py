"""The Helm chart must not drift from the files it was made from."""
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHART = ROOT / "charts" / "aiops-v2"


def read(path):
    return path.read_text(encoding="utf-8")


def generator():
    spec = importlib.util.spec_from_file_location("generate_rbac", ROOT / "deploy" / "generate_rbac.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_crds_are_the_same():
    assert read(CHART / "crds" / "crds.yaml") == read(ROOT / "crds" / "crds.yaml")


def test_rbac_files_are_up_to_date():   # if this fails: python deploy/generate_rbac.py
    gen = generator()
    assert read(CHART / "templates" / "rbac.yaml") == gen.chart()
    assert read(ROOT / "deploy" / "10-rbac.yaml") == gen.plain(["aiops-demo", "travel", "github"])


def test_every_setting_is_one_the_agents_read():
    used = set(re.findall(r"AIOPS_[A-Z_]+", "".join(read(p) for p in (CHART / "templates").glob("*.yaml"))))
    known = set(re.findall(r"AIOPS_[A-Z_]+", read(ROOT / "aiops" / "config.py") + read(ROOT / "agents" / "watchdog.py")))
    assert used and used <= known


def test_nothing_from_the_home_lab():
    text = "".join(read(p) for p in CHART.rglob("*") if p.is_file())
    assert not re.search(r"192\.168\.0\.[1-9]|homelab-platform|sslip|10\.42\.", text)
