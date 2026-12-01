"""Narrow preservation coverage for Adobe's extended-XMP pointer."""

import html
import shutil
import subprocess
import xml.etree.ElementTree as ET

import pytest

from image_clarus.xmp_backend import (
    ExifToolBackend,
    XmpBackendError,
    _restore_extended_xmp_reference,
)

NOTE = "http://ns.adobe.com/xmp/note/"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"


def packet(reference, form="attribute", extra=""):
    if form == "attribute":
        prop = f' note:HasExtendedXMP="{html.escape(reference, quote=True)}"'
        content = extra
    else:
        prop = ""
        content = (
            f"<note:HasExtendedXMP>{html.escape(reference)}</note:HasExtendedXMP>"
            + extra
        )
    return (
        f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF}" '
        f'xmlns:note="{NOTE}" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<rdf:Description rdf:about=""{prop}>{content}'
        '<dc:title><rdf:Alt><rdf:li xml:lang="x-default">Old</rdf:li>'
        "</rdf:Alt></dc:title></rdf:Description></rdf:RDF></x:xmpmeta>"
    ).encode()


def fake_tool(tmp_path, code):
    tool = tmp_path / "fake-exiftool"
    tool.write_text("#!/usr/bin/env python3\n" + code)
    tool.chmod(0o700)
    return str(tool)


@pytest.mark.parametrize("form", ["attribute", "element"])
@pytest.mark.parametrize("reference", ["A" * 32, "aBcD0123" * 4])
def test_lost_reference_is_restored_exactly_and_escaped(tmp_path, form, reference):
    source = packet(reference, form)
    removal = (
        f' note:HasExtendedXMP="{html.escape(reference, quote=True)}"'.encode()
        if form == "attribute"
        else f"<note:HasExtendedXMP>{html.escape(reference)}</note:HasExtendedXMP>".encode()
    )
    tool = fake_tool(
        tmp_path,
        "import pathlib,sys\np=pathlib.Path(sys.argv[-1])\ns=p.read_bytes()\n"
        + f"s=s.replace({removal!r},b'').replace(b'Old',b'New')\n"
        + "p.write_bytes(s)\n",
    )
    result = ExifToolBackend(tmp_path, executable=tool).transform(
        source, {"title": "New"}
    )
    backend = ExifToolBackend(tmp_path)
    assert backend.read(result)["properties"][f"{{{NOTE}}}HasExtendedXMP"] == (
        "literal",
        (),
        reference,
    )
    assert backend.read(result)["title"] == "New"
    assert result.count(b"HasExtendedXMP") == 1


def test_changed_candidate_reference_is_not_overridden(tmp_path):
    source = packet("A" * 32)
    tool = fake_tool(
        tmp_path,
        "import pathlib,sys\np=pathlib.Path(sys.argv[-1])\np.write_bytes("
        f"pathlib.Path(sys.argv[-1]).read_bytes().replace(b'Old',b'New').replace({('A' * 32).encode()!r},{('B' * 32).encode()!r}))\n",
    )
    with pytest.raises(XmpBackendError, match="preservation"):
        ExifToolBackend(tmp_path, executable=tool).transform(source, {"title": "New"})


def test_unrelated_property_tampering_still_fails_after_reference_restore(tmp_path):
    source = packet("C" * 32, extra="<note:Other>Keep</note:Other>")
    tool = fake_tool(
        tmp_path,
        "import pathlib,sys\np=pathlib.Path(sys.argv[-1])\ns=p.read_bytes()\n"
        "s=s.replace(b'Old',b'New').replace(b'<note:Other>Keep</note:Other>',b'')\n"
        + f"s=s.replace({(' note:HasExtendedXMP="' + 'C' * 32 + '"').encode()!r},b'')\n"
        + "p.write_bytes(s)\n",
    )
    with pytest.raises(XmpBackendError, match="preservation"):
        ExifToolBackend(tmp_path, executable=tool).transform(source, {"title": "New"})


