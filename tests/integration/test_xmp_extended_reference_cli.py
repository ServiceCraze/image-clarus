"""Synthetic CLI checks for preserving an Extended XMP reference."""

from xml.etree import ElementTree as ET

from test_nested_xmp_cli import invoke, prepare
from test_xmp_description_cli import PACKET, semantic_faces

pytest_plugins = ("test_xmp_cli_b5",)

NOTE = "http://ns.adobe.com/xmp/note/"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
REF = "0123456789ABCDEF0123456789ABCDEF"
PACKET_WITH_REFERENCE = PACKET.replace(
    b'<rdf:Description rdf:about="">',
    b'<rdf:Description rdf:about="" xmlns:xmpNote="http://ns.adobe.com/xmp/note/" '
    b'xmpNote:HasExtendedXMP="0123456789ABCDEF0123456789ABCDEF">',
    1,
)


def extended_reference(data):
    root = ET.fromstring(data)
    name = f"{{{NOTE}}}HasExtendedXMP"
    found: list[str | None] = [
        node.attrib[name] for node in root.iter() if name in node.attrib
    ]
    found.extend(node.text for node in root.iter(name))
    assert len(found) == 1
    return found[0]


def test_cli_preserves_reference_and_nested_metadata_without_rewrite_on_second_run(
    tmp_path, real_exiftool
):
    del real_exiftool
    image, sidecar = prepare(tmp_path, "reference", PACKET_WITH_REFERENCE)
    before_source = image.read_bytes()
    before_faces = semantic_faces(PACKET_WITH_REFERENCE)
    assert extended_reference(PACKET_WITH_REFERENCE) == REF
    invoke(tmp_path, image, expect=0)
    output = sidecar.read_bytes()
    assert extended_reference(output) == REF
    assert semantic_faces(output) == before_faces
    assert b"New fictional caption" in output
    stamp = sidecar.stat().st_mtime_ns
    result = invoke(tmp_path, image, expect=0)
    assert "no_change" in result.stdout
    assert sidecar.read_bytes() == output and sidecar.stat().st_mtime_ns == stamp
    assert image.read_bytes() == before_source


def test_cli_duplicate_reference_fails_closed_without_modifying_sidecar(
    tmp_path, real_exiftool
):
    del real_exiftool
    duplicate = PACKET_WITH_REFERENCE.replace(
        b"<mwg-rs:Regions>",
        b"<xmpNote:HasExtendedXMP>FEDCBA9876543210FEDCBA9876543210</xmpNote:HasExtendedXMP><mwg-rs:Regions>",
        1,
    )
    image, sidecar = prepare(tmp_path, "ambiguous", duplicate)
    source = image.read_bytes()
    result = invoke(tmp_path, image, expect=1)
    assert "invalid_artifact" in result.stdout + result.stderr
    assert sidecar.read_bytes() == duplicate
    assert image.read_bytes() == source


def test_cli_malformed_reference_fails_closed_without_modifying_sidecar(
    tmp_path, real_exiftool
):
    del real_exiftool
    invalid = PACKET_WITH_REFERENCE.replace(REF.encode(), b"not-a-valid-guid")
    image, sidecar = prepare(tmp_path, "invalid-reference", invalid)
    result = invoke(tmp_path, image, expect=1)
    assert "invalid_artifact" in result.stdout + result.stderr
    assert sidecar.read_bytes() == invalid
