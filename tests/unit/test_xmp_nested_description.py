"""Safe normalization for RDF Description nodes nested in XMP properties."""

import shutil
import xml.etree.ElementTree as ET

import pytest

from image_clarus.xmp_backend import ExifToolBackend, XmpBackendError, _value

RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
ROOT = "{urn:fiction:root}record"
ITEMS = "{urn:fiction:root}items"

PACKET = b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
 xmlns:f="urn:fiction:root" xmlns:g="urn:fiction:member"
 xmlns:dc="http://purl.org/dc/elements/1.1/">
 <rdf:Description rdf:about="">
  <f:record><rdf:Description g:code="A-1" g:active="yes">
   <g:label xml:lang="fr">Fictionnel</g:label>
   <g:values><rdf:Seq><rdf:li>first</rdf:li><rdf:li>second</rdf:li></rdf:Seq></g:values>
   <g:translations><rdf:Alt><rdf:li xml:lang="x-default">Default</rdf:li>
    <rdf:li xml:lang="fr">Fictionnel</rdf:li></rdf:Alt></g:translations>
  </rdf:Description></f:record>
  <f:items><rdf:Bag>
   <rdf:li><rdf:Description g:key="alpha"><g:value>one</g:value></rdf:Description></rdf:li>
   <rdf:li><rdf:Description><g:key>beta</g:key><g:value>two</g:value></rdf:Description></rdf:li>
  </rdf:Bag></f:items>
  <dc:description><rdf:Alt><rdf:li xml:lang="x-default">Old caption</rdf:li>
   <rdf:li xml:lang="fr">Ancien</rdf:li></rdf:Alt></dc:description>
 </rdf:Description>
</rdf:RDF>"""


def _expanded_resource_form():
    return (
        PACKET.replace(
            b'<f:record><rdf:Description g:code="A-1" g:active="yes">',
            b'<f:record rdf:parseType="Resource"><g:code>A-1</g:code>'
            b"<g:active>yes</g:active>",
        )
        .replace(b"</rdf:Description></f:record>", b"</f:record>", 1)
        .replace(
            b'<rdf:li><rdf:Description g:key="alpha"><g:value>one</g:value>'
            b"</rdf:Description></rdf:li>",
            b'<rdf:li rdf:parseType="Resource"><g:key>alpha</g:key>'
            b"<g:value>one</g:value></rdf:li>",
        )
        .replace(
            b"<rdf:li><rdf:Description><g:key>beta</g:key><g:value>two</g:value>"
            b"</rdf:Description></rdf:li>",
            b'<rdf:li rdf:parseType="Resource"><g:key>beta</g:key>'
            b"<g:value>two</g:value></rdf:li>",
        )
    )


def test_unormalized_parser_rejects_property_and_collection_item_descriptions():
    root = ET.fromstring(PACKET)
    record = root.find(f".//{ROOT}")
    collection_item = root.find(f".//{{{RDF}}}Bag/{{{RDF}}}li")
    with pytest.raises(XmpBackendError, match="unsupported XMP structure"):
        _value(record)
    with pytest.raises(XmpBackendError, match="unsupported XMP structure"):
        _value(collection_item)


def test_former_0_5_1_nested_description_regression_preserves_semantics(tmp_path):

    backend = ExifToolBackend(tmp_path)
    nested = backend.read(PACKET)["properties"]
    equivalent = backend.read(_expanded_resource_form())["properties"]
    assert nested == equivalent
    assert nested[ROOT] == (
        "structured-attributes",
        (
            ("{urn:fiction:member}active", "yes"),
            ("{urn:fiction:member}code", "A-1"),
            (
                "{urn:fiction:member}label",
                (
                    "literal",
                    (("{http://www.w3.org/XML/1998/namespace}lang", "fr"),),
                    "Fictionnel",
                ),
            ),
            (
                "{urn:fiction:member}translations",
                (
                    "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Alt",
                    (("fr", "Fictionnel"), ("x-default", "Default")),
                ),
            ),
            (
                "{urn:fiction:member}values",
                (
                    "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Seq",
                    ((None, "first"), (None, "second")),
                ),
            ),
        ),
    )
    items = nested[ITEMS]
    assert items[0] == "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Bag"
    assert len(items[1]) == 2
    assert items[1][0][1][0] == "structured-attributes"
    assert ("{urn:fiction:member}key", "alpha") in items[1][0][1][1]
    assert ("{urn:fiction:member}value", "one") in items[1][0][1][1]
    assert ("{urn:fiction:member}key", "beta") in items[1][1][1][1]
    reversed_sequence = PACKET.replace(
        b"<rdf:li>first</rdf:li><rdf:li>second</rdf:li>",
        b"<rdf:li>second</rdf:li><rdf:li>first</rdf:li>",
    )
    assert backend.read(reversed_sequence)["properties"][ROOT] != nested[ROOT]


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        (
            b'<g:label xml:lang="fr">Fictionnel</g:label>',
            b'<g:label xml:lang="en">Fictionnel</g:label>',
        ),
        (
            b'<g:label xml:lang="fr">Fictionnel</g:label>',
            b'<g:label xml:lang="fr">Changed</g:label>',
        ),
        (
            b"<g:values><rdf:Seq><rdf:li>first</rdf:li><rdf:li>second</rdf:li></rdf:Seq></g:values>",
            b"<g:values><rdf:Seq><rdf:li>first</rdf:li></rdf:Seq></g:values>",
        ),
        (
            b"<g:values><rdf:Seq><rdf:li>first</rdf:li><rdf:li>second</rdf:li></rdf:Seq></g:values>",
            b"<g:values><rdf:Seq><rdf:li>first</rdf:li><rdf:li>second</rdf:li><rdf:li>third</rdf:li></rdf:Seq></g:values>",
        ),
        (b'g:code="A-1"', b'g:code="A-2"'),
    ],
)
def test_tool_mutation_of_nested_members_or_qualifiers_is_rejected(
    tmp_path, original, replacement
):
    executable = tmp_path / "fake-tool"
    script = f"""#!/usr/bin/env python3
