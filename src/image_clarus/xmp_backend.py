"""Isolated ExifTool XMP transformations; publication and policy live elsewhere."""

from __future__ import annotations

import html
import os
import re
import selectors
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.parsers import expat

RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
XML = "http://www.w3.org/XML/1998/namespace"
DC = "http://purl.org/dc/elements/1.1/"
DK = "http://www.digikam.org/ns/1.0/"
MICROSOFT_PHOTO = "http://ns.microsoft.com/photo/1.0"
R = "{" + RDF + "}"
LANG = "{" + XML + "}lang"
FIELDS = {
    "tags": (f"{{{DK}}}TagsList", "XMP-digiKam:TagsList"),
    "title": (f"{{{DC}}}title", "XMP-dc:Title-x-default"),
    "caption": (f"{{{DC}}}description", "XMP-dc:Description-x-default"),
    "author": (
        f"{{{DK}}}CaptionsAuthorNames",
        "XMP-digiKam:CaptionsAuthorNames-x-default",
    ),
}
EMPTY = b"""<?xpacket begin=""?><x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description rdf:about=""/></rdf:RDF></x:xmpmeta><?xpacket end="w"?>"""


class XmpBackendError(Exception):
    """A sanitized failure at the metadata or tool boundary."""


def _value(element):
    attrs = tuple(sorted(element.attrib.items()))
    children = list(element)
    text = element.text or ""
    if children and text.strip():
        raise XmpBackendError("unsupported XMP structure")
    if any((child.tail or "").strip() for child in children):
        raise XmpBackendError("unsupported XMP structure")
    if children:
        if element.get(R + "parseType") == "Resource":
            if set(element.attrib) - {R + "parseType", LANG}:
                raise XmpBackendError("unsupported XMP structure")
            members = {}
            for child in children:
                if (
                    not child.tag.startswith("{")
                    or child.tag.startswith((R, "{" + XML + "}"))
                    or child.tag in members
                ):
                    raise XmpBackendError("unsupported XMP structure")
                value = _value(child)
                if value[0] == "literal" and not value[1]:
                    value = value[-1]
                members[child.tag] = value
            resource_attrs = tuple(
                (name, value) for name, value in attrs if name != R + "parseType"
            )
            if resource_attrs:
                return (
                    "structured-resource",
                    resource_attrs,
                    tuple(sorted(members.items())),
                )
            return ("structured-attributes", tuple(sorted(members.items())))
        if attrs:
            raise XmpBackendError("unsupported XMP structure")
        if len(children) != 1 or children[0].tag not in (
            R + "Seq",
            R + "Bag",
            R + "Alt",
        ):
            raise XmpBackendError("unsupported XMP structure")
        container = children[0]
        if container.attrib or (container.text or "").strip():
            raise XmpBackendError("unsupported XMP structure")
        values = []
        for item in container:
            if item.tag != R + "li" or (item.tail or "").strip():
                raise XmpBackendError("unsupported XMP structure")
            lang = item.get(LANG)
            value = _value(item)
            if value[0] == "literal" and all(name == LANG for name, _ in value[1]):
                value = value[-1]
            values.append((lang, value))
        if container.tag == R + "Alt":
            langs = [v[0] for v in values]
            if None in langs or len(set(langs)) != len(langs):
                raise XmpBackendError("unsupported XMP structure")
            values.sort(key=lambda value: value[0])
        elif container.tag == R + "Bag":
            values.sort(key=repr)
        return (container.tag, tuple(values))
    if element.get(R + "parseType") == "Resource":
        if set(element.attrib) - {R + "parseType", LANG} or text.strip():
            raise XmpBackendError("unsupported XMP structure")
        resource_attrs = tuple(
            (name, value) for name, value in attrs if name != R + "parseType"
        )
        return ("structured-resource", resource_attrs, ())
    if set(element.attrib) - {LANG}:
        if text.strip() or any(
            not name.startswith("{") or name.startswith((R, "{" + XML + "}"))
            for name in element.attrib
        ):
            raise XmpBackendError("unsupported XMP structure")
        return ("structured-attributes", attrs)
    return ("literal", attrs, text)


