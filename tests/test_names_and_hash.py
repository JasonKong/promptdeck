"""Names, references and the content hash (design 03, sections 2.1 and 2.3)."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal

import pytest

from promptdeck import (
    CostCapExceeded,
    CostMeter,
    InvalidReference,
    Reference,
    content_sha256,
    normalize_body,
    parse_reference,
)
from promptdeck._ids import new_id, parse_time, ulid, utc_now
from promptdeck._names import check_name, check_version


@pytest.mark.parametrize(
    "name",
    ["patchwright/fix_failing_check", "sr-agent/diagnosis", "ab/cd", "a1-b/x9_y"],
)
def test_valid_names(name: str) -> None:
    assert check_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "patchwright",
        "/fix",
        "Patchwright/fix",
        "patchwright/Fix",
        "a/fix",  # namespace too short
        "patchwright/f",  # name too short
        "patchwright/fix-check",  # names take underscores, not hyphens
        "pw_x/fix",  # namespaces take hyphens, not underscores
        "patchwright/fix/again",
        "x" * 33 + "/fix",
    ],
)
def test_invalid_names(name: str) -> None:
    with pytest.raises(InvalidReference):
        check_name(name)


def test_references() -> None:
    assert parse_reference("patchwright/fix_failing_check@7") == Reference(
        "patchwright/fix_failing_check", 7
    )
    assert parse_reference("patchwright/fix_failing_check@active").version == "active"
    assert parse_reference("patchwright/fix_failing_check").version == "active"
    assert str(parse_reference("pw/abc@12")) == "pw/abc@12"
    for bad in ("pw/abc@0", "pw/abc@-1", "pw/abc@07", "pw/abc@file", "pw/abc@", "pw/abc@1.5"):
        with pytest.raises(InvalidReference):
            parse_reference(bad)
    assert check_version("active") == "active"
    for bad_version in (0, -3, True, "7", 1.0):
        with pytest.raises(InvalidReference):
            check_version(bad_version)


def test_normalization() -> None:
    assert normalize_body("a\r\nb\rc\n") == "a\nb\nc\n"
    assert normalize_body("café") == "café"  # NFD becomes NFC


@pytest.mark.req("PD-MOD-3")
def test_content_hash_follows_section_2_3() -> None:
    body = "Fix {{ check_name }}.\n"
    variables = {"check_name": {"type": "string", "required": True}}
    expected_material = (
        '{"body":"Fix {{ check_name }}.\\n","format":"promptdeck/1",'
        '"variables":{"check_name":{"required":true,"type":"string"}}}'
    )
    assert content_sha256(body, variables) == hashlib.sha256(expected_material.encode()).hexdigest()
    # A fixed vector, so the definition cannot drift unnoticed.
    assert content_sha256("hello\n", {}) == (
        hashlib.sha256(
            json.dumps(
                {"body": "hello\n", "format": "promptdeck/1", "variables": {}},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
    )


def test_hash_covers_the_body_and_the_schema_and_ignores_line_endings() -> None:
    base = content_sha256("x\n", {})
    assert content_sha256("x\r\n", {}) == base
    assert content_sha256("y\n", {}) != base
    assert content_sha256("x\n", {"a": {"type": "string"}}) != base
    assert content_sha256("é", {}) == content_sha256("é", {})
    # Non-ASCII is hashed unescaped (section 2.3).
    material = '{"body":"é","format":"promptdeck/1","variables":{}}'
    assert content_sha256("é", {}) == hashlib.sha256(material.encode()).hexdigest()


def test_ids_and_times() -> None:
    first, second = ulid(1_700_000_000_000), ulid(1_700_000_000_001)
    assert len(first) == 26 and first[:10] < second[:10]
    assert new_id("pmv").startswith("pmv_")
    with pytest.raises(ValueError, match="prefix"):
        new_id("job")
    now = utc_now()
    assert now.endswith("Z") and parse_time(now).tzinfo is not None


@pytest.mark.req("PD-GATE-7")
def test_cost_meter_raises_at_the_cap() -> None:
    meter = CostMeter(Decimal("1.00"))
    meter.charge("0.40")
    meter.charge(Decimal("0.50"))
    assert not meter.exhausted
    with pytest.raises(CostCapExceeded):
        meter.charge(0.10)
    assert meter.exhausted and meter.total_usd == Decimal("1.00")
    with pytest.raises(ValueError, match="negative"):
        CostMeter(Decimal(1)).charge(-1)
