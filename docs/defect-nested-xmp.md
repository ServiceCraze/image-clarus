# Nested RDF resources in XMP sidecars

**Correction:** `0.5.1`

The XMP reader previously rejected nested `rdf:parseType="Resource"` members and resource-valued collection items before an update could run. This could cause an otherwise valid sidecar containing structured metadata, such as face regions, to be reported as `invalid_artifact`.

The reader now compares supported nested resource members and RDF collections recursively using expanded namespace names. It retains language qualifiers, preserves the order of sequences, and compares bags without relying on serialization order. The existing candidate verification still refuses publication if unrelated supported metadata changes. Owned title, caption, author, and tag fields retain their existing policies; malformed or unsupported structures continue to fail closed.

Synthetic tests cover nested resources, multiple collection members, language-qualifier and structural tampering, owned-field validation, and no-op behavior. Separate CLI tests use synthetic images and sidecars with real ExifTool to verify face-region values, a caption update, a byte-identical `no_change` rerun, and a mixed batch with malformed XMP. These are local tests, not validation in a photo-management application or against a real collection. Other RDF forms outside the parser's supported comparison subset may still be rejected rather than rewritten unsafely.

At `0.5.1` on Linux with ExifTool `13.64`, the focused XMP unit and CLI selection passed **222 tests**, and the full suite passed **2,298 tests** with no skips. The initial focused run had six failures because the new CLI test mutated shared fixture data; isolating the fixture corrected those failures before the passing runs. Ruff lint and formatting and the lockfile check passed.