def _normalize_nested_descriptions(element):
    """Rewrite unambiguous nested rdf:Description nodes as resource members.

    RDF/XML's Description wrapper in a property or collection item denotes an
    anonymous resource. Flattening it into parseType=Resource child properties
    gives the same representation as the supported shorthand forms. RDF
    identity attributes and non-property XML attributes are deliberately
    rejected rather than discarded.
    """
    for child in list(element):
        _normalize_nested_descriptions(child)
        if child.tag != R + "Description" or element.tag == R + "RDF":
            continue
        if (
            child.attrib.keys() & {R + "about", R + "resource", R + "ID", R + "nodeID"}
            or (child.text or "").strip()
            or (child.tail or "").strip()
            or any(
                not name.startswith("{") or name.startswith((R, "{" + XML + "}"))
                for name in child.attrib
            )
        ):
            raise XmpBackendError("unsupported XMP structure")
        if (
            len(element) != 1
            or (element.text or "").strip()
            or element.get(R + "parseType") is not None
        ):
            raise XmpBackendError("unsupported XMP structure")
        if set(element.attrib) - {LANG}:
            raise XmpBackendError("unsupported XMP structure")
        # Description property attributes are RDF property values. Represent
        # them as ordinary member elements so no XML attributes are lost.
        members = [ET.Element(name) for name in child.attrib]
        for member, name in zip(members, child.attrib):
            member.text = child.attrib[name]
        members.extend(list(child))
        element.attrib[R + "parseType"] = "Resource"
        element[:] = members
        element.text = child.text


def _parse(data):
    if (
        not isinstance(data, bytes)
        or b"\x00" in data
        or b"<!DOCTYPE" in data.upper()
        or b"<!ENTITY" in data.upper()
    ):
        raise XmpBackendError("malformed XMP")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError):
        raise XmpBackendError("malformed XMP") from None
    _normalize_nested_descriptions(root)
    if root.tag == R + "RDF":
        rdf = root
    elif root.tag == "{adobe:ns:meta/}xmpmeta":
        if set(root.attrib) - {"{adobe:ns:meta/}xmptk"} or (root.text or "").strip():
            raise XmpBackendError("unsupported XMP structure")
        if len(root) != 1 or root[0].tag != R + "RDF" or (root[0].tail or "").strip():
            raise XmpBackendError("unsupported XMP structure")
        rdf = root[0]
    else:
        raise XmpBackendError("unsupported XMP structure")
    if rdf.attrib or (rdf.text or "").strip():
        raise XmpBackendError("unsupported XMP structure")
    properties = {}
    for desc in rdf:
        if desc.tag != R + "Description" or desc.get(R + "about", ""):
            raise XmpBackendError("unsupported XMP structure")
        if (desc.text or "").strip() or (desc.tail or "").strip():
            raise XmpBackendError("unsupported XMP structure")
        for name, value in desc.attrib.items():
            if name == R + "about":
                continue
            if not name.startswith("{") or name.startswith(R) or name in properties:
                raise XmpBackendError("unsupported XMP structure")
            properties[name] = ("literal", (), value)
        for prop in desc:
            if (prop.tail or "").strip():
                raise XmpBackendError("unsupported XMP structure")
            if (
                prop.tag in properties
                or not prop.tag.startswith("{")
                or prop.tag.startswith(R)
            ):
                raise XmpBackendError("unsupported XMP structure")
            properties[prop.tag] = _value(prop)
    return properties


class _RecoveryTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise XmpBackendError("malformed XMP")


def _validate_structure(data):
    """Validate the XMP container without interpreting foreign RDF properties."""
    if not isinstance(data, bytes):
        raise XmpBackendError("malformed XMP")
    try:
        root = ET.fromstring(data, parser=ET.XMLParser(target=_RecoveryTreeBuilder()))
    except (ET.ParseError, ValueError):
        raise XmpBackendError("malformed XMP") from None
    if root.tag == R + "RDF":
        return
    if (
        root.tag == "{adobe:ns:meta/}xmpmeta"
        and sum(child.tag == R + "RDF" for child in root) == 1
    ):
        return
    raise XmpBackendError("malformed XMP")


