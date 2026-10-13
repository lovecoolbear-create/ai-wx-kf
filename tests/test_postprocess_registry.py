"""后处理登记表与源码保持一致。"""
from __future__ import annotations

import re
from pathlib import Path

from shared.postprocess.registry import IGNORED, REGISTRY, SCAN_PREFIXES, describe

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = ("gateway", "ai_platform", "shared")


def test_targets_resolve():
    for item in REGISTRY:
        assert item.resolve() is not None, item.name


def test_names_unique_and_documented():
    names = [i.name for i in REGISTRY]
    assert len(names) == len(set(names))
    for item in REGISTRY:
        assert item.purpose and item.trigger and item.stage, item.name


def test_call_sites_still_exist():
    for item in REGISTRY:
        for site in item.call_sites:
            path, _, snippet = site.partition(":")
            src = (ROOT / path).read_text(encoding="utf-8")
            assert snippet in src, f"{item.name}: {site} 不在源码里，登记表过期"


def test_every_postprocessor_in_source_is_registered():
    registered = {i.name for i in REGISTRY} | set(IGNORED)
    pat = re.compile(r"^def ((?:%s)\w+)\(" % "|".join(SCAN_PREFIXES), re.M)
    missing = []
    for d in SCAN_DIRS:
        for f in (ROOT / d).rglob("*.py"):
            for name in pat.findall(f.read_text(encoding="utf-8")):
                if name not in registered:
                    missing.append(f"{f.relative_to(ROOT)}:{name}")
    assert not missing, "未登记的后处理函数（请加到 shared/postprocess/registry.py）：" + ", ".join(missing)


def test_describe_lists_all():
    text = describe()
    for item in REGISTRY:
        assert item.name in text


def test_listed_test_files_exist():
    for item in REGISTRY:
        for t in item.tests:
            assert (ROOT / t).exists(), f"{item.name}: {t}"
