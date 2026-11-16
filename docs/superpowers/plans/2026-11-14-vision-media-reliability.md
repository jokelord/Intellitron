# Vision media reliability implementation plan

Scope and acceptance criteria are in [the design](../specs/2026-11-14-vision-media-reliability.md).

- [x] Verify camera YAML through the normal loader and `/config`, and check Cycle capture against a fake device with real output encoding. Correct nested configuration, device enumeration and mode negotiation, retry and output sizing. Verify strict ordinary and scheduled camera-index input.
- [x] Reproduce stale upload and photo callbacks at the mounted Vision page boundaries, and the early shutter, leaked lease, wrong-camera fallback, and rejected upload with component fixtures. Fix the browser ownership and capture paths. Verify both Chat and Agent requests.
- [x] Test the binary upload endpoint and Agent input processing with real JPEG/PNG fixtures, including EXIF orientation and a corrupt sibling. Fix normalization and decoding at input boundaries. Preserve ordinary canonical history and existing image encodings where no conversion is necessary.
- [x] Test Cycle Chat with a fake service behind the real executor, including photo input, shared context, failure, Stop and scheduled dispatch. Exercise the existing SSE projection and verify the combined frontend and backend suites.