def _typed(props):
    result = {}
    for key, (name, _) in FIELDS.items():
        value = props.get(name)
        if value is None:
            result[key] = [] if key == "tags" else None
        elif key == "tags":
            if (
                not isinstance(value, tuple)
                or len(value) != 2
                or value[0] != R + "Seq"
                or not isinstance(value[1], tuple)
                or any(
                    not isinstance(item, tuple)
                    or len(item) != 2
                    or item[0] is not None
                    or not isinstance(item[1], str)
                    for item in value[1]
                )
            ):
                raise XmpBackendError("unsupported XMP field")
            result[key] = [item[1] for item in value[1]]
        else:
            if (
                not isinstance(value, tuple)
                or len(value) != 2
                or value[0] != R + "Alt"
                or not isinstance(value[1], tuple)
                or any(
                    not isinstance(item, tuple)
                    or len(item) != 2
                    or not isinstance(item[0], str)
                    or not isinstance(item[1], str)
                    for item in value[1]
                )
            ):
                raise XmpBackendError("unsupported XMP field")
            result[key] = dict(value[1]).get("x-default")
    return result


EXTENDED_XMP = "http://ns.adobe.com/xmp/note/"
EXTENDED_XMP_PROPERTY = "{" + EXTENDED_XMP + "}HasExtendedXMP"


def _description_elements(root):
    """Return only RDF Description children in the packet's top-level RDF node."""
    if root.tag == R + "RDF":
        rdf = root
    elif root.tag == "{adobe:ns:meta/}xmpmeta":
        rdf_nodes = [child for child in root if child.tag == R + "RDF"]
        if len(rdf_nodes) != 1:
            raise XmpBackendError("ambiguous HasExtendedXMP reference")
        rdf = rdf_nodes[0]
    else:
        raise XmpBackendError("malformed XMP")
    return [child for child in rdf if child.tag == R + "Description"]


def _extended_xmp_value(data):
    """Return a single valid literal reference on a direct top-level Description."""
    if data is None:
        return None
    if not isinstance(data, bytes) or b"\x00" in data:
        raise XmpBackendError("malformed XMP")
    try:
        root = ET.fromstring(data, parser=ET.XMLParser(target=_RecoveryTreeBuilder()))
    except (ET.ParseError, ValueError):
        raise XmpBackendError("malformed XMP") from None
    descs = _description_elements(root)
    found = []
    for desc in descs:
        if EXTENDED_XMP_PROPERTY in desc.attrib:
            found.append(desc.attrib[EXTENDED_XMP_PROPERTY])
        for child in desc:
            if child.tag == EXTENDED_XMP_PROPERTY:
                if child.attrib or list(child):
                    raise XmpBackendError("ambiguous HasExtendedXMP reference")
                found.append(child.text or "")
    if len(found) > 1 or (
        found
        and len(descs) != 1
        and any(
            desc.get(R + "about") != ""
            or desc.attrib.keys() & {R + "ID", R + "nodeID", R + "resource"}
            for desc in descs
        )
    ):
        raise XmpBackendError("ambiguous HasExtendedXMP reference")
    if found and re.fullmatch(r"[0-9A-Fa-f]{32}", found[0]) is None:
        raise XmpBackendError("malformed HasExtendedXMP reference")
    return found[0] if found else None


def _tag_end(data, start):
    """Find an XML tag's closing > while respecting quoted attribute values."""
    quote = None
    for index in range(start, len(data)):
        byte = data[index]
        if quote is not None:
            if byte == quote:
                quote = None
        elif byte in (ord("'"), ord('"')):
            quote = byte
        elif byte == ord(">"):
            return index
    raise XmpBackendError("malformed XMP")


