"""Offline regression tests for the bug-hunter hardening fixes (no network)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from crec.api import _redact  # noqa: E402
from crec.download import (  # noqa: E402
    GovInfoError,
    build_manifest_row,
    granule_paths,
    read_manifest_row,
)
from crec.enumerate import next_month  # noqa: E402
import datetime as dt  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402
import zipfile  # noqa: E402

import pyarrow.parquet as pq  # noqa: E402
import pytest  # noqa: E402

from analysis.ingest.govinfo_bulk import (  # noqa: E402
    _package_congress,
    _turn_fingerprint,
    run_bulk,
)
from analysis.ingest.govinfo import ingest_govinfo  # noqa: E402
from analysis.validate import (  # noqa: E402
    ANNOTATION_FIELDS,
    build_validation_sample,
    read_annotation_pass,
    validation_report,
)
from analysis.ingest.schema import ARROW_SCHEMA  # noqa: E402
import pyarrow as pa  # noqa: E402


def test_redact_masks_api_key() -> None:
    url = "https://api.govinfo.gov/packages/CREC-2024-01-09/granules/g/mods?api_key=SECRET123&x=1"
    red = _redact(url)
    assert "SECRET123" not in red
    assert "api_key=REDACTED" in red
    assert "x=1" in red


def test_redact_no_query_is_noop() -> None:
    url = "https://api.govinfo.gov/collections"
    assert _redact(url) == url


def test_path_traversal_ids_rejected() -> None:
    out = Path("/tmp/out")
    for bad in ("../evil", "a/b", "/etc/passwd", "foo/../bar"):
        try:
            granule_paths(out, "CREC-2024-01-09", bad)
        except GovInfoError:
            pass
        else:  # pragma: no cover
            raise AssertionError(f"expected rejection for granule id {bad!r}")
    # A well-formed id is accepted and stays under out_dir.
    p = granule_paths(out, "CREC-2024-01-09", "CREC-2024-01-09-pt1-PgH5")
    assert str(p["txt"]).startswith(str(out))


def test_backfill_row_has_full_schema(tmp_path: Path = None) -> None:
    out = Path(__file__).resolve().parent / "_tmp_bf"
    pkg = "CREC-2024-01-09"
    gid = "CREC-2024-01-09-pt1-PgH5"
    paths = granule_paths(out, pkg, gid)
    paths["dir"].mkdir(parents=True, exist_ok=True)
    mods = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<mods xmlns="http://www.loc.gov/mods/v3"><extension>'
        "<congress>118</congress><session>2</session></extension>"
        '<relatedItem type="constituent"><extension>'
        "<granuleClass>HOUSE</granuleClass>"
        '<congMember bioGuideId="S000001" party="D" state="CA">'
        '<name type="authority-fnf">Jane Q. Smith</name></congMember>'
        "</extension></relatedItem></mods>"
    )
    paths["txt"].write_text("hello floor\n", encoding="utf-8")
    paths["mods"].write_bytes(mods.encode("utf-8"))
    try:
        row = read_manifest_row(pkg, {"granuleId": gid}, out)
        # Same schema as a fresh download + the backfilled flag.
        for key in (
            "granuleId", "packageId", "granuleClass", "title", "dateIssued",
            "congress", "session", "chamber", "citation", "member_names",
            "bioguide_ids", "char_count", "txt_path", "mods_path",
        ):
            assert key in row, f"missing {key}"
        assert row["backfilled"] is True
        assert row["congress"] == "118"
        assert row["granuleClass"] == "HOUSE"
        assert row["bioguide_ids"] == ["S000001"]
        assert row["char_count"] == len("hello floor\n")
    finally:
        # cleanup
        for f in paths["dir"].glob("*"):
            f.unlink()
        import shutil
        shutil.rmtree(out, ignore_errors=True)


def test_next_month_rolls_over_year() -> None:
    assert next_month(dt.date(2024, 1, 15)) == dt.date(2024, 2, 1)
    assert next_month(dt.date(2024, 12, 31)) == dt.date(2025, 1, 1)


def test_bulk_package_congress_uses_explicit_mods_metadata() -> None:
    assert _package_congress(b"<mods><extension><congress>118</congress></extension></mods>") == 118


def test_bulk_ingest_incremental_runs_are_additive_and_deduplicated() -> None:
    import shutil

    root = Path(__file__).resolve().parent / "_tmp_bulk_incremental"
    bulk = root / "bulk"
    out = root / "interim"
    bulk.mkdir(parents=True, exist_ok=True)

    def make_zip(pkg: str, gid: str, sentence: str) -> None:
        mods = f"""<mods xmlns="http://www.loc.gov/mods/v3">
        <extension><congress>118</congress></extension>
        <relatedItem type="constituent" ID="id-{gid}"><extension>
        <granuleClass>HOUSE</granuleClass>
        <congMember bioGuideId="S000001" party="D" state="CA">
        <name type="authority-fnf">Jane Smith</name></congMember>
        </extension></relatedItem></mods>"""
        html = f"<html><body><pre>Mr. SMITH of California. {sentence}</pre></body></html>"
        with zipfile.ZipFile(bulk / f"{pkg}.zip", "w") as z:
            z.writestr(f"{pkg}/mods.xml", mods)
            z.writestr(f"{pkg}/{gid}.htm", html)

    pkg1, gid1 = "CREC-2024-01-09", "CREC-2024-01-09-pt1-PgH1"
    pkg2, gid2 = "CREC-2024-01-10", "CREC-2024-01-10-pt1-PgH2"
    try:
        make_zip(pkg1, gid1, "First real-source fixture turn.")
        assert run_bulk([pkg1], bulk, out, workers=1) == 1
        make_zip(pkg2, gid2, "Second real-source fixture turn.")
        assert run_bulk([pkg2], bulk, out, workers=1) == 1
        parquet = out / "turns" / "govinfo_bulk_118.parquet"
        assert pq.ParquetFile(parquet).metadata.num_rows == 2
        assert (out / "coverage" / "govinfo_bulk_latest.json").exists()

        make_zip(pkg2, gid2, "Second real-source fixture turn.")
        assert run_bulk([pkg2], bulk, out, workers=1) == 0
        assert pq.ParquetFile(parquet).metadata.num_rows == 2
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_incremental_bulk_defers_only_recent_incomplete_packages(tmp_path) -> None:
    from analysis.ingest.govinfo_bulk import run_incremental_bulk

    calls = []

    def runner(packages, bulk_dir, out_dir, *, workers):
        calls.append(list(packages))
        if packages == ["CREC-2026-09-04"]:
            raise RuntimeError("package exposed before archive was complete")
        return len(packages)

    total, deferred = run_incremental_bulk(
        [
            "CREC-2026-08-31",
            "CREC-2026-09-02",
            "CREC-2026-09-04",
        ],
        tmp_path / "bulk",
        tmp_path / "out",
        end="2026-09-05",
        workers=2,
        grace_days=2,
        runner=runner,
    )

    assert calls == [
        ["CREC-2026-08-31", "CREC-2026-09-02"],
        ["CREC-2026-09-04"],
    ]
    assert total == 2
    assert deferred == ["CREC-2026-09-04"]


def test_incremental_bulk_keeps_older_package_failures_strict(tmp_path) -> None:
    from analysis.ingest.govinfo_bulk import run_incremental_bulk

    def runner(packages, bulk_dir, out_dir, *, workers):
        raise RuntimeError("persistent package failure")

    with pytest.raises(RuntimeError, match="persistent package failure"):
        run_incremental_bulk(
            ["CREC-2026-08-31"],
            tmp_path / "bulk",
            tmp_path / "out",
            end="2026-09-05",
            workers=1,
            grace_days=2,
            runner=runner,
        )


@pytest.mark.parametrize(
    "failure", ["html", "empty", "missing", "http", "timeout", "permanent", "unparsed", None],
)
def test_scheduled_download_recovery_preserves_atomic_ingest(tmp_path, monkeypatch, failure):
    from analysis.ingest import govinfo_download

    pkg = "CREC-2026-12-03"
    bulk, out = tmp_path / "bulk", tmp_path / "out"
    bulk.mkdir()
    dest = bulk / f"{pkg}.zip"

    def archive(text):
        buffer = io.BytesIO()
        gid = f"{pkg}-house"
        with zipfile.ZipFile(buffer, "w") as z:
            z.writestr(f"{pkg}/mods.xml", (
                '<mods><extension><congress>119</congress></extension>'
                f'<relatedItem type="constituent" ID="id-{gid}">'
                '<extension><granuleClass>HOUSE</granuleClass></extension>'
                '</relatedItem></mods>'
            ))
            z.writestr(f"{pkg}/{gid}.htm", f"<pre>Mr. SMITH. {text}</pre>")
        return buffer.getvalue()

    dest.write_bytes(archive("Existing remarks."))
    run_bulk([pkg], bulk, out, workers=1)
    parquet = out / "turns/govinfo_bulk_119.parquet"
    original = parquet.read_bytes()
    attempts, delays = [], []

    def download(command, **kwargs):
        assert not dest.exists()
        attempts.append(command)
        if failure == "permanent" or (len(attempts) == 1 and failure):
            if failure == "missing":
                return
            dest.write_bytes(b"" if failure == "empty" else b"<html>upstream error</html>")
            if failure == "http":
                raise subprocess.CalledProcessError(22, command)
            if failure == "timeout":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            if failure == "unparsed":
                with zipfile.ZipFile(dest, "w") as z:
                    z.writestr("error.txt", "No transcript metadata")
            return
        dest.write_bytes(archive("Refreshed remarks."))

    monkeypatch.setattr(govinfo_download.govinfo_bulk.subprocess, "run", download)
    monkeypatch.setattr(govinfo_download.time, "sleep", delays.append)
    if failure in {"permanent", "unparsed"}:
        status = "download_failed" if failure == "permanent" else "empty_or_unparsed"
        with pytest.raises(RuntimeError, match=status):
            govinfo_download.run_bulk_with_retries([pkg], bulk, out, workers=1)
        assert parquet.read_bytes() == original
        manifest = json.loads((out / "coverage/govinfo_bulk_latest.json").read_text())
        assert manifest["published"] is False
    else:
        assert govinfo_download.run_bulk_with_retries([pkg], bulk, out, workers=1) == 0
        assert pq.read_table(parquet).to_pylist()[0]["text"] == "Refreshed remarks."

    expected_delays = (
        list(govinfo_download._RETRY_DELAYS) if failure == "permanent"
        else [govinfo_download._RETRY_DELAYS[0]] if failure and failure != "unparsed"
        else []
    )
    assert delays == expected_delays
    assert len(attempts) == len(expected_delays) + 1
    assert not dest.exists()


def test_validation_sample_is_blinded_and_real_text_preserved() -> None:
    import shutil

    root = Path(__file__).resolve().parent / "_tmp_validation"
    turns = root / "turns"
    turns.mkdir(parents=True, exist_ok=True)
    passage = "Mr. Speaker, I yield to the distinguished gentlewoman from Ohio."
    row = {
        "turn_id": "crec:fixture#0", "source": "govinfo", "date": "2024-01-09",
        "congress": 118, "chamber": "house", "speaker_name": "Ms. SMITH",
        "speaker_id": "", "bioguide": "S000001", "party": "D", "state": "CA",
        "word_count": len(passage.split()), "is_procedural": False, "text": passage,
    }
    long_text = "The gentlewoman spoke first. " + ("neutral material " * 100) + "What bullshit."
    long_row = {
        **row,
        "turn_id": "crec:fixture#1",
        "text": long_text,
        "word_count": len(long_text.split()),
    }
    try:
        pq.write_table(
            pa.Table.from_pylist([row, long_row], schema=ARROW_SCHEMA),
            turns / "govinfo_bulk_118.parquet",
        )
        blinded, hidden = build_validation_sample(turns, root / "validation", 1, 1)
        assert not blinded.empty and not hidden.empty
        assert "sampling_stratum" not in blinded.columns
        assert blinded.iloc[0]["passage"] == passage
        assert hidden["sampling_stratum"].str.endswith("formal_courtesy").any()
        profanity_ids = hidden[
            hidden["sampling_stratum"].str.endswith("profanity")
        ]["sample_id"]
        assert not profanity_ids.empty
        profane = blinded[blinded["sample_id"].isin(profanity_ids)]["passage"]
        assert profane.str.contains("bullshit").all()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_long_duplicate_turn_fingerprint_ignores_page_markers() -> None:
    base = {
        "bioguide": "S000148",
        "speaker_name": "Mr. SCHUMER",
        "chamber": "senate",
        "is_procedural": False,
    }
    first = {
        **base,
        "text": "opening " + ("substantive remarks " * 100) + "[[Page S4372]] closing",
    }
    second = {
        **base,
        "text": "opening " + ("substantive remarks " * 100) + "closing",
    }
    assert _turn_fingerprint(first) == _turn_fingerprint(second)
    assert _turn_fingerprint({**base, "text": "I yield back."}) == ""


def test_manifest_ingest_rejects_malformed_rows() -> None:
    import shutil

    root = Path(__file__).resolve().parent / "_tmp_bad_manifest"
    root.mkdir(exist_ok=True)
    manifest = root / "manifest.jsonl"
    manifest.write_text("{not json}\\n", encoding="utf-8")
    try:
        try:
            ingest_govinfo(manifest, root, root / "out")
        except ValueError as exc:
            assert "rejected 1 rows" in str(exc)
        else:
            raise AssertionError("malformed manifest should fail strict ingest")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_validation_agreement_uses_comparable_rows_only() -> None:
    import pandas as pd

    a = pd.DataFrame({"sample_id": ["1", "2"], "profanity": ["yes", None]})
    b = pd.DataFrame({"sample_id": ["1", "2"], "profanity": ["yes", "no"]})
    report = validation_report(a, b)
    row = report[report.field.eq("profanity")].iloc[0]
    assert row["n"] == 1
    assert row["raw_agreement"] == 1.0


def test_validation_rejects_missing_sample_ids() -> None:
    import pandas as pd

    a = pd.DataFrame({"sample_id": ["1", "2"], "profanity": ["yes", "no"]})
    b = pd.DataFrame({"sample_id": ["1"], "profanity": ["yes"]})
    try:
        validation_report(a, b)
    except ValueError as exc:
        assert "sample_id mismatch" in str(exc)
    else:
        raise AssertionError("incomplete validation pass should fail")


def test_validation_rejects_reused_ids_for_different_passages() -> None:
    import pandas as pd

    common = {"sample_id": ["VAL-X"], "turn_id": ["turn-1"], "profanity": ["no"]}
    a = pd.DataFrame({**common, "passage_sha256": ["a" * 64]})
    b = pd.DataFrame({**common, "passage_sha256": ["b" * 64]})
    try:
        validation_report(a, b)
    except ValueError as exc:
        assert "validation identity mismatch" in str(exc)
    else:
        raise AssertionError("reused sample IDs must not join different passages")


def test_annotation_pass_rejects_invalid_values() -> None:
    import pandas as pd
    import shutil

    root = Path(__file__).resolve().parent / "_tmp_annotations"
    root.mkdir(exist_ok=True)
    row = {
        "sample_id": "VAL-0001",
        "turn_id": "crec:test#1",
        "passage_sha256": "0" * 64,
        **{field: "no" for field in ANNOTATION_FIELDS},
    }
    row["target_party"] = "none"
    row["confidence"] = "high"
    row["rationale"] = "No coded signal appears."
    row["profanity"] = "maybe"
    pd.DataFrame([row]).to_csv(root / "batch_001.csv", index=False)
    try:
        try:
            read_annotation_pass(root)
        except ValueError as exc:
            assert "invalid profanity values" in str(exc)
        else:
            raise AssertionError("invalid annotation vocabulary should fail")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
    sys.exit(1 if failures else 0)
