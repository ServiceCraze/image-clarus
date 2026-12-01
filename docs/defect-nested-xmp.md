# Nested RDF resources in XMP sidecars

**Correction:** `0.5.1`

The XMP reader previously rejected nested `rdf:parseType="Resource"` members and resource-valued collection items before an update could run. This could cause an otherwise valid sidecar containing structured metadata, such as face regions, to be reported as `invalid_artifact`.

The reader now compares supported nested resource members and RDF collections recursively using expanded namespace names. It retains language qualifiers, preserves the order of sequences, and compares bags without relying on serialization order. The existing candidate verification still refuses publication if unrelated supported metadata changes. Owned title, caption, author, and tag fields retain their existing policies; malformed or unsupported structures continue to fail closed.

Synthetic tests cover nested resources, multiple collection members, language-qualifier and structural tampering, owned-field validation, and no-op behavior. Separate CLI tests use synthetic images and sidecars with real ExifTool to verify face-region values, a caption update, a byte-identical `no_change` rerun, and a mixed batch with malformed XMP. These are local tests, not validation in a photo-management application or against a real collection. Other RDF forms outside the parser's supported comparison subset may still be rejected rather than rewritten unsafely.

At `0.5.1` on Linux with ExifTool `13.64`, the focused XMP unit and CLI selection passed **222 tests**, and the full suite passed **2,298 tests** with no skips. The initial focused run had six failures because the new CLI test mutated shared fixture data; isolating the fixture corrected those failures before the passing runs. Ruff lint and formatting and the lockfile check passed.

## Additional anonymous RDF descriptions (`0.5.2`)

The earlier correction still rejected anonymous `rdf:Description` nodes used as property values or collection items. The reader now normalizes the supported anonymous description form to the same comparison representation as an equivalent resource form, including nested member properties. Identified nodes and ambiguous or unsupported forms remain fail-closed rather than having their identity or content discarded. Synthetic parser and real-ExifTool CLI tests exercise nested descriptions, preservation, malformed inputs and a `no_change` rerun; no private collections were used.

At `0.5.2` on Linux with ExifTool `13.64`, the focused XMP selection passed **205 tests**, and the full suite passed **2,317 tests** with no skips. This does not establish behavior in a photo-management application or on private collections.

## Extended XMP references (`0.5.3`)

`xmpNote:HasExtendedXMP` identifies associated Extended XMP data. Adobe's [XMP specification](https://github.com/adobe/XMP-Toolkit-SDK/blob/main/docs/XMPSpecificationPart3.pdf) describes its use in JPEG extended-XMP packets; a standalone sidecar alone does not establish whether an associated payload exists or matches the reference. Consequently, treating removal as harmless would be unsafe.

In synthetic sidecar tests, ExifTool `13.64` removes the property during an update and does not permit a direct write of the protected tag. When ExifTool removes an unambiguous, valid reference, Image Clarus restores its exact original value before the usual preservation comparison. It does not overwrite a reference present in the candidate or exempt the property from comparison. Malformed, duplicated, or ambiguous references and unrelated metadata changes remain failures. Restoration handles ExifTool's multiple descriptions only when they explicitly identify the same default subject; other ambiguous layouts fail closed.

Preserving the reference does **not** verify the existence, contents, or digest of an external extended-XMP packet. The tests use independently constructed synthetic data and real ExifTool; validation against private collections and photo-management applications is outside their scope.