def _restore_extended_xmp_reference(snapshot, candidate):
    """Restore only a missing validated reference using parser byte positions."""
    original = _extended_xmp_value(snapshot)
    current = _extended_xmp_value(candidate)
    if original is None or current is not None:
        return candidate
    try:
        source_root = ET.fromstring(
            snapshot, parser=ET.XMLParser(target=_RecoveryTreeBuilder())
        )
        candidate_root = ET.fromstring(
            candidate, parser=ET.XMLParser(target=_RecoveryTreeBuilder())
        )
    except (ET.ParseError, ValueError):
        raise XmpBackendError("malformed XMP") from None
    source_descs = _description_elements(source_root)
    candidate_descs = _description_elements(candidate_root)
    if len(source_descs) != 1 or not candidate_descs:
        raise XmpBackendError("ambiguous HasExtendedXMP reference")
    # ExifTool may split properties across several descriptions. Restoration is
    # safe only when every direct description explicitly denotes the same
    # default RDF subject; an omitted/unqualified about or any other identity
    # would make choosing a description an assumption. Keep the legacy
    # single-description behavior, but fail closed on ambiguous multi-subject
    # packets.
    if len(candidate_descs) > 1 and any(
        desc.get(R + "about") != ""
        or desc.attrib.keys() & {R + "ID", R + "nodeID", R + "resource"}
        for desc in candidate_descs
    ):
        raise XmpBackendError("ambiguous HasExtendedXMP reference")
    source_desc = source_descs[0]
    if EXTENDED_XMP_PROPERTY not in source_desc.attrib and not any(
        child.tag == EXTENDED_XMP_PROPERTY for child in source_desc
    ):
        return candidate

    target_uri = EXTENDED_XMP
    target_description = RDF + "}Description"
    locations = []
    declarations = set()
    stack = []
    parser = expat.ParserCreate(namespace_separator="}")
    parser.ordered_attributes = False
    parser.specified_attributes = True

    def start(name, attrs):
        parent = stack[-1] if stack else None
        is_target = name == target_description and parent == RDF + "}RDF"
        if is_target:
            locations.append((parser.CurrentByteIndex, name))
        stack.append(name)

    def end(name):
        if stack and stack[-1] != name:
            raise XmpBackendError("malformed XMP")
        stack.pop()

    def namespace(prefix, uri):
        declarations.add(prefix or "")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.StartNamespaceDeclHandler = namespace
    parser.StartDoctypeDeclHandler = lambda *args: (_ for _ in ()).throw(
        XmpBackendError("malformed XMP")
    )
    try:
        parser.Parse(candidate, True)
    except XmpBackendError:
        raise
    except (expat.ExpatError, ValueError):
        raise XmpBackendError("malformed XMP") from None
    if not locations:
        raise XmpBackendError("ambiguous HasExtendedXMP reference")
    start_index, _ = locations[0]
    close_index = None
    depth = 0

    def locate(name, attrs):
        nonlocal depth
        parent = locator_stack[-1] if locator_stack else None
        if (
            name == target_description
            and parent == RDF + "}RDF"
            and close_index is None
        ):
            depth = 1

    def unlocate(name):
        nonlocal depth, close_index
        if (
            name == target_description
            and locator_stack[-2:-1] == [RDF + "}RDF"]
            and depth == 1
        ):
            depth = 0
            close_index = locator.CurrentByteIndex
        locator_stack.pop()

    locator_stack = []
    locator = expat.ParserCreate(namespace_separator="}")
    locator.StartElementHandler = lambda name, attrs: (
        locate(name, attrs),
        locator_stack.append(name),
    )
    locator.EndElementHandler = unlocate
    try:
        locator.Parse(candidate, True)
    except (expat.ExpatError, ValueError):
        raise XmpBackendError("malformed XMP") from None
    if close_index is None:
        raise XmpBackendError("ambiguous HasExtendedXMP reference")
    tag_end = _tag_end(candidate, start_index) + 1
    if tag_end > len(candidate) or close_index < tag_end:
        raise XmpBackendError("ambiguous HasExtendedXMP reference")
    # Pick a prefix unused anywhere in the packet, then bind it on this exact
    # Description. This cannot shadow a declaration in any lexical scope.
    base = "imageClarusExtendedXmp"
    prefix = base
    suffix = 0
    while prefix in declarations:
        suffix += 1
        prefix = f"{base}{suffix}"
    escaped = html.escape(original, quote=True).replace("&#x27;", "&apos;")
    attribute = (
        f' xmlns:{prefix}="{target_uri}" {prefix}:HasExtendedXMP="{escaped}"'
    ).encode("ascii")
    insert_at = (
        tag_end - 2 if candidate[tag_end - 2 : tag_end - 1] == b"/" else tag_end - 1
    )
    # A quoted > is handled by _tag_end; self-closing syntax remains valid.
    return candidate[:insert_at] + attribute + candidate[insert_at:]


def _restore_microsoft_photo_namespace(snapshot, candidate):
    """Undo ExifTool's namespace correction only when unambiguous.

    The normal preservation comparison still validates every resulting property.
    """
    if snapshot is None:
        return candidate
    old = ET.fromstring(snapshot)
    namespaces = set()
    for element in old.iter():
        for name in (element.tag, *element.attrib):
            if isinstance(name, str) and name.startswith("{"):
                namespaces.add(name[1:].split("}", 1)[0])
    if MICROSOFT_PHOTO + "/" not in namespaces or MICROSOFT_PHOTO in namespaces:
        return candidate
    return re.sub(
        rb'(\sxmlns(?::[\w.-]+)?\s*=\s*["\'])'
        rb'http://ns\.microsoft\.com/photo/1\.0(["\'])',
        rb"\g<1>http://ns.microsoft.com/photo/1.0/\2",
        candidate,
    )


