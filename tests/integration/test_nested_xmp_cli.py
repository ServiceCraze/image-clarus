"""Black-box nested RDF preservation with synthetic images and metadata."""

import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

from test_xmp_cli_b5 import envelope, png

pytest_plugins = ("test_xmp_cli_b5",)

ROOT = Path(__file__).resolve().parents[2]
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
MP = "http://ns.microsoft.com/photo/1.2/"
MPRI = "http://ns.microsoft.com/photo/1.2/t/RegionInfo#"
MPREG = "http://ns.microsoft.com/photo/1.2/t/Region#"
R = f"{{{RDF}}}"

NESTED = b"""<x:xmpmeta xmlns:x="adobe:ns:meta/"
 xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
 xmlns:MP="http://ns.microsoft.com/photo/1.2/"
 xmlns:MPRI="http://ns.microsoft.com/photo/1.2/t/RegionInfo#"
 xmlns:MPReg="http://ns.microsoft.com/photo/1.2/t/Region#"
 xmlns:dc="http://purl.org/dc/elements/1.1/">
 <rdf:RDF><rdf:Description rdf:about="">
 <MP:RegionInfo rdf:parseType="Resource"><MPRI:Regions><rdf:Bag>
 <rdf:li rdf:parseType="Resource"><MPReg:PersonDisplayName>Fictional One</MPReg:PersonDisplayName>
 <MPReg:Rectangle>0.1, 0.2, 0.3, 0.4</MPReg:Rectangle></rdf:li>
 <rdf:li rdf:parseType="Resource"><MPReg:PersonDisplayName>Fictional Two</MPReg:PersonDisplayName>
 <MPReg:Rectangle>0.5, 0.6, 0.2, 0.1</MPReg:Rectangle></rdf:li>
 </rdf:Bag></MPRI:Regions></MP:RegionInfo>
 <dc:description><rdf:Alt><rdf:li xml:lang="x-default">Old fictional caption</rdf:li>
 <rdf:li xml:lang="fr">Ancienne legende</rdf:li></rdf:Alt></dc:description>
 </rdf:Description></rdf:RDF></x:xmpmeta>"""


def faces(data):
    """Read expanded-name values whether RDF resource members are attrs or elements."""
    root = ET.fromstring(data)
    region = root.find(f".//{{{MP}}}RegionInfo")
    assert region is not None
    bag = region.find(f".//{{{MPRI}}}Regions/{R}Bag")
    assert bag is not None
    result = []
    for item in bag:
        assert item.tag == R + "li"
        values: dict[str, str | None] = dict(item.attrib)
        for element in item:
            values[element.tag] = element.text
        result.append(
            (
                values.get(f"{{{MPREG}}}PersonDisplayName"),
                values.get(f"{{{MPREG}}}Rectangle"),
            )
        )
    return sorted(result)


def invoke(tmp_path, *images, expect):
    config = tmp_path / "config.yaml"
    config.write_text("{}\n")
    env = os.environ.copy()
    env.update(HOME=str(tmp_path), PYTHONPATH=str(ROOT / "src"))
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "image_clarus",
            "process",
            *(str(i) for i in images),
            "--config",
            str(config),
            "--stages",
            "xmp",
            "--verbose",
            "--set",
            "pipeline.on_stage_failure=continue",
            "--set",
            "stages.xmp.caption_policy=overwrite",
            "--set",
            "stages.xmp.title_policy=disabled",
            "--set",
            "stages.xmp.tag_policy=disabled",
        ],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert proc.returncode == expect, (proc.returncode, proc.stdout, proc.stderr)
    return proc


def prepare(tmp_path, name, xmp):
    image = tmp_path / f"{name}.png"
    image.write_bytes(png())
    data = copy.deepcopy(envelope())
    data["metadata"]["caption"] = "New fictional caption"
    Path(str(image) + ".desc.json").write_text(json.dumps(data))
    sidecar = Path(str(image) + ".xmp")
    sidecar.write_bytes(xmp)
    return image, sidecar


def test_cli_nested_face_resources_preserved_and_second_run_is_no_change(
    tmp_path, real_exiftool
):
    del real_exiftool
    image, sidecar = prepare(tmp_path, "nested", NESTED)
    source = image.read_bytes()
    expected = [
        ("Fictional One", "0.1, 0.2, 0.3, 0.4"),
        ("Fictional Two", "0.5, 0.6, 0.2, 0.1"),
    ]
    assert faces(NESTED) == expected
    invoke(tmp_path, image, expect=0)
    first = sidecar.read_bytes()
    assert faces(first) == expected
    root = ET.fromstring(first)
    ns = {"dc": "http://purl.org/dc/elements/1.1/", "rdf": RDF}
    alternatives = {
        e.get("{http://www.w3.org/XML/1998/namespace}lang"): e.text
        for e in root.findall(".//dc:description/rdf:Alt/rdf:li", ns)
    }
    assert alternatives == {
        "x-default": "New fictional caption",
        "fr": "Ancienne legende",
    }
    stat = sidecar.stat()
    result = invoke(tmp_path, image, expect=0)
    assert "no_change" in result.stdout
    assert sidecar.read_bytes() == first
    assert sidecar.stat().st_mtime_ns == stat.st_mtime_ns
    assert image.read_bytes() == source


def test_cli_mixed_batch_isolates_malformed_xmp(tmp_path, real_exiftool):
    del real_exiftool
    nested, sidecar = prepare(tmp_path, "b-nested", NESTED)
    ordinary, other = prepare(
        tmp_path,
        "c-ordinary",
        b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description rdf:about=""/></rdf:RDF>',
    )
    invalid, bad = prepare(tmp_path, "a-malformed", b"<not-well-formed")
    originals = {p: p.read_bytes() for p in (nested, ordinary, invalid)}
    invoke(tmp_path, nested, ordinary, invalid, expect=1)
    assert faces(sidecar.read_bytes()) == faces(NESTED)
    assert b"New fictional caption" in sidecar.read_bytes()
    assert b"New fictional caption" in other.read_bytes()
    assert bad.read_bytes() == b"<not-well-formed"
    assert all(p.read_bytes() == content for p, content in originals.items())
