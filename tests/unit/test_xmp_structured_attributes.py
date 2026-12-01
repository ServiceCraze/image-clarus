"""Regression coverage for attribute-encoded structured XMP properties."""

import shutil

import pytest

from image_clarus.xmp_backend import (
    ExifToolBackend,
    XmpBackendError,
    _restore_microsoft_photo_namespace,
)

PACKET = b"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
 xmlns:exif="http://ns.adobe.com/exif/1.0/"
 xmlns:dc="http://purl.org/dc/elements/1.1/"
 xmlns:digiKam="http://www.digikam.org/ns/1.0/"
 xmlns:lr="http://ns.adobe.com/lightroom/1.0/"
 xmlns:MicrosoftPhoto="http://ns.microsoft.com/photo/1.0/"
 xmlns:mediapro="http://ns.iview-multimedia.com/mediapro/1.0/"
 xmlns:f="urn:fiction">
<rdf:Description rdf:about="" f:note="Keep">
<exif:Flash exif:Fired="False" exif:Return="0" exif:Mode="3"
 exif:Function="False" exif:RedEyeMode="False"/>
<digiKam:TagsList><rdf:Seq><rdf:li>manual/flower</rdf:li><rdf:li>ai/leaf</rdf:li></rdf:Seq></digiKam:TagsList>
<dc:subject><rdf:Bag><rdf:li>flower</rdf:li></rdf:Bag></dc:subject>
<lr:hierarchicalSubject><rdf:Bag><rdf:li>manual|flower</rdf:li></rdf:Bag></lr:hierarchicalSubject>
<MicrosoftPhoto:LastKeywordXMP><rdf:Bag><rdf:li>manual/flower</rdf:li></rdf:Bag></MicrosoftPhoto:LastKeywordXMP>
<mediapro:CatalogSets><rdf:Bag><rdf:li>manual|flower</rdf:li></rdf:Bag></mediapro:CatalogSets>
<dc:description><rdf:Alt><rdf:li xml:lang="x-default">Old caption</rdf:li><rdf:li xml:lang="fr">Ancien</rdf:li></rdf:Alt></dc:description>
</rdf:Description></rdf:RDF></x:xmpmeta>"""


def test_attribute_structure_is_read_and_member_changes_are_visible(tmp_path):
    backend = ExifToolBackend(tmp_path)
    before = backend.read(PACKET)
    changed = backend.read(PACKET.replace(b'exif:Mode="3"', b'exif:Mode="2"'))
    assert (
        before["properties"]["{http://ns.adobe.com/exif/1.0/}Flash"]
        != changed["properties"]["{http://ns.adobe.com/exif/1.0/}Flash"]
    )
    assert before["tags"] == ["manual/flower", "ai/leaf"]


@pytest.mark.parametrize(
    "replacement",
    [
        b'exif:Mode="3" rdf:resource="urn:fiction"',
        b'exif:Mode="3" xml:lang="en"',
        b'exif:Mode="3" plain="value"',
    ],
)
def test_ambiguous_structure_attributes_are_rejected(tmp_path, replacement):
    with pytest.raises(XmpBackendError, match="unsupported"):
        ExifToolBackend(tmp_path).read(PACKET.replace(b'exif:Mode="3"', replacement))


def test_namespace_restoration_does_not_conflate_two_existing_namespaces():
    both = PACKET.replace(
        b'<rdf:Description rdf:about="" f:note="Keep">',
        b'<rdf:Description rdf:about="" f:note="Keep" '
        b'xmlns:other="http://ns.microsoft.com/photo/1.0" other:note="Keep">',
    )
    candidate = PACKET.replace(
        b'xmlns:MicrosoftPhoto="http://ns.microsoft.com/photo/1.0/"',
        b'xmlns:MicrosoftPhoto="http://ns.microsoft.com/photo/1.0"',
    )
    assert _restore_microsoft_photo_namespace(both, candidate) == candidate


@pytest.mark.parametrize(
    "replacement",
    [b'exif:Mode="2"', b"", b'exif:Mode="3" exif:Extra="fictional"'],
)
def test_attribute_structure_mutation_by_tool_is_rejected(tmp_path, replacement):
    executable = tmp_path / "fake-tool"
    original = b'exif:Mode="3"'
    executable.write_text(
        "#!/usr/bin/env python3\nimport pathlib,sys\n"
        "p=pathlib.Path(sys.argv[-1])\n"
        "p.write_bytes(p.read_bytes().replace(b'Old caption', b'New caption')"
        f".replace({original!r}, {replacement!r}))\n"
    )
    executable.chmod(0o700)
    with pytest.raises(XmpBackendError, match="preservation"):
        ExifToolBackend(tmp_path, executable=str(executable)).transform(
            PACKET, {"caption": "New caption"}
        )


def test_equivalent_resource_form_and_unsupported_nested_resource(tmp_path):
    backend = ExifToolBackend(tmp_path)
    expanded = PACKET.replace(
        b'<exif:Flash exif:Fired="False" exif:Return="0" exif:Mode="3"\n'
        b' exif:Function="False" exif:RedEyeMode="False"/>',
        b'<exif:Flash rdf:parseType="Resource"><exif:Fired>False</exif:Fired>'
        b"<exif:Return>0</exif:Return><exif:Mode>3</exif:Mode>"
        b"<exif:Function>False</exif:Function>"
        b"<exif:RedEyeMode>False</exif:RedEyeMode></exif:Flash>",
    )
    assert expanded != PACKET
    assert backend.read(expanded)["properties"] == backend.read(PACKET)["properties"]
    nested = expanded.replace(
        b"<exif:Mode>3</exif:Mode>",
        b"<exif:Mode><exif:other>3</exif:other></exif:Mode>",
    )
    with pytest.raises(XmpBackendError, match="unsupported"):
        backend.read(nested)


@pytest.mark.skipif(shutil.which("exiftool") is None, reason="ExifTool unavailable")
def test_real_tool_caption_update_preserves_structured_and_parallel_tags(tmp_path):
    backend = ExifToolBackend(tmp_path)
    before = backend.read(PACKET)
    result = backend.transform(PACKET, {"caption": "New caption"})
    after = backend.read(result)
    assert after["caption"] == "New caption"
    assert after["tags"] == before["tags"]
    for name, value in before["properties"].items():
        if name != "{http://purl.org/dc/elements/1.1/}description":
            assert after["properties"][name] == value
    assert ("fr", "Ancien") in after["properties"][
        "{http://purl.org/dc/elements/1.1/}description"
    ][1]


def test_nested_resource_values_and_collections_are_read_generically(tmp_path):
    packet = b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
      xmlns:f="urn:fiction:root" xmlns:g="urn:fiction:nested"
      xmlns:dc="http://purl.org/dc/elements/1.1/">
      <rdf:Description rdf:about="">
        <f:record rdf:parseType="Resource">
          <f:name>Fictional record</f:name>
          <f:details rdf:parseType="Resource">
            <g:code>R-7</g:code>
            <g:values><rdf:Seq><rdf:li>first</rdf:li><rdf:li>second</rdf:li></rdf:Seq></g:values>
            <g:labels><rdf:Alt><rdf:li xml:lang="x-default">Default</rdf:li>
              <rdf:li xml:lang="fr">Fictionnel</rdf:li></rdf:Alt></g:labels>
          </f:details>
          <f:groups><rdf:Bag>
            <rdf:li rdf:parseType="Resource"><g:key>alpha</g:key><g:value>one</g:value></rdf:li>
            <rdf:li rdf:parseType="Resource"><g:key>beta</g:key><g:value>two</g:value></rdf:li>
          </rdf:Bag></f:groups>
        </f:record>
        <dc:description><rdf:Alt><rdf:li xml:lang="x-default">Old</rdf:li>
          <rdf:li xml:lang="fr">Ancien</rdf:li></rdf:Alt></dc:description>
      </rdf:Description></rdf:RDF>"""
    backend = ExifToolBackend(tmp_path)
    parsed = backend.read(packet)["properties"]
    assert parsed["{urn:fiction:root}record"] == (
        "structured-attributes",
        (
            (
                "{urn:fiction:root}details",
                (
                    "structured-attributes",
                    (
                        ("{urn:fiction:nested}code", "R-7"),
                        (
                            "{urn:fiction:nested}labels",
                            (
                                "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Alt",
                                (("fr", "Fictionnel"), ("x-default", "Default")),
                            ),
                        ),
                        (
                            "{urn:fiction:nested}values",
                            (
                                "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Seq",
                                ((None, "first"), (None, "second")),
                            ),
                        ),
                    ),
                ),
            ),
            (
                "{urn:fiction:root}groups",
                (
                    "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Bag",
                    (
                        (
                            None,
                            (
                                "structured-attributes",
                                (
                                    ("{urn:fiction:nested}key", "alpha"),
                                    ("{urn:fiction:nested}value", "one"),
                                ),
                            ),
                        ),
                        (
                            None,
                            (
                                "structured-attributes",
                                (
                                    ("{urn:fiction:nested}key", "beta"),
                                    ("{urn:fiction:nested}value", "two"),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
            ("{urn:fiction:root}name", "Fictional record"),
        ),
    )


def test_nested_resource_roundtrip_preserves_every_member_and_is_idempotent(tmp_path):
    packet = b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
      xmlns:f="urn:fiction:root" xmlns:g="urn:fiction:nested"
      xmlns:dc="http://purl.org/dc/elements/1.1/">
      <rdf:Description rdf:about=""><f:record rdf:parseType="Resource">
        <f:details rdf:parseType="Resource"><g:code>R-7</g:code>
          <g:values><rdf:Seq><rdf:li>first</rdf:li><rdf:li>second</rdf:li></rdf:Seq></g:values>
        </f:details>
        <f:groups><rdf:Bag><rdf:li rdf:parseType="Resource">
          <g:key>alpha</g:key><g:value>one</g:value></rdf:li></rdf:Bag></f:groups>
      </f:record><dc:description><rdf:Alt>
        <rdf:li xml:lang="x-default">Old</rdf:li><rdf:li xml:lang="fr">Ancien</rdf:li>
      </rdf:Alt></dc:description></rdf:Description></rdf:RDF>"""
    executable = tmp_path / "fake-tool"
    executable.write_text(
        "#!/usr/bin/env python3\nimport pathlib,sys\n"
        "p=pathlib.Path(sys.argv[-1])\n"
        "p.write_bytes(p.read_bytes().replace(b'Old', b'New'))\n"
    )
    executable.chmod(0o700)
    backend = ExifToolBackend(tmp_path, executable=str(executable))
    before = backend.read(packet)
    result = backend.transform(packet, {"caption": "New"})
    after = backend.read(result)
    name = "{urn:fiction:root}record"
    assert after["properties"][name] == before["properties"][name]
    assert ("fr", "Ancien") in after["properties"][
        "{http://purl.org/dc/elements/1.1/}description"
    ][1]
    assert (
        ExifToolBackend(tmp_path, executable="fictional-no-tool").transform(result, {})
        == result
    )


def test_malformed_nested_resource_fails_closed(tmp_path):
    packet = b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
      xmlns:f="urn:fiction"><rdf:Description rdf:about="">
      <f:record rdf:parseType="Resource"><f:child>one</f:child>
      <f:child>ambiguous duplicate</f:child></f:record>
      </rdf:Description></rdf:RDF>"""
    with pytest.raises(XmpBackendError, match="unsupported"):
        ExifToolBackend(tmp_path).read(packet)


@pytest.mark.parametrize("replacement", [b'<f:label xml:lang="en">', b"<f:label>"])
def test_tool_cannot_change_or_remove_nested_literal_language(tmp_path, replacement):
    packet = b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
      xmlns:f="urn:fiction" xmlns:dc="http://purl.org/dc/elements/1.1/">
      <rdf:Description rdf:about="">
        <f:record rdf:parseType="Resource">
          <f:label xml:lang="fr">Fictionnel</f:label>
        </f:record>
        <dc:description><rdf:Alt><rdf:li xml:lang="x-default">Old</rdf:li>
          <rdf:li xml:lang="fr">Ancien</rdf:li></rdf:Alt></dc:description>
      </rdf:Description></rdf:RDF>"""
    executable = tmp_path / "fake-tool"
    original = b'<f:label xml:lang="fr">'
    executable.write_text(
        "#!/usr/bin/env python3\nimport pathlib,sys\n"
        "p=pathlib.Path(sys.argv[-1])\n"
        "data=p.read_bytes().replace(b'Old', b'New')"
        f".replace({original!r}, {replacement!r})\n"
        "p.write_bytes(data)\n"
    )
    executable.chmod(0o700)
    with pytest.raises(XmpBackendError, match="preservation"):
        ExifToolBackend(tmp_path, executable=str(executable)).transform(
            packet, {"caption": "New"}
        )


@pytest.mark.parametrize(
    "field_xml",
    [
        (
            b'<digiKam:TagsList><rdf:Seq><rdf:li rdf:parseType="Resource">'
            b"<f:member>fictional</f:member></rdf:li></rdf:Seq></digiKam:TagsList>"
        ),
        (
            b'<dc:title><rdf:Alt><rdf:li xml:lang="x-default" '
            b'rdf:parseType="Resource"><f:member>fictional</f:member>'
            b"</rdf:li></rdf:Alt></dc:title>"
        ),
    ],
)
def test_owned_fields_reject_structured_collection_members(tmp_path, field_xml):
    packet = (
        b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
      xmlns:f="urn:fiction" xmlns:dc="http://purl.org/dc/elements/1.1/"
      xmlns:digiKam="http://www.digikam.org/ns/1.0/">
      <rdf:Description rdf:about="">"""
        + field_xml
        + b"""</rdf:Description></rdf:RDF>"""
    )
    with pytest.raises(XmpBackendError, match="unsupported XMP field"):
        ExifToolBackend(tmp_path).read(packet)