@pytest.mark.parametrize(
    "source",
    [
        packet("D" * 32)
        .replace(b'rdf:about=""', b'rdf:about=""')
        .replace(
            b"<dc:title>", b"<note:HasExtendedXMP>E</note:HasExtendedXMP><dc:title>"
        ),
        packet("F" * 32, form="element").replace(
            b"<note:HasExtendedXMP>", b'<note:HasExtendedXMP xml:lang="en">'
        ),
    ],
)
def test_duplicate_or_unsafe_original_reference_fails_closed(tmp_path, source):
    with pytest.raises(XmpBackendError):
        ExifToolBackend(tmp_path, executable="unused").transform(
            source, {"title": "New"}
        )


def test_noop_is_idempotent_and_does_not_call_tool_or_touch_image(tmp_path):
    image = tmp_path / "synthetic.jpg"
    image.write_bytes(b"fictional image bytes")
    sidecar = packet("0" * 32)
    backend = ExifToolBackend(tmp_path, executable="nonexistent-tool")
    assert backend.transform(sidecar, {}) == sidecar
    assert image.read_bytes() == b"fictional image bytes"
    assert list(tmp_path.iterdir()) == [image]


def test_reference_injection_ignores_comments_and_quoted_greater_than():
    reference = "0123456789abcdef0123456789ABCDEF"
    source = packet(reference)
    candidate = (
        f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF}" '
        'xmlns:note="http://ns.adobe.com/xmp/note/">'
        '<!-- <rdf:Description note:HasExtendedXMP="FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF"/> -->'
        '<rdf:Description title="a > b"/></rdf:RDF></x:xmpmeta>'
    ).encode()
    restored = _restore_extended_xmp_reference(source, candidate)
    assert b'title="a > b"' in restored
    assert b'HasExtendedXMP="0123456789abcdef0123456789ABCDEF"' in restored
    assert b"FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF" in restored


def test_reference_injection_uses_unique_local_prefix_with_shadowing():
    reference = "A" * 32
    source = packet(reference)
    candidate = (
        f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF}" '
        'xmlns:imageClarusExtendedXmp="urn:shadow">'
        "<rdf:Description/></rdf:RDF></x:xmpmeta>"
    ).encode()
    restored = _restore_extended_xmp_reference(source, candidate)
    assert b'xmlns:imageClarusExtendedXmp1="' + NOTE.encode() + b'"' in restored
    assert (
        b'imageClarusExtendedXmp1:HasExtendedXMP="' + reference.encode() + b'"'
        in restored
    )


def test_multiple_candidate_descriptions_with_explicit_shared_subject_restore_on_first():
    reference = "9" * 32
    source = packet(reference)
    candidate = (
        f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF}" '
        f'xmlns:note="{NOTE}" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<rdf:Description rdf:about=""><dc:title>Title</dc:title>'
        '</rdf:Description><rdf:Description rdf:about=""><note:Other>Keep</note:Other>'
        "</rdf:Description></rdf:RDF></x:xmpmeta>"
    ).encode()

    restored = _restore_extended_xmp_reference(source, candidate)
    root = ET.fromstring(restored)
    descriptions = [node for node in root.iter() if node.tag == f"{{{RDF}}}Description"]
    assert len(descriptions) == 2
    assert descriptions[0].attrib[f"{{{NOTE}}}HasExtendedXMP"] == reference
    assert f"{{{NOTE}}}HasExtendedXMP" not in descriptions[1].attrib


@pytest.mark.parametrize(
    "descriptions",
    [
        '<rdf:Description rdf:about="urn:one"/><rdf:Description rdf:about="urn:two"/>',
        '<rdf:Description/><rdf:Description rdf:about=""/>',
        '<rdf:Description about=""/><rdf:Description rdf:about=""/>',
        '<rdf:Description rdf:about="" rdf:nodeID="blank"/><rdf:Description rdf:about=""/>',
    ],
)
def test_multiple_candidate_descriptions_with_ambiguous_subject_fail_closed(
    descriptions,
):
    source = packet("A" * 32)
    candidate = (
        f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF}">'
        f"{descriptions}</rdf:RDF></x:xmpmeta>"
    ).encode()
    with pytest.raises(XmpBackendError, match="ambiguous"):
        _restore_extended_xmp_reference(source, candidate)