class ExifToolBackend:
    def __init__(
        self, directory, *, executable="exiftool", timeout=30, output_limit=1048576
    ):
        self.directory = Path(directory)
        self.executable = executable
        self.timeout = timeout
        self.output_limit = output_limit

    def read(self, snapshot):
        _extended_xmp_value(snapshot)
        props = _parse(EMPTY if snapshot is None else snapshot)
        return {"properties": props, **_typed(props)}

    def validate(self, candidate):
        _validate_structure(candidate)
        return True

    def _run(self, args):
        executable = shutil.which(self.executable)
        if not executable:
            raise XmpBackendError("ExifTool executable unavailable")
        try:
            proc = subprocess.Popen(
                [executable, "-config", "", *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                start_new_session=os.name == "posix",
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        except (OSError, ValueError):
            raise XmpBackendError("ExifTool executable unavailable") from None
        selector = selectors.DefaultSelector()
        try:
            for stream in (proc.stdout, proc.stderr):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ)
            end = time.monotonic() + self.timeout
            total = 0
            while selector.get_map():
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise XmpBackendError("ExifTool timeout")
                for key, _ in selector.select(remaining):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    else:
                        total += len(chunk)
                        if total > self.output_limit:
                            raise XmpBackendError("ExifTool output limit exceeded")
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise XmpBackendError("ExifTool timeout")
            try:
                status = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                raise XmpBackendError("ExifTool timeout") from None
            if status:
                raise XmpBackendError("ExifTool processing failed")
        finally:
            selector.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()
            proc.stderr.close()

    def transform(self, snapshot, updates, *, on_start=None):
        _extended_xmp_value(snapshot)
        before = self.read(snapshot)
        if not isinstance(updates, dict) or set(updates) - set(FIELDS):
            raise XmpBackendError("invalid XMP updates")
        args = []
        for key, value in updates.items():
            if key == "tags":
                if not isinstance(value, list) or any(
                    not isinstance(v, str) or not v for v in value
                ):
                    raise XmpBackendError("invalid XMP updates")
                if value:
                    args.extend("-XMP-digiKam:TagsList=" + v for v in value)
                else:
                    args.append("-XMP-digiKam:TagsList=")
            else:
                if not isinstance(value, str) or not value:
                    raise XmpBackendError("invalid XMP updates")
                args.append("-" + FIELDS[key][1] + "=" + value)
        try:
            for arg in args:
                if "\x00" in arg:
                    raise ValueError
                os.fsencode(arg)
        except (UnicodeError, ValueError):
            raise XmpBackendError("invalid XMP updates") from None
        if not updates:
            return EMPTY if snapshot is None else snapshot
        if on_start is not None:
            on_start()
        path = None
        try:
            fd, name = tempfile.mkstemp(
                prefix=".image-clarus-", suffix=".xmp", dir=self.directory
            )
            path = Path(name).absolute()
            with os.fdopen(fd, "wb") as stream:
                stream.write(EMPTY if snapshot is None else snapshot)
            self._run([*args, "-overwrite_original", "--", str(path)])
            candidate = _restore_microsoft_photo_namespace(snapshot, path.read_bytes())
            candidate = _restore_extended_xmp_reference(snapshot, candidate)
            after = self.read(candidate)
            for key, expected in updates.items():
                if after[key] != expected:
                    raise XmpBackendError("XMP update verification failed")
            old, new = before["properties"].copy(), after["properties"].copy()
            for key in updates:
                name = FIELDS[key][0]
                if key == "tags":
                    old.pop(name, None)
                    new.pop(name, None)
                else:
                    for props in (old, new):
                        value = props.get(name)
                        if value is not None:
                            rest = tuple(v for v in value[1] if v[0] != "x-default")
                            if rest:
                                props[name] = (value[0], rest)
                            else:
                                props.pop(name)
            if old != new:
                raise XmpBackendError("XMP preservation violation")
            return candidate
        except OSError:
            raise XmpBackendError("XMP working file failure") from None
        finally:
            if path is not None:
                for owned in (path, Path(str(path) + "_original")):
                    try:
                        owned.unlink(missing_ok=True)
                    except OSError:
                        pass