import pathlib, sys
path = pathlib.Path(sys.argv[-1])
data = path.read_bytes().replace(b"Old caption", b"New caption")
data = data.replace({original!r}, {replacement!r})
path.write_bytes(data)
"""
    executable.write_text(script)
    executable.chmod(0o700)
    with pytest.raises(XmpBackendError, match="preservation"):
        ExifToolBackend(tmp_path, executable=str(executable)).transform(
            PACKET, {"caption": "New caption"}
        )


def test_tool_added_nested_member_is_rejected(tmp_path):
    executable = tmp_path / "fake-tool"
    script = """#!/usr/bin/env python3
import pathlib, sys
path = pathlib.Path(sys.argv[-1])
data = path.read_bytes().replace(b"Old caption", b"New caption")
data = data.replace(b"</rdf:Description></f:record>", b"<g:extra>unexpected</g:extra></rdf:Description></f:record>")
path.write_bytes(data)
"""
    executable.write_text(script)
    executable.chmod(0o700)
    with pytest.raises(XmpBackendError, match="preservation"):
        ExifToolBackend(tmp_path, executable=str(executable)).transform(
            PACKET, {"caption": "New caption"}
        )


@pytest.mark.parametrize(
    "bad",
    [
        b' rdf:about="urn:other"',
        b' rdf:resource="urn:other"',
        b' rdf:ID="ambiguous"',
        b' rdf:nodeID="ambiguous"',
        b' g:code="one" g:code="two"',
    ],
)
def test_ambiguous_nested_description_attributes_are_rejected(tmp_path, bad):
    packet = PACKET.replace(
        b'<rdf:Description g:code="A-1" g:active="yes">',
        b"<rdf:Description" + bad + b">",
    )
    with pytest.raises(XmpBackendError):
        ExifToolBackend(tmp_path).read(packet)


def test_duplicate_member_and_non_property_xml_attributes_are_rejected(tmp_path):
    duplicate = PACKET.replace(
        b'<g:label xml:lang="fr">Fictionnel</g:label>',
        b'<g:label xml:lang="fr">Fictionnel</g:label><g:label>duplicate</g:label>',
    )
    with pytest.raises(XmpBackendError, match="unsupported"):
        ExifToolBackend(tmp_path).read(duplicate)
    extra = PACKET.replace(
        b'<rdf:Description g:code="A-1" g:active="yes">',
        b'<rdf:Description g:code="A-1" g:active="yes" plain="not-a-property">',
    )
    with pytest.raises(XmpBackendError, match="unsupported"):
        ExifToolBackend(tmp_path).read(extra)


def test_text_before_nested_description_is_rejected_not_discarded(tmp_path):
    packet = PACKET.replace(
        b"<f:record><rdf:Description", b"<f:record>unexpected<rdf:Description"
    )
    with pytest.raises(XmpBackendError, match="unsupported"):
        ExifToolBackend(tmp_path).read(packet)


def test_owned_fields_still_reject_nested_description_structures(tmp_path):
    packet = PACKET.replace(
        b'<dc:description><rdf:Alt><rdf:li xml:lang="x-default">Old caption</rdf:li>',
        b'<dc:description><rdf:Alt><rdf:li xml:lang="x-default"><rdf:Description>'
        b"<g:value>not a literal</g:value></rdf:Description></rdf:li>",
    )
    with pytest.raises(XmpBackendError, match="unsupported XMP field"):
        ExifToolBackend(tmp_path).read(packet)


@pytest.mark.skipif(shutil.which("exiftool") is None, reason="ExifTool unavailable")
def test_exiftool_caption_update_preserves_nested_description_values(tmp_path):
    before = ExifToolBackend(tmp_path).read(PACKET)["properties"]
    result = ExifToolBackend(tmp_path).transform(PACKET, {"caption": "Updated caption"})
    after = ExifToolBackend(tmp_path).read(result)["properties"]
    assert (
        after["{http://purl.org/dc/elements/1.1/}description"]
        != before["{http://purl.org/dc/elements/1.1/}description"]
    )
    assert after[ROOT] == before[ROOT]
    assert after[ITEMS] == before[ITEMS]
    assert ("fr", "Ancien") in after["{http://purl.org/dc/elements/1.1/}description"][1]