def test_duplicate_candidate_references_fail_closed_with_multiple_descriptions():
    reference = "B" * 32
    source = packet(reference)
    candidate = (
        f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF}" '
        f'xmlns:note="{NOTE}"><rdf:Description rdf:about="" '
        f'note:HasExtendedXMP="{reference}"/><rdf:Description rdf:about="" '
        f'note:HasExtendedXMP="{reference}"/></rdf:RDF></x:xmpmeta>'
    ).encode()
    with pytest.raises(XmpBackendError, match="ambiguous"):
        _restore_extended_xmp_reference(source, candidate)


def test_reference_injection_handles_default_namespace_and_self_closing_description():
    reference = "b" * 32
    source = packet(reference)
    candidate = (
        (
            f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><RDF xmlns="{RDF}">'
            '<Description rdf:about=""/></RDF></x:xmpmeta>'
        )
        .replace("rdf:about", 'xmlns:rdf="' + RDF + '" rdf:about')
        .encode()
    )
    restored = _restore_extended_xmp_reference(source, candidate)
    assert b"<Description" in restored
    assert b"/>" in restored
    assert b'HasExtendedXMP="' + reference.encode() + b'"' in restored


@pytest.mark.parametrize("reference", ["", "Z" * 32, "A" * 31, "A" * 33, "anything"])
def test_malformed_reference_is_rejected_on_read_and_before_noop(tmp_path, reference):
    malformed = packet(reference)
    backend = ExifToolBackend(tmp_path, executable="must-not-run")
    with pytest.raises(XmpBackendError, match="HasExtendedXMP"):
        backend.read(malformed)
    with pytest.raises(XmpBackendError, match="HasExtendedXMP"):
        backend.transform(malformed, {})


def test_duplicate_references_in_multiple_descriptions_are_rejected(tmp_path):
    source = packet("A" * 32)
    duplicate = source.replace(
        b"</rdf:RDF>",
        b'<rdf:Description rdf:about="" note:HasExtendedXMP="'
        + b"B" * 32
        + b'"/></rdf:RDF>',
    )
    with pytest.raises(XmpBackendError, match="ambiguous"):
        ExifToolBackend(tmp_path, executable="unused").read(duplicate)


def test_fake_reference_tampering_is_not_restored():
    source = packet("A" * 32)
    candidate = packet("B" * 32)
    assert _restore_extended_xmp_reference(source, candidate) == candidate


@pytest.mark.skipif(shutil.which("exiftool") is None, reason="ExifTool unavailable")
def test_exiftool_13_64_synthetic_extended_xmp_regression(tmp_path):
    version = subprocess.run(
        [shutil.which("exiftool"), "-ver"], capture_output=True, text=True, check=True
    ).stdout.strip()
    if version != "13.64":
        pytest.skip(f"regression target is ExifTool 13.64, found {version}")
    source = packet(
        "0123456789ABCDEF0123456789ABCDEF",
        "attribute",
        extra=(
            '<fixture:record xmlns:fixture="urn:fiction" rdf:parseType="Resource">'
            '<fixture:detail rdf:parseType="Resource"><fixture:nested>Preserve this nested value</fixture:nested>'
            "</fixture:detail></fixture:record>"
        ),
    )
    image = tmp_path / "synthetic.jpg"
    image.write_bytes(b"fictional image payload")
    backend = ExifToolBackend(tmp_path)
    output = backend.transform(source, {"title": "Synthetic 0.5.2 regression"})
    assert backend.read(output)["properties"][f"{{{NOTE}}}HasExtendedXMP"] == (
        "literal",
        (),
        "0123456789ABCDEF0123456789ABCDEF",
    )
    assert backend.read(output)["title"] == "Synthetic 0.5.2 regression"
    assert image.read_bytes() == b"fictional image payload"
