"""Real CLI checks for independently authored nested RDF descriptions."""

from xml.etree import ElementTree as ET

from test_nested_xmp_cli import invoke, prepare

pytest_plugins = ("test_xmp_cli_b5",)

RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
MWG = "http://www.metadataworkinggroup.com/schemas/regions/"
AREA = "http://ns.adobe.com/xmp/sType/Area#"
XML = "http://www.w3.org/XML/1998/namespace"
DC = "http://purl.org/dc/elements/1.1/"

PACKET = b"""<x:xmpmeta xmlns:x="adobe:ns:meta/"
 xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
 xmlns:mwg-rs="http://www.metadataworkinggroup.com/schemas/regions/"
 xmlns:stArea="http://ns.adobe.com/xmp/sType/Area#"
 xmlns:dc="http://purl.org/dc/elements/1.1/">
 <rdf:RDF><rdf:Description rdf:about="">
 <mwg-rs:Regions><rdf:Description><mwg-rs:RegionList><rdf:Bag>
 <rdf:li><rdf:Description><mwg-rs:Name>Fictional Alpha</mwg-rs:Name>
 <mwg-rs:Type>Face</mwg-rs:Type><mwg-rs:Area><rdf:Description
 stArea:x="0.25" stArea:y="0.35" stArea:w="0.15" stArea:h="0.20"
 stArea:unit="normalized"/></mwg-rs:Area></rdf:Description></rdf:li>
 <rdf:li><rdf:Description><mwg-rs:Name>Fictional Beta</mwg-rs:Name>
 <mwg-rs:Type>Face</mwg-rs:Type><mwg-rs:Area><rdf:Description
 stArea:x="0.65" stArea:y="0.55" stArea:w="0.10" stArea:h="0.12"
 stArea:unit="normalized"/></mwg-rs:Area></rdf:Description></rdf:li>
 </rdf:Bag></mwg-rs:RegionList></rdf:Description></mwg-rs:Regions>
 <dc:description><rdf:Alt><rdf:li xml:lang="x-default">Old caption</rdf:li>
 <rdf:li xml:lang="fr">Legende fictive</rdf:li></rdf:Alt></dc:description>
 </rdf:Description></rdf:RDF></x:xmpmeta>"""


def semantic_faces(data):
    root = ET.fromstring(data)
    region = root.find(f".//{{{MWG}}}Regions")
    assert region is not None
    bag = region.find(f".//{{{MWG}}}RegionList/{{{RDF}}}Bag")
    assert bag is not None
    faces = []
    for item in bag:
        assert item.tag == f"{{{RDF}}}li"
        name = item.find(f".//{{{MWG}}}Name")
        kind = item.find(f".//{{{MWG}}}Type")
        area = item.find(f".//{{{MWG}}}Area")
        assert name is not None and kind is not None and area is not None
        attrs: dict[str, str | None] = dict(area.attrib)
        for node in area.iter():
            attrs.update(node.attrib)
            if node.tag.startswith(f"{{{AREA}}}"):
                attrs[node.tag] = node.text
        coords = tuple(
            attrs.get(f"{{{AREA}}}{k}") for k in ("x", "y", "w", "h", "unit")
        )
        faces.append((name.text, kind.text, coords))
    return sorted(faces)


def test_cli_description_resource_roundtrip(tmp_path, real_exiftool):
    del real_exiftool
    image, sidecar = prepare(tmp_path, "description-resource", PACKET)
    source = image.read_bytes()
    expected = [
        ("Fictional Alpha", "Face", ("0.25", "0.35", "0.15", "0.20", "normalized")),
        ("Fictional Beta", "Face", ("0.65", "0.55", "0.10", "0.12", "normalized")),
    ]
    assert semantic_faces(PACKET) == expected
    invoke(tmp_path, image, expect=0)
    output = sidecar.read_bytes()
    assert semantic_faces(output) == expected
    root = ET.fromstring(output)
    alt = root.findall(f".//{{{DC}}}description/{{{RDF}}}Alt/{{{RDF}}}li")
    assert {e.get(f"{{{XML}}}lang"): e.text for e in alt} == {
        "x-default": "New fictional caption",
        "fr": "Legende fictive",
    }
    stamp = sidecar.stat().st_mtime_ns
    second = invoke(tmp_path, image, expect=0)
    assert "no_change" in second.stdout
    assert sidecar.read_bytes() == output and sidecar.stat().st_mtime_ns == stamp
    assert image.read_bytes() == source


def test_cli_description_resource_mixed_with_ordinary_and_invalid(
    tmp_path, real_exiftool
):
    del real_exiftool
    bad_image, bad_sidecar = prepare(tmp_path, "a-invalid", b"<broken")
    nested_image, nested_sidecar = prepare(tmp_path, "b-nested", PACKET)
    plain_image, plain_sidecar = prepare(
        tmp_path,
        "c-ordinary",
        b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description rdf:about=""/></rdf:RDF>',
    )
    originals = {p: p.read_bytes() for p in (bad_image, nested_image, plain_image)}
    outcome = invoke(tmp_path, bad_image, nested_image, plain_image, expect=1)
    assert "invalid_artifact" in outcome.stdout + outcome.stderr
    assert bad_sidecar.read_bytes() == b"<broken"
    assert semantic_faces(nested_sidecar.read_bytes()) == semantic_faces(PACKET)
    assert b"New fictional caption" in nested_sidecar.read_bytes()
    assert b"New fictional caption" in plain_sidecar.read_bytes()
    assert all(p.read_bytes() == original for p, original in originals.items())
